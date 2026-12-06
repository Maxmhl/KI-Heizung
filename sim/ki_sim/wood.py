"""Fröling S9 (Holz, Handbeschickung) mit einem simulierten Menschen, der auf die
Nachricht "Ofen anheizen" reagiert. Status wie der Fröling-Sensor in HA:
Aus -> Vorbereitung -> Anheizen -> Heizen -> Ausbrand -> Aus.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from .storage import CP


@dataclass
class WoodBoiler:
    cfg: dict[str, Any]
    seed: int = 1
    status: str = "Aus"
    phase_start: datetime | None = None
    delivered_kwh: float = 0.0
    q_kw: float = 0.0
    planned_light: datetime | None = None
    burns: int = 0
    fuel_kwh: float = 0.0
    wasted_kwh: float = 0.0  # Leistung, die der volle Puffer nicht abnehmen konnte
    log: list[str] = field(default_factory=list)

    def notify(self, now: datetime, deadline: datetime | None, persons_home: int, idx: int) -> None:
        """Nachricht "Ofen anheizen" erhalten: Mensch entscheidet, ob und wann er anheizt."""
        if self.status != "Aus" or self.planned_light is not None:
            return
        rng = np.random.default_rng([self.seed, idx, int(now.timestamp() // 60)])
        if self.cfg.get("nur_wenn_anwesend", True) and persons_home == 0:
            self.log.append(f"{now:%a %H:%M} Ofen-Nachricht: niemand da")
            return
        if rng.random() > float(self.cfg.get("reaktion_wahrscheinlichkeit", 0.9)):
            self.log.append(f"{now:%a %H:%M} Ofen-Nachricht ignoriert")
            return
        lo, hi = self.cfg.get("reaktion_verzoegerung_min", [10, 40])
        when = now + timedelta(minutes=float(rng.uniform(lo, hi)))
        if deadline is not None:
            when = max(when, deadline - timedelta(minutes=float(self.cfg.get("vorbereitung_min", 15))))
        self.planned_light = when
        self.log.append(f"{now:%a %H:%M} Ofen-Nachricht: Mensch heizt um {when:%H:%M} an")

    def light(self, now: datetime) -> None:
        if self.status == "Aus":
            self.planned_light = now
            self._set("Vorbereitung", now)

    def _set(self, status: str, now: datetime) -> None:
        self.status = status
        self.phase_start = now

    def step(self, now: datetime, dt_s: float, t_buffer_bottom: float) -> tuple[float, float, float]:
        """Liefert (Massenstrom kg/s, Vorlauftemperatur, Wärme kW) in den Puffer oben."""
        c = self.cfg
        nenn = float(c.get("nenn_kw", 15.0))
        if self.status == "Aus" and self.planned_light is not None and now >= self.planned_light:
            self._set("Vorbereitung", now)
        mins = (now - self.phase_start).total_seconds() / 60 if self.phase_start else 0.0
        q = 0.0
        if self.status == "Vorbereitung" and mins >= float(c.get("vorbereitung_min", 15)):
            self._set("Anheizen", now)
            self.burns += 1
            mins = 0.0
        if self.status == "Anheizen":
            q = nenn * min(1.0, mins / float(c.get("anheizen_min", 20)))
            if mins >= float(c.get("anheizen_min", 20)):
                self._set("Heizen", now)
        elif self.status == "Heizen":
            q = nenn
            rest_burn = float(c.get("abbrand_kwh", 50)) - nenn * float(c.get("ausbrand_min", 40)) / 120
            if self.delivered_kwh + self.wasted_kwh >= rest_burn:
                self._set("Ausbrand", now)
        elif self.status == "Ausbrand":
            dur = float(c.get("ausbrand_min", 40))
            q = nenn * max(0.0, 1 - mins / dur)
            if mins >= dur:
                self._set("Aus", now)
                self.planned_light = None
                self.delivered_kwh = 0.0
                self.wasted_kwh = 0.0
        if q <= 0:
            self.q_kw = 0.0
            return 0.0, t_buffer_bottom, 0.0
        # Voller Puffer: Kessel drosselt (Glutphase), Rest gilt als verschwendet
        t_ret = max(t_buffer_bottom, float(c.get("ruecklaufanhebung", 60.0)))
        accept = min(1.0, max(0.0, (88.0 - t_buffer_bottom) / 15.0))
        q_acc = q * accept
        e = dt_s / 3600
        self.wasted_kwh += (q - q_acc) * e
        self.delivered_kwh += q_acc * e
        self.fuel_kwh += q * e / float(c.get("wirkungsgrad", 0.9))
        self.q_kw = q_acc
        t_flow = max(float(c.get("vorlauf", 80.0)), t_ret + 5)
        m = q_acc / (CP / 1000 * max(1.0, t_flow - t_ret))
        # Rücklaufanhebung mischt Vorlauf bei; im Puffer kommt netto m bei t_flow an,
        # und es wird m bei Puffer-unten-Temperatur entnommen -> Energie: m*cp*(t_flow - t_unten)
        m_net = q_acc / (CP / 1000 * max(1.0, t_flow - t_buffer_bottom))
        return m_net, t_flow, q_acc

    @property
    def burning(self) -> bool:
        return self.status in ("Anheizen", "Heizen")

    @property
    def lock(self) -> bool:
        return self.status in ("Vorbereitung", "Anheizen", "Heizen")
