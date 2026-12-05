"""Strompreise.

Octopus-Wärmepumpentarif: feste günstige Zeitfenster, sonst Normalpreis.
Die genauen Fenster und Preise stehen in der config.yaml (``tariff``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
import math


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
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("Tarifzeitpunkt muss zeitzonenbewusst sein")
        t = when.timetz().replace(tzinfo=None)
        for w in self.windows:
            if w.contains(t):
                return w.price_ct
        return self.base_price_ct

    def series(self, start: datetime, steps: int, step: timedelta) -> list[float]:
        # Reale verstrichene Zeit statt lokaler Wandzeit (DST-Übergänge).
        if start.tzinfo is None or start.utcoffset() is None:
            raise ValueError("Tarifstart muss zeitzonenbewusst sein")
        if steps < 0 or step.total_seconds() <= 0:
            raise ValueError("Ungültige Tarif-Zeitreihe")
        utc_start = start.astimezone(timezone.utc)
        return [
            self.price_at((utc_start + i * step + step / 2).astimezone(start.tzinfo))
            for i in range(steps)
        ]

    @classmethod
    def from_config(cls, cfg: dict) -> "TimeOfUseTariff":
        base = float(cfg["base_price_ct"])
        if not math.isfinite(base) or base < 0:
            raise ValueError("base_price_ct muss endlich und nicht-negativ sein")
        windows = []
        for w in cfg.get("windows", []):
            price = float(w["price_ct"])
            if not math.isfinite(price) or price < 0:
                raise ValueError("Fensterpreis muss endlich und nicht-negativ sein")
            windows.append(Window(_t(w["start"]), _t(w["end"]), price))
        return cls(base_price_ct=base, windows=windows)


def _t(s: str) -> time:
    try:
        h, m = (int(part) for part in s.split(":"))
    except (AttributeError, TypeError, ValueError):
        raise ValueError(f"Ungültige Tarifzeit: {s!r}") from None
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"Ungültige Tarifzeit: {s!r}")
    return time(h, m)
