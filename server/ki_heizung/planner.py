"""Baut aus Anlagenzustand, Prognosen und Tarif den Fahrplan für Home Assistant.

Ausgabe sind zwei MQTT-Nachrichten:

* ``heizung/plan``: der ganze Plan (fürs Dashboard und zur Nachvollziehbarkeit)
* ``heizung/plan/aktuell``: nur der gerade gültige Schritt, mit ``valid_until``.
  HA führt ihn nur aus, solange ``now() < valid_until``. Eine veraltete
  (retained) Nachricht nach einem Absturz wird so automatisch ignoriert, und der
  Fallback greift.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from .buffer import CP_KWH_PER_L_K, BufferStack
from .learning import Excitation
from .optimizer import wp_capacity_kw, OptimizerConfig, OptimizerInput, OptimizerResult, optimize
from .rc_model import HouseHeatModel, cop_estimate
from .tariff import TimeOfUseTariff

PLAN_VERSION = 2
GRACE = timedelta(minutes=5)


@dataclass
class PlantSnapshot:
    """Was HA per ``heizung/state`` meldet (bereits ausgewertet)."""

    now: datetime
    t_out: float
    buffer: BufferStack
    dhw: BufferStack | None  # None bei Frischwasserstation
    wp_on: bool = False
    wp_mode: str = "puffer"
    wp_run_steps: int = 0
    wp_off_steps: int = 0
    wp_locked_until: datetime | None = None  # Holz-Sperre, Taktsperre, Störung
    wood_burning: bool = False
    wood_lock: bool = False  # "Ich heize gleich an" aktiv
    manual_override_rooms: list[str] = field(default_factory=list)
    last_legionella: datetime | None = None
    pv_forecast: list[tuple[datetime, float]] = field(default_factory=list)  # (Zeit, kW)
    battery_soc_pct: float | None = None


@dataclass
class PlannerConfig:
    horizon_h: float = 48
    t_return: float = 30.0  # °C, Bezug für Puffer-Energie
    t_required_flow: float = 40.0  # °C, Vorlauf Heizkreise (wird aus dem Modell überschrieben)
    buffer_t_max: float = 80.0  # °C, bis hier darf geplant werden
    buffer_reserve_min_kwh: float = 15.0
    # So viel Liter oben im Puffer müssen mindestens die Vorlauftemperatur der Heizkurve haben
    # (Heizkörper-Kreis bei Frost). Puffer sind in Reihe: oben ist der erste Speicher.
    buffer_hot_volume_l: float = 1000.0
    # "brauchwasser": Heizwasser-Puffer, der die Frischwasserstation versorgt (keine Legionellen)
    # "speicher": Trinkwasserspeicher (Legionellenschutz nötig)
    # "friwa": Station hängt direkt am Heizungspuffer
    dhw_mode: str = "speicher"
    dhw_t_cold: float = 12.0
    dhw_t_wp_max: float = 52.0  # WP lädt WW höchstens bis hier (Effizienz)
    dhw_t_min: float = 45.0
    legionella_temp: float = 60.0
    legionella_interval_days: float = 7.0
    # Spätestens so lange nach Fälligkeit muss der Hub erledigt sein. Ohne feste Frist schiebt
    # jede neue Planung den günstigsten Block wieder in den nächsten Tag und er kommt nie.
    legionella_grace_h: float = 24.0
    # WW-Soll der WP beim Hub etwas über 60 °C: Sie stoppt, sobald ihr eigener Fühler den Soll
    # erreicht; oben im Speicher sollen sicher 60 °C ankommen.
    legionella_wp_margin_k: float = 2.0
    legionella_by: str = "wp"  # "wp" (effizienter) oder "heizstab" (Reserve)
    t_room_target: float = 21.0
    base_load_kw: float = 0.6  # Hausverbrauch ohne WP/Heizstab (Startwert, später gelernt)
    model_version: str = "rc-0.1"


def plan(
    snap: PlantSnapshot,
    tariff: TimeOfUseTariff,
    t_out_forecast: list[float],
    solar_forecast: list[float],
    dhw_profile_kw: list[float],
    house: HouseHeatModel,
    pcfg: PlannerConfig,
    ocfg: OptimizerConfig,
    excitation: Excitation | None = None,
    base_load_kw: list[float] | None = None,
) -> tuple[dict[str, Any], OptimizerResult]:
    if not math.isfinite(ocfg.step_h) or ocfg.step_h <= 0:
        raise ValueError("Optimizer step_h muss positiv und endlich sein")
    if not math.isfinite(pcfg.horizon_h) or pcfg.horizon_h <= 0:
        raise ValueError("Planungshorizont muss positiv und endlich sein")
    ratio = pcfg.horizon_h / ocfg.step_h
    if not math.isclose(ratio, round(ratio), rel_tol=0.0, abs_tol=1e-8):
        raise ValueError("horizon_h muss ein ganzzahliges Vielfaches von step_h sein")
    if snap.now.tzinfo is None or snap.now.utcoffset() is None:
        raise ValueError("PlantSnapshot.now muss eine zeitzonenbewusste Zeit sein")
    if not math.isfinite(snap.t_out) or not -60 <= snap.t_out <= 60:
        raise ValueError("Außentemperatur fehlt oder liegt außerhalb des plausiblen Bereichs")
    if pcfg.dhw_mode not in ("speicher", "brauchwasser", "friwa"):
        raise ValueError("Unbekannter dhw_mode")
    if snap.wp_mode not in ("puffer", "warmwasser") or snap.wp_run_steps < 0 or snap.wp_off_steps < 0:
        raise ValueError("Ungültiger aktueller WP-Ventilmodus oder Laufzeit")
    if pcfg.dhw_mode == "speicher" and pcfg.legionella_by not in ("wp", "heizstab"):
        raise ValueError("legionella_by muss 'wp' oder 'heizstab' sein")
    if pcfg.legionella_interval_days <= 0 or pcfg.dhw_t_min > pcfg.dhw_t_wp_max:
        raise ValueError("Ungültige Warmwasser- oder Legionellenparameter")
    if pcfg.buffer_t_max <= pcfg.t_return or pcfg.dhw_t_wp_max <= pcfg.dhw_t_cold:
        raise ValueError("Ungültige Speicher-Temperaturgrenzen")
    if pcfg.dhw_mode in ("speicher", "brauchwasser") and snap.dhw is None:
        raise ValueError("Warmwasserspeicher-Modus aktiv, aber keine gültigen WW-Fühlerdaten vorhanden")
    if snap.wp_locked_until is not None and (
        snap.wp_locked_until.tzinfo is None or snap.wp_locked_until.utcoffset() is None
    ):
        raise ValueError("wp_locked_until muss zeitzonenbewusst sein")
    if snap.last_legionella is not None and (
        snap.last_legionella.tzinfo is None or snap.last_legionella.utcoffset() is None
    ):
        raise ValueError("last_legionella muss zeitzonenbewusst sein")
    if snap.pv_forecast and ocfg.battery_kwh > 0 and snap.battery_soc_pct is None:
        raise ValueError("Batterie-SoC fehlt – keine belastbare PV/Batterie-Optimierung möglich")
    for series_name, values in (("t_out_forecast", t_out_forecast), ("solar_forecast", solar_forecast),
                                ("dhw_profile_kw", dhw_profile_kw)):
        if any(not math.isfinite(float(v)) for v in values):
            raise ValueError(f"{series_name} enthält NaN/Inf")
    if any(float(v) < 0 for v in solar_forecast + dhw_profile_kw):
        raise ValueError("Solar- und Warmwasserprognosen dürfen nicht negativ sein")
    if any(not -60 <= float(v) <= 60 for v in t_out_forecast):
        raise ValueError("Außentemperaturprognose außerhalb des plausiblen Bereichs")
    if base_load_kw is not None and any(not math.isfinite(float(v)) or float(v) < 0 for v in base_load_kw):
        raise ValueError("Hauslastprognose enthält ungültige Werte")
    dt = timedelta(hours=ocfg.step_h)
    N = int(round(ratio))
    start = _floor(snap.now, dt)
    wood_allowed = [pcfg_time_allowed(_plus_elapsed(start, t * dt), ocfg.wood_hours) for t in range(N)]
    prices = tariff.series(start, N, dt)
    t_out = _fit_len(t_out_forecast, N, snap.t_out)
    solar = _fit_len(solar_forecast, N, 0.0)
    dhw_kw = _fit_len(dhw_profile_kw, N, 0.0)

    heat = [house.demand_kw(pcfg.t_room_target, to, so) for to, so in zip(t_out, solar)]
    flow = [_heating_curve(to, pcfg) for to in t_out]
    cop_b = [cop_estimate(to, f + 5) for to, f in zip(t_out, flow)]
    cop_d = [cop_estimate(to, pcfg.dhw_t_wp_max + 3) for to in t_out]

    buf = snap.buffer
    e0 = buf.total_kwh(pcfg.t_return)
    e_cap = _energy(buf.volume_l, pcfg.buffer_t_max, pcfg.t_return)
    # Niedertemperatur-Niveau: Puffer gleichmäßig auf Heizkurve + 5 K. Darüber wird mit
    # dem schlechteren COP bei hoher Ladetemperatur gerechnet.
    e_low = _energy(buf.volume_l, max(flow[0] + 5, pcfg.t_required_flow), pcfg.t_return)
    cop_hi = [cop_estimate(to, pcfg.buffer_t_max) for to in t_out]

    has_dhw = pcfg.dhw_mode in ("speicher", "brauchwasser") and snap.dhw is not None
    if not has_dhw:
        # Frischwasserstation: Warmwasser kommt direkt aus dem Puffer
        heat = [h + d for h, d in zip(heat, dhw_kw)]
        dhw_kw = [0.0] * N

    inp = OptimizerInput(
        start_hour=start.hour + start.minute / 60,
        price_ct=prices,
        heat_demand_kw=heat,
        dhw_demand_kw=dhw_kw,
        cop_buffer=cop_b,
        cop_dhw=cop_d,
        e0=e0,
        e_min=pcfg.buffer_reserve_min_kwh,
        e_cap=e_cap,
        wp_on_now=snap.wp_on,
        dhw_mode_now=(snap.wp_mode == "warmwasser"),
        wp_run_steps_now=snap.wp_run_steps,
        wp_off_steps_now=snap.wp_off_steps,
        wp_locked_steps=_steps_until(start, snap.wp_locked_until, dt, N),
        wood_burning=snap.wood_burning or snap.wood_lock,
        wood_allowed=wood_allowed,
        e_low=min(e_low, e_cap),
        cop_buffer_high=cop_hi,
        t_out=t_out,
        e_min_at=[_energy(pcfg.buffer_hot_volume_l, flow[min(t, N - 1)], pcfg.t_return) for t in range(N + 1)],
    )
    if snap.pv_forecast:
        inp.pv_kw = pv_series(snap.pv_forecast, start, N, dt)
        inp.base_load_kw = _fit_len(base_load_kw, N, pcfg.base_load_kw) if base_load_kw else [pcfg.base_load_kw] * N
        inp.battery_soc_kwh = (snap.battery_soc_pct or 0.0) / 100 * ocfg.battery_kwh

    legionella_steps: list[int] = []
    if has_dhw and snap.dhw is not None:
        v = snap.dhw.volume_l
        inp.w0 = snap.dhw.total_kwh(pcfg.dhw_t_cold)
        inp.w_min = _energy(v, pcfg.dhw_t_min, pcfg.dhw_t_cold)
        inp.w_cap = _energy(v, pcfg.dhw_t_wp_max, pcfg.dhw_t_cold)
        due = snap.last_legionella is None or (
            snap.now.timestamp() - snap.last_legionella.timestamp()
            >= pcfg.legionella_interval_days * 86400
        )
        lift_kwh = _energy(v, pcfg.legionella_temp, pcfg.dhw_t_wp_max)
        w60 = _energy(v, pcfg.legionella_temp, pcfg.dhw_t_cold)
        day = int(24 / ocfg.step_h)
        if pcfg.dhw_mode == "speicher" and due and pcfg.legionella_by == "wp":
            # Hub 52 -> 60 °C mit der WP zur Zeit mit den geringsten "Punkten" je kWh Wärme
            # (Effizienz und Preis gemeinsam), z. B. warmer Nachmittag im günstigen Fenster
            # So viele Schritte, wie die WW-Leistung (nur Master) für den ganzen Weg auf 60 °C
            # braucht: nach dem Duschen ist der Speicher unten kalt, dann reicht der Hub 52 -> 60 nicht.
            dhw_kw = ocfg.dhw_max_share * min(wp_capacity_kw(t_out, N, ocfg))
            need_kwh = max(lift_kwh, w60 * 0.98 - inp.w0)
            k = max(2, math.ceil(need_kwh / (0.8 * dhw_kw * ocfg.step_h)))
            cop60 = [cop_estimate(to, pcfg.legionella_temp + 3) for to in t_out]
            score = [(ocfg.energy_weight + ocfg.cost_weight * p) / c for p, c in zip(prices, cop60)]
            lock_steps = _steps_until(start, snap.wp_locked_until, dt, N)
            off_remaining = max(0, ocfg.wp_min_off_steps - snap.wp_off_steps)
            if snap.wp_mode == "warmwasser" and not snap.wp_on:
                first_charge = max(lock_steps, off_remaining)
            elif snap.wp_mode == "warmwasser":
                first_charge = lock_steps
            elif snap.wp_on and lock_steps == 0:
                run_remaining = max(0, ocfg.wp_min_run_steps - snap.wp_run_steps)
                first_charge = max(run_remaining + 2, run_remaining + ocfg.wp_min_off_steps)
            elif lock_steps > 0:
                first_charge = max(lock_steps + 1, off_remaining)
            else:
                switch_step = 0 if snap.wp_off_steps >= 1 else 1
                first_charge = max(switch_step + 1, off_remaining)
            window = min(day, N)
            if snap.last_legionella is not None:
                deadline = snap.last_legionella + timedelta(days=pcfg.legionella_interval_days,
                                                            hours=pcfg.legionella_grace_h)
                window = min(window, max(first_charge + k, _steps_until(start, deadline, dt, N)))
            available = score[first_charge:window]
            if len(available) >= k:
                legionella_steps = [
                    first_charge + i for i in _cheapest_block(available, k)
                ]
            if legionella_steps:
                end = legionella_steps[-1] + 1
                for t in legionella_steps:
                    inp.cop_dhw[t] = cop60[t]
                # Obergrenze: während des Hubs 60 °C, danach nur so hoch, wie der Speicher
                # durch Verluste von selbst abkühlt (kein erneutes Nachladen über 52 °C)
                keep = 1 - ocfg.dhw_loss_per_h * ocfg.step_h
                for t in range(legionella_steps[0] + 1, N + 1):
                    inp.w_cap_at[t] = max(inp.w_cap, w60 * keep ** max(0, t - end))
                inp.w_required_at = {end: w60 * 0.98}
        elif pcfg.dhw_mode == "speicher" and due and ocfg.rod_kw > 0 and ocfg.rod_target == "dhw":
            # Reserve: Hub mit dem Heizstab in der günstigsten Zeit
            k = max(1, math.ceil(lift_kwh / (ocfg.rod_kw * ocfg.step_h)))
            legionella_steps = _cheapest_block(prices[:day], k)
            inp.rod_forced_steps = legionella_steps
            inp.w_cap = w60
            # Der Heizstab läuft ganze Schritte und liefert oft mehr als den Hub. Der Start
            # muss so tief liegen, dass der volle Stab-Block unter die 60-°C-Grenze passt.
            rod_kwh = len(legionella_steps) * ocfg.rod_kw * ocfg.step_h
            need = inp.w_cap - max(lift_kwh * 1.05, rod_kwh + 0.1)
            inp.w_required_at = {legionella_steps[0]: max(0.0, need)}

    res = optimize(inp, ocfg)

    steps = []
    for t in range(N):
        to_dhw = has_dhw and bool(res.dhw_mode[t])
        steps.append(
            {
                "start": _plus_elapsed(start, t * dt).isoformat(),
                "wp_enable": bool(res.wp_on[t]),
                "wp_mode": "warmwasser" if to_dhw else "puffer",
                "wp_power_kw": round(float(res.q_buffer[t] + res.q_dhw[t]), 1),
                "wp_flow_setpoint": round(flow[t] + 5, 1),  # Heiz-Soll; WW lädt die WP über HR 6403
                "circuit_flow_setpoint": round(flow[t], 1),
                "buffer_target": round(
                    min(pcfg.buffer_t_max, pcfg.t_return + res.energy_buffer[t + 1] / (buf.volume_l * CP_KWH_PER_L_K)),
                    1,
                ),
                "dhw_target": pcfg.legionella_temp if t in legionella_steps else pcfg.dhw_t_wp_max,
                "dhw_wp_target": pcfg.legionella_temp + pcfg.legionella_wp_margin_k
                if (t in legionella_steps and pcfg.legionella_by == "wp")
                else pcfg.dhw_t_wp_max,  # WW-Soll der WP (HR 6403)
                "heater_rod": bool(res.rod_on[t]),
                "price_ct": prices[t],
                # Test-Zyklus fürs Lernen der Gebäudeträgheit (nur wenn in HA eingeschaltet)
                "lern_offset_k": excitation.offset_k(_plus_elapsed(start, t * dt)) if excitation else 0.0,
            }
        )

    notes = []
    reasons = [
        f"Horizont: {res.electricity_kwh:.1f} kWh Strom, {res.cost_ct / 100:.2f} EUR, {res.starts} WP-Starts",
        f"Puffer jetzt {e0:.0f} kWh von {e_cap:.0f} kWh, Reserve über {pcfg.t_required_flow:.0f} °C: "
        f"{buf.reserve_kwh(pcfg.t_required_flow, pcfg.t_return):.0f} kWh",
    ]
    if inp.pv_kw is not None:
        reasons.append(
            f"PV: {sum(inp.pv_kw) * ocfg.step_h:.0f} kWh erwartet, davon {res.pv_used_kwh:.1f} kWh für Wärme"
        )
        reasons.append("Hinweis: PV-/Netzstrom-Zuordnung ist eine Näherung, keine geeichte Messung.")
    if "vereinfacht" in res.status.lower():
        reasons.append("WARNUNG: Batterieregelung wurde im Optimierer vereinfacht nachgebildet.")
    if res.wood_start is not None:
        when = _plus_elapsed(start, res.wood_start * dt)
        reasons.append(f"Holz-Abbrand geplant ab {when:%H:%M}")
        if when.timestamp() - snap.now.timestamp() <= timedelta(hours=3).total_seconds():
            notes.append(
                {
                    "kind": "ofen_anheizen",
                    "message": f"Bitte den Holzofen bis ca. {when:%H:%M} anheizen. "
                    f"Danach im Dashboard 'Ich heize gleich an' drücken.",
                    "deadline": when.isoformat(),
                }
            )
    if legionella_steps:
        wer = "WP" if pcfg.legionella_by == "wp" else "Heizstab"
        reasons.append(f"Legionellen-Hub per {wer} ab {_plus_elapsed(start, legionella_steps[0] * dt):%a %H:%M}")

    full = {
        "version": PLAN_VERSION,
        "created": snap.now.isoformat(),
        "valid_until": _plus_elapsed(start, N * dt).isoformat(),
        "model_version": pcfg.model_version,
        "step_minutes": int(ocfg.step_h * 60),
        "steps": steps,
        "notifications": notes,
        "reasons": reasons,
    }
    return full, res


def pv_series(points: list[tuple[datetime, float]], start: datetime, n: int, dt: timedelta) -> list[float]:
    """PV-Prognose (Zeitpunkte mit kW) linear auf die Schrittmitten interpolieren; außerhalb 0."""
    pts = sorted(points)
    if any(t.tzinfo is None or t.utcoffset() is None for t, _ in pts):
        raise ValueError("PV-Zeitpunkte müssen zeitzonenbewusst sein")
    if any(not math.isfinite(float(v)) or float(v) < 0 for _, v in pts):
        raise ValueError("PV-Prognose enthält ungültige Leistungen")
    if not pts:
        return [0.0] * n
    xs = [p[0].timestamp() for p in pts]
    ys = [max(0.0, float(p[1])) for p in pts]
    out = []
    for i in range(n):
        x = _plus_elapsed(start, (i + 0.5) * dt).timestamp()
        out.append(float(np.interp(x, xs, ys, left=0.0, right=0.0)))
    return out


def current_step(full_plan: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """Der gerade gültige Schritt mit eigenem valid_until (Schrittende + 5 min)."""
    step_len = timedelta(minutes=full_plan["step_minutes"])
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("current_step benötigt einen zeitzonenbewussten Zeitpunkt")
    for s in full_plan["steps"]:
        st = datetime.fromisoformat(s["start"])
        if st.timestamp() <= now.timestamp() < _plus_elapsed(st, step_len).timestamp():
            out = dict(s)
            out["valid_until"] = _plus_elapsed(st, step_len + GRACE).isoformat()
            out["model_version"] = full_plan["model_version"]
            return out
    return None


# --------------------------------------------------------------------------- helpers
def _energy(volume_l: float, t_hi: float, t_lo: float) -> float:
    return volume_l * CP_KWH_PER_L_K * max(0.0, t_hi - t_lo)


def _heating_curve(t_out: float, pcfg: PlannerConfig) -> float:
    return min(55.0, max(pcfg.t_room_target + 5, 30.0 + 0.8 * max(0.0, 20.0 - t_out)))


def _floor(t: datetime, step: timedelta) -> datetime:
    secs = int(step.total_seconds())
    if secs <= 0 or t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("Floor benötigt eine positive Schrittweite und zeitzonenbewusste Zeit")
    utc = t.astimezone(timezone.utc)
    stamp = math.floor(utc.timestamp() / secs) * secs
    return datetime.fromtimestamp(stamp, timezone.utc).astimezone(t.tzinfo)


def _steps_until(start: datetime, until: datetime | None, dt: timedelta, n: int) -> int:
    if until is None:
        return 0
    if until.tzinfo is None or until.utcoffset() is None:
        raise ValueError("Sperrzeit muss zeitzonenbewusst sein")
    seconds = until.timestamp() - start.timestamp()
    if seconds <= 0:
        return 0
    return min(n, math.ceil(seconds / dt.total_seconds()))


def _plus_elapsed(start: datetime, delta: timedelta) -> datetime:
    """Add real elapsed time, not wall-clock time across DST transitions."""
    return (start.astimezone(timezone.utc) + delta).astimezone(start.tzinfo)


def pcfg_time_allowed(moment: datetime, wood_hours: tuple[int, int]) -> bool:
    hour = moment.hour + moment.minute / 60
    return wood_hours[0] <= hour < wood_hours[1]


def _fit_len(vals: list[float], n: int, default: float) -> list[float]:
    if not vals:
        return [default] * n
    return (list(vals) + [vals[-1]] * n)[:n]


def _cheapest_block(prices: list[float], k: int) -> list[int]:
    p = np.asarray(prices, float)
    if k >= len(p):
        return list(range(len(p)))
    sums = np.convolve(p, np.ones(k), mode="valid")
    i = int(np.argmin(sums))
    return list(range(i, i + k))
