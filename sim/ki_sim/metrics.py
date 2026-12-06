"""Kennzahlen eines Laufs: Energie, Kosten, COP, Komfort, Takten, Legionellen."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .plant import Plant, StepResult


@dataclass
class Metrics:
    soll: float
    toleranz: float
    einspeisung_ct: float
    holz_ct: float
    minutes: float = 0.0
    wp_el_kwh: float = 0.0
    wp_th_kwh: float = 0.0
    wp_th_puffer_kwh: float = 0.0
    wp_th_ww_kwh: float = 0.0
    rod_kwh: float = 0.0
    wood_kwh: float = 0.0
    heating_kwh: float = 0.0
    dhw_kwh: float = 0.0
    grid_kwh: float = 0.0
    export_kwh: float = 0.0
    pv_kwh: float = 0.0
    house_kwh: float = 0.0
    cost_ct: float = 0.0
    heat_cost_ct: float = 0.0
    revenue_ct: float = 0.0
    room_kh: float = 0.0
    overheat_kh: float = 0.0
    dhw_cold_min: float = 0.0
    cold_showers: int = 0
    ki_min: float = 0.0
    buffer_max: float = 0.0
    legionella_hits: list[str] = field(default_factory=list)
    _in_cold_shower: bool = False
    _ww60: bool = False

    def add(self, now: datetime, dt_s: float, r: StepResult, plant: Plant, price_ct: float, modus: str) -> None:
        h = dt_s / 3600
        self.minutes += dt_s / 60
        hp = r.wp
        if hp:
            self.wp_el_kwh += hp.p_el_kw * h
            self.wp_th_kwh += hp.q_th_kw * h
            if hp.mode == "warmwasser":
                self.wp_th_ww_kwh += hp.q_th_kw * h
            elif hp.mode == "puffer":
                self.wp_th_puffer_kwh += hp.q_th_kw * h
        self.rod_kwh += r.rod_kw * h
        self.wood_kwh += r.wood_kw * h
        self.heating_kwh += r.heating_kw * h
        self.dhw_kwh += r.dhw_draw_kw * h
        self.grid_kwh += r.grid_import_kw * h
        self.export_kwh += r.grid_export_kw * h
        self.pv_kwh += r.pv_kw * h
        self.house_kwh += r.house_kw * h
        self.cost_ct += r.grid_import_kw * h * price_ct
        self.revenue_ct += r.grid_export_kw * h * self.einspeisung_ct
        heat_el = (hp.p_el_kw if hp else 0.0) + r.rod_kw
        if r.house_kw > 0:
            self.heat_cost_ct += r.grid_import_kw * min(1.0, heat_el / r.house_kw) * h * price_ct
        heating_season = r.t_out < float(plant.cfg["haus"].get("heizgrenze", 16))
        for c in plant.house.circuits:
            self.room_kh += max(0.0, self.soll - self.toleranz - c.t_air) * h
            if heating_season:  # im Sommer ist es ohne Kühlung eben warm
                self.overheat_kh += max(0.0, c.t_air - (self.soll + 2.0)) * h
        if r.dhw_t_delivered is not None and r.dhw_t_delivered < 39.0:
            self.dhw_cold_min += dt_s / 60
        shower_cold = "dusche" in r.draw_kinds and r.dhw_t_delivered is not None and r.dhw_t_delivered < 38.0
        if shower_cold and not self._in_cold_shower:
            self.cold_showers += 1
        self._in_cold_shower = shower_cold or ("dusche" in r.draw_kinds and self._in_cold_shower)
        if "dusche" not in r.draw_kinds:
            self._in_cold_shower = False
        top = float(plant.dhw.temps[plant.cfg["warmwasser"]["fuehler_oben"]])
        # Ein Hub zählt beim Erreichen von 60 °C; neu scharf erst, wenn der Speicher wieder abgekühlt ist
        if top >= 60.0 and not self._ww60:
            self.legionella_hits.append(now.isoformat())
            self._ww60 = True
        elif top < 58.0:
            self._ww60 = False
        if modus == "ki":
            self.ki_min += dt_s / 60
        self.buffer_max = max(self.buffer_max, float(plant.buffer.temps.max()))

    def kpi(self, now: datetime, wp_starts: int, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        el = self.wp_el_kwh + self.rod_kwh
        out = {
            "time": now.isoformat(),
            "tage": round(self.minutes / 1440, 3),
            "strom_kwh": round(el, 2),
            "wp_strom_kwh": round(self.wp_el_kwh, 2),
            "waerme_kwh": round(self.wp_th_kwh, 2),
            "waerme_ww_kwh": round(self.wp_th_ww_kwh, 2),
            "scop": round(self.wp_th_kwh / self.wp_el_kwh, 2) if self.wp_el_kwh > 0.01 else None,
            "heizstab_kwh": round(self.rod_kwh, 2),
            "holz_kwh": round(self.wood_kwh, 2),
            "heizkreise_kwh": round(self.heating_kwh, 2),
            "zapfung_kwh": round(self.dhw_kwh, 2),
            "netz_kwh": round(self.grid_kwh, 2),
            "einspeisung_kwh": round(self.export_kwh, 2),
            "pv_kwh": round(self.pv_kwh, 2),
            "pv_eigen_kwh": round(self.pv_kwh - self.export_kwh, 2),
            "haus_kwh": round(self.house_kwh, 2),
            "kosten_eur": round((self.cost_ct - self.revenue_ct) / 100, 2),
            "strom_heizung_eur": round(self.heat_cost_ct / 100, 2),
            "holz_eur": round(self.wood_kwh / 0.9 * self.holz_ct / 100, 2),
            "wp_starts": wp_starts,
            "komfort_raum_kh": round(self.room_kh, 2),
            "ueberheizung_kh": round(self.overheat_kh, 2),
            "komfort_ww_min": round(self.dhw_cold_min, 1),
            "kalte_duschen": self.cold_showers,
            "legionellen_huebe": len(self.legionella_hits),
            "puffer_max_c": round(self.buffer_max, 1),
            "ki_anteil": round(self.ki_min / self.minutes, 3) if self.minutes else 0.0,
        }
        out["gesamt_eur"] = round(out["kosten_eur"] + out["holz_eur"], 2)
        if extra:
            out.update(extra)
        return out
