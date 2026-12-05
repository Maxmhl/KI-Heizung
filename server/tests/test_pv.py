from datetime import datetime, timedelta, timezone

import numpy as np

from ki_heizung.optimizer import OptimizerConfig, OptimizerInput, optimize
from ki_heizung.planner import pv_series


def _inp(n, pv=None, soc=0.0, price=24.0):
    return OptimizerInput(
        start_hour=0.0,
        price_ct=[price] * n,
        heat_demand_kw=[6.0] * n,
        dhw_demand_kw=[0.0] * n,
        cop_buffer=[3.5] * n,
        cop_dhw=[3.0] * n,
        e0=40.0,
        e_min=15.0,
        e_cap=150.0,
        pv_kw=pv,
        base_load_kw=[0.5] * n if pv is not None else None,
        battery_soc_kwh=soc,
    )


def _cfg(**kw):
    c = OptimizerConfig(wood_enabled=False, battery_kwh=30.0, battery_max_kw=10.0)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_wp_follows_pv_surplus():
    n = 48  # 12 h; PV-Spitze in den Schritten 16..31
    pv = [0.0] * 16 + [20.0] * 16 + [0.0] * 16
    res = optimize(_inp(n, pv), _cfg())
    heat_in_sun = res.q_buffer[16:32].sum()
    heat_outside = res.q_buffer[:16].sum() + res.q_buffer[32:].sum()
    assert heat_in_sun > heat_outside
    assert res.pv_used_kwh > 0
    assert res.electricity_kwh < 0.5 * (res.q_buffer.sum() * 0.25 / 3.5)


def test_no_grid_charging_of_battery():
    n = 32
    pv = [0.0] * n
    pv[10] = 3.0
    res = optimize(_inp(n, pv, soc=5.0, price=18.0), _cfg())
    soc = res.battery_soc
    # laden nur, wo PV da ist
    for t in range(n):
        if t != 10:
            assert soc[t + 1] <= soc[t] + 1e-6


def test_without_pv_unchanged():
    n = 32
    res = optimize(_inp(n), _cfg())
    assert res.grid_import is None
    assert res.pv_used_kwh == 0.0


def test_pv_series_interpolates():
    tz = timezone.utc
    t0 = datetime(2026, 6, 1, 10, tzinfo=tz)
    pts = [(t0, 0.0), (t0 + timedelta(hours=1), 10.0)]
    out = pv_series(pts, t0, 4, timedelta(minutes=15))
    assert np.allclose(out, [1.25, 3.75, 6.25, 8.75])
    assert pv_series(pts, t0 - timedelta(hours=2), 2, timedelta(minutes=15)) == [0.0, 0.0]


def test_self_regulating_battery_discharges_before_grid_import():
    n = 48
    pv = [0.0] * 24 + [15.0] * 24
    res = optimize(_inp(n, pv, soc=20.0, price=18.0), _cfg(battery_controllable=False))
    imp, soc = res.grid_import, res.battery_soc
    cap, smin = 30.0, 3.0
    for t in range(24):
        if imp[t] > 1e-3:
            # Netzbezug nur, wenn die Batterie leer ist oder schon mit voller Leistung entlädt
            dis = (soc[t] - soc[t + 1]) * 0.95 / 0.25
            assert soc[t + 1] <= smin + 0.06 or dis >= 10.0 - 1e-3


def test_controllable_battery_may_hold_charge():
    n = 48
    pv = [0.0] * 24 + [15.0] * 24
    res = optimize(_inp(n, pv, soc=20.0, price=18.0), _cfg(battery_controllable=True))
    assert res.grid_import is not None


def test_parse_solar_forecast_sums_entries_to_kw():
    from ki_heizung.ha_api import parse_solar_forecast

    res = {
        "vrm": {"wh_hours": {"2026-06-01T10:00:00+02:00": 8000, "2026-06-01T11:00:00+02:00": 12000}},
        "fs": {"wh_hours": {"2026-06-01T10:00:00+02:00": 1000}},
    }
    pts = parse_solar_forecast(res)
    assert [kw for _, kw in pts] == [9.0, 12.0]
    assert pts[0][0].minute == 30
    assert [kw for _, kw in parse_solar_forecast(res, ["vrm"])] == [8.0, 12.0]


def test_base_load_profile_learns_and_falls_back():
    from ki_heizung.learning import BaseLoadProfile, base_load_from_state

    p = BaseLoadProfile(default_kw=0.6, min_samples=3)
    t = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
    msg = {"hausverbrauch_w": 9500, "wp_leistung_kw": 7.0, "heizstab": False}
    for k in range(3):
        p.update(t + timedelta(minutes=k), base_load_from_state(msg))
    fc = p.forecast_kw(t, 2, timedelta(hours=1))
    assert abs(fc[0] - 2.5) < 1e-9 and fc[1] == 0.6
    assert base_load_from_state({"hausverbrauch_w": 2500, "heizstab": True, "wp_laeuft": False}) == 0.5
    assert base_load_from_state({}) is None


def test_base_load_not_learned_without_heat_pump_power():
    from ki_heizung.learning import base_load_from_state

    # WP läuft, ihr Leistungssensor fehlt: sonst würde ihre Leistung als Hausverbrauch gelernt
    assert base_load_from_state({"hausverbrauch_w": 7000, "wp_laeuft": True, "heizstab": False}) is None
    assert base_load_from_state({"hausverbrauch_w": 7000, "wp_leistung_kw": None, "heizstab": False}) is None
    assert base_load_from_state({"hausverbrauch_w": 7000, "wp_leistung_kw": float("nan"),
                                 "wp_laeuft": True, "heizstab": False}) is None
    # WP steht nachweislich: fehlender Sensor = 0 kW ist dann richtig
    assert base_load_from_state({"hausverbrauch_w": 700, "wp_laeuft": False, "heizstab": False}) == 0.7
    # Heizstab-Zustand unbekannt: nicht lernen
    assert base_load_from_state({"hausverbrauch_w": 700, "wp_leistung_kw": 0.0}) is None
