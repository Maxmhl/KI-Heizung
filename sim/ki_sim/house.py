"""Haus mit drei Heizkreisen: je Kreis ein 2R2C-Raummodell (Luft + Baumasse).

* Mischer je Heizkreis mit eigener Heizkurve; er kann nicht heißer als Puffer oben.
* Heizflächen (Fußboden/Heizkörper) mit Kennlinie Q ~ ΔT^n; die Rücklauftemperatur
  folgt aus dem exponentiellen Temperaturverlauf entlang der Heizfläche.
* Thermostate: "offen" (Ventile auf, Regelung über den Vorlauf) oder "p_regler"
  (Proportionalventil, 1 K P-Band um den Raumsollwert).
* Gewinne: Personen, Geräte, Sonne durch die Fenster.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .storage import CP


@dataclass
class Circuit:
    cfg: dict[str, Any]
    t_air: float
    t_mass: float
    pump_on: bool = False
    setpoint: float = 21.0  # Thermostat-Sollwert (Notkühlung setzt 26 °C)
    q_kw: float = 0.0
    t_flow: float = 20.0
    t_return: float = 20.0
    m_kg_s: float = 0.0  # aus dem Puffer entnommen
    extra_ua: float = 0.0  # Ereignis "Fenster offen" (kW/K zusätzliche Lüftung)

    @property
    def name(self) -> str:
        return self.cfg["name"]

    def curve(self, t_out: float) -> float:
        k = self.cfg.get("heizkurve", {})
        v = float(k.get("fusspunkt", 25)) + float(k.get("steigung", 0.6)) * max(0.0, 20.0 - t_out)
        return min(float(k.get("max", 55)), v)

    def _emitter(self) -> tuple[float, float, float]:
        e = self.cfg["emitter"]
        q = float(e["q_nenn_kw"])
        dt_mean = (float(e["vorlauf"]) + float(e["ruecklauf"])) / 2 - float(e["raum"])
        m_nom = q / (CP / 1000 * (float(e["vorlauf"]) - float(e["ruecklauf"])))
        return q / dt_mean ** float(e.get("exponent", 1.2)), m_nom, float(e.get("exponent", 1.2))

    def heat_exchange(self, t_buffer_top: float, t_out: float) -> None:
        """Vorlauf, Wärmeabgabe, Rücklauf und Pufferentnahme für diesen Schritt bestimmen."""
        k_em, m_nom, n = self._emitter()
        if not self.pump_on:
            self.q_kw, self.m_kg_s, self.t_flow, self.t_return = 0.0, 0.0, self.t_air, self.t_air
            return
        valve = 1.0
        if self.cfg.get("thermostat", "offen") == "p_regler":
            valve = min(1.0, max(0.0, (self.setpoint + 0.5 - self.t_air) / 1.0))
        t_flow = min(self.curve(t_out), t_buffer_top)
        m = m_nom * max(valve, 1e-6)
        if t_flow <= self.t_air + 0.1 or valve <= 0.0:
            self.q_kw, self.m_kg_s, self.t_flow, self.t_return = 0.0, 0.0, t_flow, t_flow
            return
        # Effektiver UA-Wert bei aktueller Übertemperatur (Exponent), dann exponentieller Verlauf
        dt_guess = max(0.5, (t_flow + self.t_return) / 2 - self.t_air) if self.t_return > self.t_air else max(0.5, t_flow - self.t_air) * 0.7
        ua = k_em * dt_guess ** (n - 1)  # kW/K
        ratio = math.exp(-ua / (m * CP / 1000))
        t_ret = self.t_air + (t_flow - self.t_air) * ratio
        q = m * CP / 1000 * (t_flow - t_ret)
        self.q_kw, self.t_flow, self.t_return = q, t_flow, t_ret
        # Mischer: nur so viel Pufferwasser, wie für den Vorlauf nötig ist
        if t_buffer_top - t_ret > 0.1:
            self.m_kg_s = m * (t_flow - t_ret) / (t_buffer_top - t_ret)
        else:
            self.m_kg_s = m

    def step(self, dt_h: float, t_out: float, ghi: float, gains_kw: float) -> None:
        c = self.cfg
        ua = float(c["ua_kw_k"])
        vent = 0.4 * ua + self.extra_ua
        h_am = float(c["h_luft_masse_kw_k"])
        c_a = float(c["c_luft_kwh_k"])
        c_m = float(c["c_masse_kwh_k"])
        share = float(c["emitter"].get("anteil_masse", 0.5))
        solar = float(c.get("fenster_m2", 0.0)) * ghi * 0.5 / 1000  # g-Wert ~0,5
        # 40 % der Verluste direkt aus der Luft (Lüftung), 60 % über die Hülle (Masse)
        q_air = (h_am * (self.t_mass - self.t_air) + vent * (t_out - self.t_air)
                 + (1 - share) * self.q_kw + 0.6 * gains_kw + 0.3 * solar)
        q_mass = (h_am * (self.t_air - self.t_mass) + 0.6 * ua * (t_out - self.t_mass)
                  + share * self.q_kw + 0.4 * gains_kw + 0.7 * solar)
        # stabil auch bei großem dt: Luftknoten mit Unterschritten
        sub = max(1, int(math.ceil(dt_h * (h_am + vent) / c_a / 0.3)))
        h = dt_h / sub
        for _ in range(sub):
            q_air = (h_am * (self.t_mass - self.t_air) + vent * (t_out - self.t_air)
                     + (1 - share) * self.q_kw + 0.6 * gains_kw + 0.3 * solar)
            self.t_air += q_air * h / c_a
        self.t_mass += q_mass * dt_h / c_m


class House:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.circuits = [
            Circuit(c, float(c.get("start", 21.0)), float(c.get("start", 21.0)) - 0.3, setpoint=float(cfg.get("soll", 21.0)))
            for c in cfg["heizkreise"]
        ]

    @property
    def ua_total(self) -> float:
        return sum(float(c.cfg["ua_kw_k"]) for c in self.circuits)
