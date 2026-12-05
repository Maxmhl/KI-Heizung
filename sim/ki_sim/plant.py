"""Die ganze Anlage: Wetter, Haus, Puffer, Warmwasser, WP-Kaskade, Holzkessel, PV, Batterie.

``Plant.step`` rechnet einen Zeitschritt (Standard 60 s) mit den Stellgrößen, die HA
(oder die nachgebildete HA-Logik) gesetzt hat. ``Plant.sensors`` liefert die
Messwerte unter den Entity-Namen des HA-Pakets.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from .electrical import Battery, base_load_kw
from .heatpump import HeatPumpCascade, HeatPumpCommand, HeatPumpOutput
from .house import House
from .occupants import Occupants
from .storage import CP, StratifiedTank, Stream
from .weather import Weather, pv_kw_from_ghi
from .wood import WoodBoiler


@dataclass
class Actuators:
    """Was HA schaltet (Entities des HA-Pakets)."""

    wp_freigabe: bool = False
    wp_warmwasser: bool = True
    wp_vorlauf_soll: float = 45.0
    wp_ww_soll: float = 52.0
    heizstab: bool = False
    pumpen: list[bool] = field(default_factory=lambda: [True, True, True])
    raum_soll: list[float] = field(default_factory=lambda: [21.0, 21.0, 21.0])


@dataclass
class StepResult:
    t_out: float = 0.0
    ghi: float = 0.0
    wp: HeatPumpOutput | None = None
    rod_kw: float = 0.0
    wood_kw: float = 0.0
    heating_kw: float = 0.0
    dhw_draw_kw: float = 0.0
    dhw_t_delivered: float | None = None
    draw_kinds: list[str] = field(default_factory=list)
    persons: int = 0
    pv_kw: float = 0.0
    base_kw: float = 0.0
    house_kw: float = 0.0
    battery_kw: float = 0.0
    grid_import_kw: float = 0.0
    grid_export_kw: float = 0.0


class Plant:
    def __init__(self, anlage: dict[str, Any], start: datetime, days: float, seed: int = 1,
                 weather: Weather | None = None) -> None:
        self.cfg = anlage
        self.tz = start.tzinfo
        self.now = start
        self.seed = seed
        ort = anlage["ort"]
        self.weather = weather or Weather(anlage["wetter"], ort["lat"], ort["lon"], start, days)
        p = anlage["puffer"]
        k = int(p.get("knoten_je_puffer", 6))
        temps = []
        for tank in p["start"]:
            temps.extend(np.interp(np.linspace(0, 2, k), [0, 1, 2], tank))
        n_tanks = int(p.get("anzahl", 3))
        self.buffer = StratifiedTank(
            volume_l=float(p["volume_l"] if "volume_l" in p else p.get("volumen_l", 1000)) * n_tanks,
            temps=np.array(temps),
            loss_w_per_k=float(p.get("verlust_w_je_k", 2.5)) * n_tanks,
            t_ambient=float(p.get("raum_temp", 15.0)),
            groups=[(i * k, (i + 1) * k) for i in range(n_tanks)],
        )
        self.k = k
        w = anlage["warmwasser"]
        nw = int(w.get("knoten", 8))
        self.dhw = StratifiedTank(
            volume_l=float(w.get("volumen_l", 800)),
            temps=np.interp(np.arange(nw), [w["fuehler_oben"], w["fuehler_unten"]], w["start"]),
            loss_w_per_k=float(w.get("verlust_w_je_k", 2.2)),
            t_ambient=float(p.get("raum_temp", 15.0)),
        )
        self.hp = HeatPumpCascade(anlage["waermepumpe"])
        self.house = House(anlage["haus"])
        self.wood = WoodBoiler(anlage["holz"], seed=seed)
        self.occupants = Occupants(anlage["bewohner"], self.tz, seed=seed)
        self.battery = Battery.from_cfg(anlage["strom"])
        self.act = Actuators(raum_soll=[float(anlage["haus"].get("soll", 21.0))] * len(self.house.circuits))
        self.last = StepResult()
        self.faults: dict[str, float | None] = {}  # Sensorfehler: Entity -> Wert (None = nicht verfügbar)
        self.t_offset = 0.0  # Ereignis "Außentemperatur": Abweichung von Wetter und Prognose

    # ------------------------------------------------------------------ Sensoren
    def buffer_sensors(self) -> list[list[float]]:
        T, k = self.buffer.temps, self.k
        out = []
        for i in range(len(self.buffer.groups)):
            a = i * k
            out.append([float(T[a]), float((T[a + (k - 1) // 2] + T[a + k // 2]) / 2), float(T[a + k - 1])])
        return out

    def sensors(self) -> dict[str, float | None]:
        """Messwerte unter den Entity-IDs des HA-Pakets (ohne Domain-Präfix 'sensor.')."""
        w = self.cfg["warmwasser"]
        s: dict[str, float | None] = {}
        for i, tank in enumerate(self.buffer_sensors(), start=1):
            for pos, v in zip(("oben", "mitte", "unten"), tank):
                s[f"puffer{i}_{pos}"] = round(v, 2)
        s["warmwasser_oben"] = round(float(self.dhw.temps[w["fuehler_oben"]]), 2)
        s["warmwasser_unten"] = round(float(self.dhw.temps[w["fuehler_unten"]]), 2)
        s["aussentemperatur"] = round(self.weather.at(self.now)[0] + self.t_offset, 2)
        for c in self.house.circuits:
            s[f"raum_{c.name}_temperatur"] = round(c.t_air, 2)
        s.update(self.faults)
        return s

    # ------------------------------------------------------------------ Schritt
    def step(self, dt_s: float = 60.0) -> StepResult:
        now = self.now
        cfg = self.cfg
        r = StepResult()
        t_out, ghi = self.weather.at(now + timedelta(seconds=dt_s / 2))
        t_out += self.t_offset
        r.t_out, r.ghi = t_out, ghi
        r.persons = self.occupants.persons_home(now)
        a = self.act
        w = cfg["warmwasser"]

        # Wärmepumpe
        coil = w.get("wendel_knoten", [4, 5, 6, 7])
        t_coil = float(np.mean(self.dhw.temps[coil]))
        hp_out = self.hp.step(
            dt_s / 60,
            HeatPumpCommand(a.wp_freigabe, a.wp_warmwasser, a.wp_vorlauf_soll, a.wp_ww_soll),
            t_out,
            float(self.buffer.temps[-1]),
            float(self.dhw.temps[int(w.get("wp_fuehler", 3))]),
            t_coil,
            float(w.get("wendel_ua_kw_k", 1.8)),
        )
        r.wp = hp_out

        # Heizkreise
        streams: list[Stream] = []
        nb = self.buffer.n
        for c, pump, sp in zip(self.house.circuits, a.pumpen, a.raum_soll):
            c.pump_on = bool(pump)
            c.setpoint = sp
            c.heat_exchange(float(self.buffer.temps[0]), t_out)
            if c.m_kg_s > 0:
                streams.append(Stream(c.m_kg_s, c.t_return, nb - 1, 0))
            r.heating_kw += c.q_kw
        if hp_out.mode == "puffer" and hp_out.m_kg_s > 0:
            streams.append(Stream(hp_out.m_kg_s, hp_out.t_flow, 0, nb - 1))
        m_w, t_w, q_w = self.wood.step(now, dt_s, float(self.buffer.temps[-1]))
        r.wood_kw = q_w
        if m_w > 0:
            streams.append(Stream(m_w, t_w, 0, nb - 1))
        self.buffer.step(dt_s, streams)

        # Warmwasser: Zapfungen, WP-Wendel, Heizstab
        dstreams: list[Stream] = []
        heat = np.zeros(self.dhw.n)
        t_cold = float(w.get("kaltwasser", 12.0))
        t_top = float(self.dhw.temps[0])
        draws = self.occupants.active_draws(now)
        for d in draws:
            if t_top > d.t_use:
                m_hot = d.l_min / 60 * (d.t_use - t_cold) / (t_top - t_cold)
            else:
                m_hot = d.l_min / 60
            dstreams.append(Stream(m_hot, t_cold, self.dhw.n - 1, 0))
            r.dhw_draw_kw += m_hot * CP / 1000 * (t_top - t_cold)
            r.draw_kinds.append(d.kind)
            delivered = min(t_top, d.t_use)
            r.dhw_t_delivered = delivered if r.dhw_t_delivered is None else min(r.dhw_t_delivered, delivered)
        if hp_out.mode == "warmwasser" and hp_out.q_th_kw > 0:
            weights = np.maximum(0.0, hp_out.t_flow - self.dhw.temps[coil])
            if weights.sum() > 0:
                heat[coil] += hp_out.q_th_kw * 1000 * weights / weights.sum()
        rod_node = int(w.get("heizstab_knoten", 3))
        if a.heizstab and self.dhw.temps[rod_node] < float(w.get("heizstab_thermostat", 75)):
            r.rod_kw = float(w.get("heizstab_kw", 2.0))
            heat[rod_node] += r.rod_kw * 1000
        self.dhw.step(dt_s, dstreams, heat)

        # Räume
        gains = r.persons * float(cfg["bewohner"].get("waerme_je_person_w", 80)) / 1000
        n_c = len(self.house.circuits)
        for c in self.house.circuits:
            c.step(dt_s / 3600, t_out, ghi, gains / n_c + 0.15)

        # Strom
        st = cfg["strom"]
        r.pv_kw = pv_kw_from_ghi(ghi, t_out, st)
        r.base_kw = base_load_kw(now, r.persons, st, self.tz, self.seed)
        pump_kw = 0.04 * sum(1 for c in self.house.circuits if c.pump_on)
        r.house_kw = r.base_kw + pump_kw + hp_out.p_el_kw + r.rod_kw
        r.battery_kw = self.battery.step(r.pv_kw - r.house_kw, dt_s / 3600)
        net = r.house_kw - r.pv_kw + r.battery_kw
        r.grid_import_kw = max(0.0, net)
        r.grid_export_kw = max(0.0, -net)
        self.last = r
        self.now = now + timedelta(seconds=dt_s)
        return r

    # ------------------------------------------------------------------ Telemetrie
    def telemetry(self, controller: str, price_ct: float) -> dict[str, Any]:
        r = self.last
        hp = r.wp
        return {
            "time": self.now.isoformat(),
            "controller": controller,
            "outdoor": round(r.t_out, 2),
            "solar_wm2": round(r.ghi, 1),
            "puffer": [[round(v, 2) for v in tank] for tank in self.buffer_sensors()],
            "ww": [round(float(self.dhw.temps[self.cfg["warmwasser"]["fuehler_oben"]]), 2),
                   round(float(self.dhw.temps[self.cfg["warmwasser"]["fuehler_unten"]]), 2)],
            "raeume": {c.name: round(c.t_air, 2) for c in self.house.circuits},
            "raum_soll": float(self.cfg["haus"].get("soll", 21.0)),
            "wp": {
                "on": bool(hp and hp.units_on),
                "units": hp.units_on if hp else 0,
                "mode": hp.mode if hp else "aus",
                "q_th_kw": round(hp.q_th_kw, 2) if hp else 0.0,
                "p_el_kw": round(hp.p_el_kw, 3) if hp else 0.0,
                "cop": round(hp.cop, 2) if hp else 0.0,
                "flow_c": round(hp.t_flow, 1) if hp else None,
                "return_c": round(hp.t_return, 1) if hp else None,
            },
            "heizstab": r.rod_kw > 0,
            "holz": {"status": self.wood.status, "brennt": self.wood.burning, "kw": round(r.wood_kw, 2)},
            "heizkreise_kw": round(r.heating_kw, 2),
            "heizkreise": [{"name": c.name, "vorlauf": round(c.t_flow, 1), "ruecklauf": round(c.t_return, 1),
                            "kw": round(c.q_kw, 2), "pumpe": c.pump_on} for c in self.house.circuits],
            "zapfung_kw": round(r.dhw_draw_kw, 2),
            "dusche": "dusche" in r.draw_kinds,
            "anwesend": r.persons,
            "pv_kw": round(r.pv_kw, 2),
            "haus_kw": round(r.house_kw, 2),
            "batterie_soc": round(self.battery.soc_pct, 1),
            "batterie_kw": round(r.battery_kw, 2),
            "netz_bezug_kw": round(r.grid_import_kw, 2),
            "netz_einspeisung_kw": round(r.grid_export_kw, 2),
            "preis_ct": price_ct,
        }
