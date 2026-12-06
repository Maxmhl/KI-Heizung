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



def test_heat_pump_never_charges_buffer_and_dhw_simultaneously():
    inp = _inp(
        w0=0.0,
        w_min=8.0,
        w_cap=20.0,
        dhw_demand_kw=[0.0] * N,
        heat_demand_kw=[4.0] * N,
    )
    cfg = OptimizerConfig(wood_enabled=False)
    res = optimize(inp, cfg)
    k = int(cfg.exact_horizon_h / cfg.step_h)  # exakt im nahen Horizont, dahinter anteilig
    assert np.all((res.q_buffer[:k] < 1e-6) | (res.q_dhw[:k] < 1e-6))
    assert np.all(res.q_buffer + res.q_dhw <= 32.0 + 1e-6)


def test_dhw_mode_exclusivity_when_both_stores_need_heat():
    inp = _inp(
        w0=0.0,
        w_min=12.0,
        w_cap=30.0,
        dhw_demand_kw=[0.5] * N,
        heat_demand_kw=[4.0] * N,
    )
    cfg = OptimizerConfig(wood_enabled=False)
    res = optimize(inp, cfg)
    # A single compressor/hydraulic path cannot serve both loads in one 15-min step.
    k = int(cfg.exact_horizon_h / cfg.step_h)
    assert np.all((res.q_buffer[:k] < 1e-6) | (res.q_dhw[:k] < 1e-6))


def test_optimizer_rejects_mismatched_time_series():
    import pytest
    with pytest.raises(ValueError, match="exakt"):
        optimize(_inp(cop_buffer=[3.5] * (N - 1)), OptimizerConfig(wood_enabled=False))


def test_optimizer_rejects_non_finite_measurements():
    import pytest
    prices = _prices()
    prices[3] = float("nan")
    with pytest.raises(ValueError, match="NaN/Inf"):
        optimize(_inp(price_ct=prices), OptimizerConfig(wood_enabled=False))


def test_optimizer_rejects_invalid_energy_bounds():
    import pytest
    with pytest.raises(ValueError, match="Pufferenergie"):
        optimize(_inp(e_min=160), OptimizerConfig(wood_enabled=False))


def test_valve_change_requires_compressor_off_step():
    inp = _inp(
        heat_demand_kw=[0.0] * N,
        w0=0.0,
        w_min=8.0,
        w_cap=20.0,
        dhw_demand_kw=[0.0] * N,
        dhw_mode_now=False,
    )
    res = optimize(inp, OptimizerConfig(wood_enabled=False, valve_switch_needs_stop=True))
    switches = [t for t in range(N) if res.dhw_mode[t] != (False if t == 0 else res.dhw_mode[t - 1])]
    assert switches
    assert switches[0] >= 1  # noch kein voller Stillstandsschritt gemeldet
    assert not res.wp_on[switches[0]]


def test_already_stopped_compressor_can_switch_valve_immediately():
    inp = _inp(
        heat_demand_kw=[0.0] * N,
        w0=0.0,
        w_min=8.0,
        w_cap=20.0,
        dhw_demand_kw=[0.0] * N,
        wp_off_steps_now=1,
        dhw_mode_now=False,
    )
    res = optimize(inp, OptimizerConfig(wood_enabled=False, valve_switch_needs_stop=True))
    switches = [t for t in range(N) if res.dhw_mode[t] != (False if t == 0 else res.dhw_mode[t - 1])]
    assert switches and switches[0] == 0
    assert not res.wp_on[0]


def test_valve_does_not_change_during_minimum_compressor_run():
    inp = _inp(
        heat_demand_kw=[0.0] * N,
        w0=0.0,
        w_min=8.0,
        w_cap=20.0,
        dhw_demand_kw=[0.0] * N,
        wp_on_now=True,
        wp_run_steps_now=0,
        dhw_mode_now=False,
    )
    res = optimize(inp, OptimizerConfig(wood_enabled=False, valve_switch_needs_stop=True, wp_min_run_steps=2))
    assert not res.dhw_mode[:2].any()
    switches = [t for t in range(N) if res.dhw_mode[t] != (False if t == 0 else res.dhw_mode[t - 1])]
    assert switches
    assert switches[0] >= 2
    assert not res.wp_on[switches[0]]
    assert not res.wp_on[switches[0] - 1]


