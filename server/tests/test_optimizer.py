import numpy as np

from ki_heizung.optimizer import OptimizerConfig, OptimizerInput, optimize

N = 96


def _prices():
    # günstig 02-06 und 12-16 Uhr
    return [20.0 if (2 <= (t / 4) % 24 < 6 or 12 <= (t / 4) % 24 < 16) else 35.0 for t in range(N)]


def _inp(**kw):
    base = dict(
        start_hour=0, price_ct=_prices(), heat_demand_kw=[6.0] * N, dhw_demand_kw=[0.0] * N,
        cop_buffer=[3.5] * N, cop_dhw=[2.8] * N, e0=60, e_min=15, e_cap=150,
    )
    base.update(kw)
    return OptimizerInput(**base)


def test_heat_pump_runs_mostly_in_cheap_windows():
    res = optimize(_inp(), OptimizerConfig(wood_enabled=False))
    cheap = np.array(_prices()) < 30
    on = res.wp_on
    assert on.sum() > 0
    assert (on & cheap).sum() / on.sum() > 0.8
    assert res.energy_buffer.min() >= 15 - 1e-6


def test_lock_from_home_assistant_is_respected():
    res = optimize(_inp(wp_locked_steps=8), OptimizerConfig(wood_enabled=False))
    assert not res.wp_on[:8].any()


def test_wood_burn_needs_free_space():
    # Puffer fast voll: ein 50-kWh-Abbrand passt erst später hinein
    cfg = OptimizerConfig(wood_price_ct_per_kwh=1.0, wood_energy_factor=0.0, wood_comfort_malus=0.0, wood_hours=(0, 24))
    res = optimize(_inp(e0=145, price_ct=[60.0] * N), cfg)
    assert res.wood_start is not None
    assert res.energy_buffer.max() <= 150 + 1e-6


def test_no_wood_while_burning():
    cfg = OptimizerConfig(wood_price_ct_per_kwh=1.0, wood_energy_factor=0.0, wood_comfort_malus=0.0, wood_hours=(0, 24))
    res = optimize(_inp(wood_burning=True), cfg)
    assert res.wood_start is None


def test_start_penalty_reduces_switching():
    cheap = optimize(_inp(), OptimizerConfig(wood_enabled=False, start_penalty=0.0))
    calm = optimize(_inp(), OptimizerConfig(wood_enabled=False, start_penalty=2000.0))
    assert calm.starts <= cheap.starts
