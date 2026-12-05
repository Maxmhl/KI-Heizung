"""Strompreise.

Octopus-Wärmepumpentarif: feste günstige Zeitfenster, sonst Normalpreis.
Die genauen Fenster und Preise stehen in der config.yaml (``tariff``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta


@dataclass(frozen=True)
class Window:
    start: time
    end: time  # exklusiv; end <= start bedeutet "über Mitternacht"
    price_ct: float

    def contains(self, t: time) -> bool:
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end


@dataclass
class TimeOfUseTariff:
    base_price_ct: float
    windows: list[Window] = field(default_factory=list)

    def price_at(self, when: datetime) -> float:
        t = when.time()
        for w in self.windows:
            if w.contains(t):
                return w.price_ct
        return self.base_price_ct

    def series(self, start: datetime, steps: int, step: timedelta) -> list[float]:
        # Preis in der Mitte jedes Schritts, damit Fenstergrenzen sauber fallen
        return [self.price_at(start + i * step + step / 2) for i in range(steps)]

    @classmethod
    def from_config(cls, cfg: dict) -> "TimeOfUseTariff":
        windows = [
            Window(_t(w["start"]), _t(w["end"]), float(w["price_ct"]))
            for w in cfg.get("windows", [])
        ]
        return cls(base_price_ct=float(cfg["base_price_ct"]), windows=windows)


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h) % 24, int(m))