def test_wood_burn_must_fit_inside_planning_horizon():
    short = _inp(
        price_ct=[1.0] * 4,
        heat_demand_kw=[0.0] * 4,
        dhw_demand_kw=[0.0] * 4,
        cop_buffer=[3.5] * 4,
        cop_dhw=[2.8] * 4,
        e0=20.0,
        e_min=0.0,
        e_cap=150.0,
    )
    res = optimize(short, OptimizerConfig(
        wood_enabled=True, wood_hours=(0, 24), wood_lead_h=0,
        wood_burn_h=4.0, wood_burn_kwh=50.0,
        wood_price_ct_per_kwh=0.0, wood_energy_factor=0.0,
        wood_comfort_malus=0.0,
    ))
    assert res.wood_start is None


def test_compressor_respects_minimum_off_time():
    res = optimize(
        _inp(wp_off_steps_now=0),
        OptimizerConfig(wood_enabled=False, wp_min_off_steps=2),
    )
    assert not res.wp_on[:2].any()


def test_heat_pump_capacity_drops_in_frost():
    from ki_heizung.optimizer import wp_capacity_kw
    cap = wp_capacity_kw([7.0, -15.0], 2, OptimizerConfig())
    assert cap[0] == 32.0 and 17 < cap[1] < 21


def test_frost_capacity_limits_heat_pump_output():
    res = optimize(_inp(t_out=[-15.0] * N, heat_demand_kw=[15.0] * N), OptimizerConfig(wood_enabled=False))
    assert (res.q_buffer + res.q_dhw).max() <= 32 * (1 + 0.018 * (-22)) + 1e-6


def test_buffer_kept_hot_enough_for_radiators():
    e_hot = [40.0] * (N + 1)
    res = optimize(_inp(e0=60, e_min_at=e_hot), OptimizerConfig(wood_enabled=False))
    assert res.energy_buffer.min() >= 40 - 1e-6


def test_no_buffer_loading_without_future_heat_demand():
    # Sommer: kein Heizbedarf, viel PV. Gespeicherte Pufferwärme ist dann nichts wert.
    res = optimize(_inp(heat_demand_kw=[0.0] * N, e0=20, pv_kw=[15.0] * N, base_load_kw=[0.5] * N,
                        battery_soc_kwh=30.0), OptimizerConfig(wood_enabled=False, battery_kwh=30.0))
    assert res.energy_buffer[-1] <= 20 + 1e-6 and not res.wp_on.any()


def test_running_dhw_charge_with_cold_buffer_is_not_rejected():
    # WP lädt gerade WW (Mindestlaufzeit, danach Ventil-Stillstand), der Puffer liegt bei Frost schon
    # unter dem Heizkurven-Ziel: die Unterdeckung in den ersten Schritten ist unvermeidbar und darf
    # den Plan nicht verwerfen (vorher: „Vermeidbare Komfort-Unterdeckung“ alle 15 min).
    inp = _inp(
        price_ct=[24.0] * N, heat_demand_kw=[11.7] * N, e0=27.0, e_min_at=[29.0] * (N + 1),
        dhw_demand_kw=[0.5] * N, w0=34.0, w_min=30.0, w_cap=45.0, t_out=[-3.0] * N,
        wp_on_now=True, dhw_mode_now=True, wp_run_steps_now=0, cop_buffer=[3.0] * N, cop_dhw=[2.5] * N,
    )
    res = optimize(inp, OptimizerConfig(wood_enabled=False, valve_switch_needs_stop=True, wp_min_run_steps=2))
    assert res.comfort_shortfall_kwh > 0
    assert res.energy_buffer[12:].min() >= 29.0 - 1e-6
