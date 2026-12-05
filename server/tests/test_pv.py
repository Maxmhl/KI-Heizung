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
