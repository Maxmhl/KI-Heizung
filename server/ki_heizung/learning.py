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
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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
            week[self.slot(t)] += kwh
        a = 1.0 if self.weeks_seen == 0 else self.alpha
        self.kwh_per_hour = [(1 - a) * old + a * new for old, new in zip(self.kwh_per_hour, week)]
        self.weeks_seen += 1

    def forecast_kw(self, start: datetime, steps: int, step: timedelta) -> list[float]:
        """Mittlere Leistung je Schritt in kW (kWh je Stunde = kW)."""
        return [self.kwh_per_hour[self.slot(start + i * step)] for i in range(steps)]

    def save(self, path: Path) -> None:
        path.write_text(json.dumps({"kwh_per_hour": self.kwh_per_hour, "weeks_seen": self.weeks_seen}))

    @classmethod
    def load(cls, path: Path) -> "DhwProfile":
        if not path.exists():
            return cls()
        d = json.loads(path.read_text())
        return cls(kwh_per_hour=d["kwh_per_hour"], weeks_seen=d["weeks_seen"])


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
