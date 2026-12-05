"""Erkennung von Warmwasser-Zapfungen (Duschen) aus den Speicherfühlern.

Eine Dusche zieht warmes Wasser oben ab und lässt kaltes unten nachströmen.
Erkennbar ist das an einem schnellen Abfall des unteren/mittleren Fühlers,
ohne dass gleichzeitig nachgeladen wird. Die erkannten Ereignisse sind die
Trainingsdaten für das Duschprofil auf dem KI-Server.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class DrawEvent:
    start: datetime
    end: datetime
    energy_kwh: float  # geschätzte entnommene Energie


@dataclass
class DrawDetector:
    volume_l: float = 500.0
    drop_threshold_k: float = 1.5  # Abfall im Fenster, ab dem eine Zapfung zählt
    window: timedelta = timedelta(minutes=5)
    min_gap: timedelta = timedelta(minutes=10)  # Pause, die ein Ereignis beendet

    def __post_init__(self) -> None:
        self._hist: list[tuple[datetime, float]] = []
        self._active: DrawEvent | None = None
        self._last_drop: datetime | None = None

    def update(self, now: datetime, t_mid: float, t_bottom: float, charging: bool) -> DrawEvent | None:
        """Neuen Messwert verarbeiten. Liefert ein abgeschlossenes Ereignis zurück."""
        avg = (t_mid + t_bottom) / 2.0
        self._hist.append((now, avg))
        self._hist = [(t, v) for t, v in self._hist if now - t <= self.window]
        drop = self._hist[0][1] - avg if self._hist else 0.0

        finished: DrawEvent | None = None
        if not charging and drop >= self.drop_threshold_k:
            e = drop * (self.volume_l * 2 / 3) * 4.186 / 3600.0
            if self._active is None:
                self._active = DrawEvent(start=self._hist[0][0], end=now, energy_kwh=e)
            else:
                self._active.end = now
                self._active.energy_kwh = max(self._active.energy_kwh, e)
            self._last_drop = now
        elif self._active and self._last_drop and now - self._last_drop >= self.min_gap:
            finished, self._active = self._active, None
        return finished
