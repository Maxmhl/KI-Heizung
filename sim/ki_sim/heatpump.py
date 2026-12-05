"""Newntide R290 Master/Slave-Kaskade mit eigener Regelung, wie sie die Hardware macht.

Was HA vorgibt (Modbus): Freigabe (Coils 0/1), WW-Freigabe (Coils 1028/1029),
Heiz-Vorlaufsoll (HR 6402), WW-Soll (HR 6403). Den Rest entscheidet die WP selbst:

* Warmwasser hat Vorrang: Ist die WW-Freigabe an und der eigene WW-Fühler unter
  Soll - Hysterese, stellt die WP das Umschaltventil um und lädt (nur der Master).
* Heizen: läuft, bis der Rücklauf aus dem Puffer (unten) fast den Sollwert erreicht,
  und startet erst wieder, wenn er um die Hysterese darunter liegt.
* Inverter: moduliert auf den Sollwert; der Slave kommt dazu, wenn der Master
  länger an der Leistungsgrenze ist.
* Wiederanlaufsperre und Mindestlaufzeit je Verdichter.

COP: Carnot mit Gütegrad, Teillastbonus und Abtau-Abschlag. Das ist absichtlich ein
anderes Modell als ``cop_estimate`` im Server: der Optimierer kennt die WP nur ungefähr.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .storage import CP


@dataclass
class Unit:
    on: bool = False
    q_th_kw: float = 0.0
    p_el_kw: float = 0.0
    run_min: float = 0.0
    off_min: float = 1e9
    starts: int = 0


@dataclass
class HeatPumpCommand:
    enable: bool = False  # switch.wp_freigabe
    dhw_enable: bool = False  # switch.wp_warmwasser
    flow_setpoint: float = 40.0  # number.wp_vorlauf_soll
    dhw_setpoint: float = 52.0  # number.wp_ww_soll


@dataclass
class HeatPumpOutput:
    mode: str  # "aus" | "puffer" | "warmwasser"
    q_th_kw: float
    p_el_kw: float
    cop: float
    t_flow: float  # Vorlauf der WP
    t_return: float
    m_kg_s: float  # Durchfluss in den Puffer (nur Modus puffer)
    units_on: int


@dataclass
class HeatPumpCascade:
    cfg: dict[str, Any]
    units: list[Unit] = field(default_factory=list)
    mode: str = "aus"
    master_limit_min: float = 0.0
    valve_dhw: bool = False

    def __post_init__(self) -> None:
        if not self.units:
            self.units = [Unit() for _ in range(int(self.cfg.get("einheiten", 2)))]

    # ------------------------------------------------------------------ Kennlinien
    def q_max(self, t_out: float) -> float:
        c = self.cfg
        f = 1 + float(c.get("kapazitaet_steigung", 0.018)) * (t_out - 7.0)
        return float(c.get("nenn_kw", 16.0)) * min(1.1, max(0.45, f))

    def q_min(self) -> float:
        return float(self.cfg.get("nenn_kw", 16.0)) * float(self.cfg.get("min_modulation", 0.3))

    def cop(self, t_out: float, t_flow: float, load: float) -> float:
        t_cond = t_flow + 3.0 + 273.15
        t_evap = t_out - 7.0 + 273.15
        carnot = t_cond / max(8.0, t_cond - t_evap)
        eta = float(self.cfg.get("guetegrad", 0.48))
        if load < 0.35:
            eta *= 0.93  # Taktnähe an der Modulationsgrenze
        elif load < 0.7:
            eta *= 1.05  # Teillast: größere Wärmetauscherflächen je kW
        if -7.0 < t_out < 4.0:
            eta *= float(self.cfg.get("abtau_faktor", 0.92))
        return max(1.2, min(7.5, eta * carnot))

    @property
    def running(self) -> bool:
        return any(u.on for u in self.units)

    @property
    def starts(self) -> int:
        return sum(u.starts for u in self.units)

    # ------------------------------------------------------------------ Regelung
    def step(
        self,
        dt_min: float,
        cmd: HeatPumpCommand,
        t_out: float,
        t_buffer_bottom: float,
        t_dhw_sensor: float,
        t_coil: float,
        coil_ua_kw_k: float,
    ) -> HeatPumpOutput:
        c = self.cfg
        hyst = float(c.get("hysterese_k", 5.0))
        stop_gap = float(c.get("stopp_abstand_k", 2.0))
        ww_hyst = float(c.get("ww_hysterese_k", 5.0))
        need_enable = bool(c.get("ww_braucht_freigabe", True))

        dhw_ok = cmd.dhw_enable and (cmd.enable or not need_enable)
        if dhw_ok and self.mode == "warmwasser":
            dhw_demand = t_dhw_sensor < cmd.dhw_setpoint
        else:
            dhw_demand = dhw_ok and t_dhw_sensor < cmd.dhw_setpoint - ww_hyst
        if cmd.enable and self.mode == "puffer":
            heat_demand = t_buffer_bottom < cmd.flow_setpoint - stop_gap
        else:
            heat_demand = cmd.enable and t_buffer_bottom < cmd.flow_setpoint - hyst

        want = "warmwasser" if dhw_demand else "puffer" if heat_demand else "aus"
        # Mindestlaufzeit: ein laufender Verdichter bleibt kurz an (Wärme geht dann in den Puffer)
        min_run = float(c.get("min_lauf_min", 5))
        if want == "aus" and self.running and cmd.enable and any(u.on and u.run_min < min_run for u in self.units):
            want = self.mode if self.mode != "aus" else "puffer"
            if want == "warmwasser" and not dhw_ok:
                want = "puffer"
        self.mode = want
        self.valve_dhw = want == "warmwasser"

        n_units = len(self.units)
        qmax = self.q_max(t_out)
        qmin = self.q_min()
        m_unit = float(c.get("durchfluss_kg_s", 0.76))
        vmax = float(c.get("vorlauf_max", 70.0))
        min_off = float(c.get("min_aus_min", 5))

        target_units = 0
        q_unit = 0.0
        t_flow = t_return = t_buffer_bottom
        m_total = 0.0
        if want == "warmwasser":
            target_units = min(n_units, int(c.get("ww_einheiten", 1)))
            # Leistung begrenzt durch den Wärmetauscher und den maximalen Vorlauf
            q_coil = coil_ua_kw_k * max(0.0, (min(vmax, cmd.dhw_setpoint + 10) - 2.5) - t_coil)
            q_unit = max(qmin, min(qmax, q_coil / max(1, target_units)))
            t_flow = t_coil + q_unit * target_units / coil_ua_kw_k + 2.5
            t_return = t_flow - q_unit / (m_unit * CP / 1000)
        elif want == "puffer":
            need = m_unit * CP / 1000 * max(0.0, min(cmd.flow_setpoint, vmax) - t_buffer_bottom)
            master_saturated = need > qmax * 0.98
            self.master_limit_min = self.master_limit_min + dt_min if master_saturated else 0.0
            target_units = 1
            if n_units > 1 and (self.master_limit_min >= float(c.get("slave_verzoegerung_min", 10))
                                or (self.units[1].on and need > 0.5 * qmax)):
                target_units = n_units
            q_unit = max(qmin, min(qmax, need))
            m_total = m_unit * target_units
            t_return = t_buffer_bottom
            t_flow = t_return + q_unit / (m_unit * CP / 1000)

        # Einheiten schalten (Wiederanlaufsperre beachten)
        active = 0
        for i, u in enumerate(self.units):
            should = i < target_units
            if should and not u.on and u.off_min < min_off:
                should = False
            if not should and u.on and u.run_min < min_run and want != "aus":
                should = True  # Mindestlaufzeit
            if should and not u.on:
                u.starts += 1
                u.run_min = 0.0
            if not should and u.on:
                u.off_min = 0.0
            u.on = should
            if u.on:
                active += 1
                u.run_min += dt_min
            else:
                u.off_min += dt_min

        load = q_unit / float(c.get("nenn_kw", 16.0)) if active else 0.0
        cop = self.cop(t_out, t_flow, load) if active else 0.0
        q_total = q_unit * active
        p_el = 0.0
        for u in self.units:
            if u.on:
                u.q_th_kw = q_unit
                u.p_el_kw = q_unit / cop + float(c.get("pumpe_kw", 0.06))
            else:
                u.q_th_kw = 0.0
                u.p_el_kw = float(c.get("standby_kw", 0.015))
            p_el += u.p_el_kw
        if want == "puffer":
            m_total = m_unit * active
        return HeatPumpOutput(
            mode=want if active else "aus",
            q_th_kw=q_total,
            p_el_kw=p_el,
            cop=q_total / p_el if active and p_el > 0 else 0.0,
            t_flow=t_flow if active else t_buffer_bottom,
            t_return=t_return,
            m_kg_s=m_total if want == "puffer" else 0.0,
            units_on=active,
        )
