"""Lernende Prognosen, die ohne viele Daten funktionieren.

* ``DhwProfile``: Warmwasserbedarf je Wochenstunde (168 Werte), gelernt aus den
  von HA erkannten Zapfungen (Duschen) mit exponentiellem Vergessen. Sobald
  einige Monate Daten vorliegen, kann es durch ein Gradient-Boosting-Modell
  (LightGBM) mit Anwesenheit, Saison und Feiertagen ersetzt werden.
* ``Excitation``: kleine Test-Zyklen im Schattenmodus (z. B. nachts 2 K
  absenken), damit das RC-Modell die Trägheit des Hauses lernen kann.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path


@dataclass
class DhwProfile:
    alpha: float = 0.15  # Lernrate je beobachteter Woche
    kwh_per_hour: list[float] = field(default_factory=lambda: [0.0] * 168)
    weeks_seen: int = 0

    @staticmethod
    def slot(t: datetime) -> int:
        return t.weekday() * 24 + t.hour

    def learn_week(self, events: list[tuple[datetime, float]]) -> None:
        """events: (Zeitpunkt, kWh) einer abgeschlossenen Woche."""
        week = [0.0] * 168
        for t, kwh in events:
            if math.isfinite(kwh) and 0 <= kwh <= 80:
                week[self.slot(t)] += kwh
        a = 1.0 if self.weeks_seen == 0 else self.alpha
        self.kwh_per_hour = [(1 - a) * old + a * new for old, new in zip(self.kwh_per_hour, week)]
        self.weeks_seen += 1

    def forecast_kw(self, start: datetime, steps: int, step: timedelta) -> list[float]:
        """Mittlere Leistung je Schritt in kW (kWh je Stunde = kW)."""
        return [self.kwh_per_hour[self.slot(_plus_elapsed(start, i * step))] for i in range(steps)]

    def save(self, path: Path) -> None:
        path.write_text(json.dumps({"kwh_per_hour": self.kwh_per_hour, "weeks_seen": self.weeks_seen}))

    @classmethod
    def load(cls, path: Path) -> "DhwProfile":
        if not path.exists():
            return cls()
        d = json.loads(path.read_text())
        values = [float(v) for v in d["kwh_per_hour"]]
        weeks = int(d["weeks_seen"])
        if len(values) != 168 or any(not math.isfinite(v) or v < 0 for v in values) or weeks < 0:
            raise ValueError(f"Ungültiges Warmwasser-Lernprofil: {path}")
        return cls(kwh_per_hour=values, weeks_seen=weeks)


@dataclass
class Excitation:
    """Plant Test-Zyklen für die Systemidentifikation.

    Je Nacht höchstens ein Zyklus, nur in den konfigurierten Räumen und nur,
    wenn niemand den Raum gerade nutzt.
    """

    night_drop_k: float = 2.0
    night_start_h: int = 0
    night_end_h: int = 5
    noon_boost_k: float = 1.5
    noon_start_h: int = 12
    noon_end_h: int = 15
    days: tuple[int, ...] = (1, 3, 5)  # Di, Do, Sa

    def offset_k(self, t: datetime) -> float:
        if t.weekday() not in self.days:
            return 0.0
        if self.night_start_h <= t.hour < self.night_end_h:
            return -self.night_drop_k
        if self.noon_start_h <= t.hour < self.noon_end_h:
            return self.noon_boost_k
        return 0.0


@dataclass
class BaseLoadProfile:
    """Hausverbrauch ohne WP und Heizstab je Wochenstunde (kW), laufend aus Minutenwerten gelernt.

    Bis eine Wochenstunde genug Messungen hat, gilt der Startwert aus der Konfiguration.
    """

    default_kw: float = 0.6
    alpha: float = 0.02  # je Minutenwert; nach einer Woche zählt die neue Woche ~70 %
    min_samples: int = 30
    kw: list[float] = field(default_factory=lambda: [0.0] * 168)
    samples: list[int] = field(default_factory=lambda: [0] * 168)

    def update(self, t: datetime, kw: float) -> None:
        if not math.isfinite(kw) or not 0 <= kw <= 100:
            raise ValueError("Hausgrundlast außerhalb des plausiblen Bereichs")
        i = DhwProfile.slot(t)
        if self.samples[i] == 0:
            self.kw[i] = kw
        else:
            a = max(self.alpha, 1.0 / (self.samples[i] + 1))
            self.kw[i] = (1 - a) * self.kw[i] + a * kw
        self.samples[i] += 1

    def forecast_kw(self, start: datetime, steps: int, step: timedelta) -> list[float]:
        out = []
        for k in range(steps):
            i = DhwProfile.slot(_plus_elapsed(start, k * step))
            out.append(self.kw[i] if self.samples[i] >= self.min_samples else self.default_kw)
        return out

    def save(self, path: Path) -> None:
        path.write_text(json.dumps({"kw": self.kw, "samples": self.samples}))

    @classmethod
    def load(cls, path: Path, default_kw: float = 0.6) -> "BaseLoadProfile":
        if not path.exists():
            return cls(default_kw=default_kw)
        d = json.loads(path.read_text())
        values = [float(v) for v in d["kw"]]
        samples = [int(v) for v in d["samples"]]
        if (len(values) != 168 or len(samples) != 168
                or any(not math.isfinite(v) or v < 0 or v > 100 for v in values)
                or any(v < 0 for v in samples)):
            raise ValueError(f"Ungültiges Hausgrundlast-Lernprofil: {path}")
        return cls(default_kw=default_kw, kw=values, samples=samples)


def base_load_from_state(msg: dict, rod_kw: float = 2.0) -> float | None:
    """Hausverbrauch minus WP und Heizstab aus der HA-Zustandsmeldung (kW).

    Gibt None zurück (= nicht lernen), wenn ein Wert fehlt oder unplausibel ist. Fehlt die
    WP-Leistung, wird nur gelernt, wenn HA ausdrücklich meldet, dass der Verdichter steht;
    sonst würde die WP-Leistung als Hausverbrauch gelernt.
    """
    haus = _finite(msg.get("hausverbrauch_w"))
    if haus is None or haus < 0:
        return None
    wp = _finite(msg.get("wp_leistung_kw"))
    if wp is None:
        if msg.get("wp_laeuft") is not False:  # läuft oder Zustand unbekannt
            return None
        wp = 0.0
    if wp < 0:
        return None
    heizstab = msg.get("heizstab")
    if heizstab not in (True, False):
        return None
    kw = haus / 1000.0 - wp - (rod_kw if heizstab else 0.0)
    return max(0.0, kw)


def _finite(v: object) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _plus_elapsed(start: datetime, delta: timedelta) -> datetime:
    if start.tzinfo is None or start.utcoffset() is None:
        return start + delta
    return (start.astimezone(timezone.utc) + delta).astimezone(start.tzinfo)
