"""Erkennung von Warmwasser-Zapfungen (Duschen) am Warmwasserspeicher.

Beim Zapfen fließt warmes Wasser oben ab und kaltes Leitungswasser unten nach.
Der Speicher hat zwei Fühler (oben, unten), eine Durchflussmessung gibt es nicht.

* Ruhe: Der Puffer kühlt nur langsam aus (Bruchteile eines Kelvins pro Stunde).
* Zapfung: Kaltes Leitungswasser schichtet sich unten ein. Der untere
  Fühler fällt innerhalb weniger Minuten deutlich, der obere kaum.
* Laden durch die Wärmepumpe oder den Heizstab: beide Fühler steigen; das wird
  nicht als Zapfung gewertet.

Eine Zapfung beginnt, wenn der untere Fühler schneller als ``drop_k_per_min``
fällt, und endet, wenn er ``quiet`` lang nicht mehr fällt. Die entnommene
Energie ergibt sich aus der Abnahme des Energieinhalts (beide Schichten) über
die Zapfung. Unter ``min_duration`` gilt sie als kurze Zapfung, nicht als Dusche.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from datetime import datetime, timedelta

from .buffer import CP_KWH_PER_L_K


@dataclass
class DrawEvent:
    start: datetime
    end: datetime
    energy_kwh: float
    shower: bool

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


@dataclass
class BufferDrawDetector:
    volume_l: float = 800.0
    drop_k_per_min: float = 0.4
    quiet: timedelta = timedelta(minutes=4)
    min_duration: timedelta = timedelta(minutes=3)
    max_sample_gap: timedelta = timedelta(minutes=10)
    t_ref: float = 12.0  # Kaltwasser, Bezug für den Energieinhalt
    _last: tuple[datetime, float] | None = field(default=None, init=False)
    _start: datetime | None = field(default=None, init=False)
    _start_energy: float = field(default=0.0, init=False)
    _last_drop: datetime | None = field(default=None, init=False)
    _prev_energy: tuple[datetime, float] | None = field(default=None, init=False)

    def energy(self, t_top: float, t_bottom: float) -> float:
        half = self.volume_l / 2
        return ((t_top - self.t_ref) + (t_bottom - self.t_ref)) * half * CP_KWH_PER_L_K

    def update(self, now: datetime, t_top: float, t_bottom: float, charging: bool = False) -> DrawEvent | None:
        """Neuen Messwert verarbeiten. Liefert eine abgeschlossene Zapfung zurück."""
        if not math.isfinite(t_top) or not math.isfinite(t_bottom):
            raise ValueError("Warmwasserfühler müssen endliche Temperaturen liefern")
        if self._last is not None:
            gap = now - self._last[0]
            if gap.total_seconds() <= 0 or gap > self.max_sample_gap:
                # Lücke oder rückwärts laufende Uhr: kein Zapfereignis über die
                # unbeobachtete Zeit hinweg konstruieren.
                self._start = None
                self._last_drop = None
                self._last = (now, t_bottom)
                self._prev_energy = (now, self.energy(t_top, t_bottom))
                return None
        e = self.energy(t_top, t_bottom)
        rate = 0.0
        if self._last is not None:
            dt_min = (now - self._last[0]).total_seconds() / 60
            if dt_min > 0:
                rate = (self._last[1] - t_bottom) / dt_min  # K/min Abfall
        prev = self._prev_energy
        self._last = (now, t_bottom)
        self._prev_energy = (now, e)

        dropping = rate >= self.drop_k_per_min and not charging
        if self._start is None:
            if dropping and prev is not None:
                self._start = prev[0]
                self._start_energy = prev[1]
                self._last_drop = now
            return None

        if dropping:
            self._last_drop = now
            return None
        if self._last_drop is not None and now - self._last_drop >= self.quiet:
            start, end = self._start, self._last_drop
            self._start = None
            dur = end - start
            return DrawEvent(
                start=start,
                end=end,
                energy_kwh=max(0.0, self._start_energy - e),
                shower=dur >= self.min_duration,
            )
        return None
