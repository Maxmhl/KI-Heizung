"""Stromseite: PV, Hausverbrauch (ohne WP/Heizstab), Victron-Batterie (Eigenregelung), Netz."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np


def base_load_kw(t: datetime, persons: int, cfg: dict[str, Any], tz: ZoneInfo, seed: int = 1) -> float:
    local = t.astimezone(tz)
    kw = float(cfg.get("grundlast_kw", 0.35)) + float(cfg.get("anwesend_kw", 0.12)) * persons
    tm = local.time()
    if persons and (time(11, 30) <= tm < time(12, 30) or time(18, 0) <= tm < time(19, 0)):
        kw += float(cfg.get("kochen_kw", 2.2)) * (0.5 if tm.minute % 20 < 7 else 1.0)
    rng = np.random.default_rng([seed, local.toordinal()])
    for _ in range(int(cfg.get("geraete_je_tag", 2))):
        start = float(rng.uniform(8, 20))
        h = local.hour + local.minute / 60
        if start <= h < start + 1.5:
            kw += 1.8 if h < start + 0.5 else 0.3
    return kw


@dataclass
class Battery:
    """Victron ESS: lädt jeden PV-Überschuss, entlädt bei Bedarf. Die KI steuert sie nicht."""

    capacity_kwh: float
    max_kw: float
    min_soc: float
    eff: float
    soc_kwh: float

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any]) -> "Battery":
        cap = float(cfg.get("batterie_kwh", 30.0))
        return cls(cap, float(cfg.get("batterie_kw", 10.0)), float(cfg.get("batterie_min_soc", 0.1)),
                   float(cfg.get("batterie_wirkungsgrad", 0.95)), cap * float(cfg.get("batterie_start_soc", 0.5)))

    @property
    def soc_pct(self) -> float:
        return 100 * self.soc_kwh / self.capacity_kwh if self.capacity_kwh else 0.0

    def step(self, surplus_kw: float, dt_h: float) -> float:
        """surplus_kw > 0: Überschuss, < 0: Bedarf. Liefert Batterieleistung (+ laden, - entladen)."""
        if self.capacity_kwh <= 0:
            return 0.0
        if surplus_kw > 0:
            room = (self.capacity_kwh - self.soc_kwh) / self.eff / dt_h
            p = min(surplus_kw, self.max_kw, room)
            self.soc_kwh += p * self.eff * dt_h
            return p
        avail = (self.soc_kwh - self.min_soc * self.capacity_kwh) * self.eff / dt_h
        p = min(-surplus_kw, self.max_kw, max(0.0, avail))
        self.soc_kwh -= p / self.eff * dt_h
        return -p
