"""Erkennung von Warmwasser-Zapfungen (Duschen) an der Frischwasserstation.

Die Station hat zwei Fühler auf der Pufferseite: oben (heißer Zulauf aus dem
Puffer) und unten (abgekühlter Rücklauf zum Puffer), aber keinen Durchflussmesser.

* Ruhe: Die Pumpe steht, beide Fühler gleichen sich langsam an, die Spreizung
  (oben minus unten) ist klein.
* Zapfung: Die Pumpe läuft, heißes Pufferwasser gibt seine Wärme an das kalte
  Trinkwasser ab. Der untere Fühler fällt innerhalb von ein, zwei Minuten stark
  (Richtung Kaltwassertemperatur), die Spreizung wird groß.

Eine Zapfung beginnt, wenn die Spreizung über ``start_spread_k`` steigt oder der
untere Fühler schneller als ``drop_k_per_min`` fällt, und endet, wenn die
Spreizung wieder unter ``end_spread_k`` liegt. Kurze Zapfungen (Händewaschen)
unter ``min_duration`` werden als solche markiert, aber nicht als Dusche gezählt.

Ohne Durchfluss ist die Energie nur geschätzt: Dauer mal typische Zapfleistung
(``draw_kw``, Dusche ca. 8 l/min x 30 K ~ 17 kW). Mit einem nachgerüsteten
Durchflusssensor oder der Pumpenleistung der Station wird das genauer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta


@dataclass
class DrawEvent:
    start: datetime
    end: datetime
    energy_kwh: float  # geschätzt
    shower: bool  # lang genug für eine Dusche

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


@dataclass
class FriwaDrawDetector:
    start_spread_k: float = 12.0
    end_spread_k: float = 6.0
    drop_k_per_min: float = 3.0
    min_duration: timedelta = timedelta(minutes=3)
    draw_kw: float = 17.0
    _active_start: datetime | None = field(default=None, init=False)
    _last: tuple[datetime, float] | None = field(default=None, init=False)
    _last_seen: datetime | None = field(default=None, init=False)

    def update(self, now: datetime, t_top: float, t_bottom: float) -> DrawEvent | None:
        """Neuen Messwert verarbeiten. Liefert eine abgeschlossene Zapfung zurück."""
        spread = t_top - t_bottom
        dropping = False
        if self._last is not None:
            dt_min = (now - self._last[0]).total_seconds() / 60
            if dt_min > 0:
                dropping = (self._last[1] - t_bottom) / dt_min >= self.drop_k_per_min
        self._last = (now, t_bottom)

        if self._active_start is None:
            if spread >= self.start_spread_k or dropping:
                self._active_start = self._last_seen or now
            self._last_seen = now
            return None

        self._last_seen = now
        if spread < self.end_spread_k and not dropping:
            start, self._active_start = self._active_start, None
            dur = now - start
            return DrawEvent(
                start=start,
                end=now,
                energy_kwh=self.draw_kw * dur.total_seconds() / 3600,
                shower=dur >= self.min_duration,
            )
        return None
