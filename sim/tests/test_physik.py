from datetime import timedelta

import numpy as np

from ki_sim.config import load_scenario
from ki_sim.heatpump import HeatPumpCascade, HeatPumpCommand
from ki_sim.plant import Plant
from ki_sim.sim import Simulation
from ki_sim.storage import CP, StratifiedTank, Stream


def test_tank_conserves_energy_with_loop_streams():
    t = StratifiedTank(3000, np.linspace(60, 30, 18), loss_w_per_k=0.0, groups=[(0, 6), (6, 12), (12, 18)],
                       conduction_w_per_k=0.0)
    e0 = t.energy_kwh(0)
    q_in = 0.0
    for _ in range(120):
        t_bottom = t.temps[-1]
        t.step(60, [Stream(1.0, t_bottom + 5.0, 0, 17)])  # WP: +5 K auf das Wasser von unten
        q_in += 1.0 * CP * 5.0 * 60 / 3.6e6
    assert abs(t.energy_kwh(0) - e0 - q_in) < 0.02 * q_in


def test_tank_stays_stratified_and_mixes_inversions():
    t = StratifiedTank(1000, [40, 40, 40, 60, 60, 60], loss_w_per_k=0.0)
    t.step(60, [])
    assert np.all(np.diff(t.temps) <= 1e-9)  # oben nie kälter als unten
    assert abs(t.temps.mean() - 50) < 1e-6


def test_series_buffers_do_not_mix_across_tanks():
    t = StratifiedTank(2000, [50, 50, 50, 60, 60, 60], loss_w_per_k=0.0, groups=[(0, 3), (3, 6)],
                       conduction_w_per_k=0.0)
    t.step(60, [])
    assert t.temps[0] == 50 and t.temps[3] == 60


def _hp():
    return HeatPumpCascade(load_scenario("schnelltest").anlage["waermepumpe"])


def test_cop_is_plausible():
    hp = _hp()
    assert 3.5 < hp.cop(7, 35, 0.5) < 6.0
    assert 1.8 < hp.cop(-10, 55, 1.0) < 2.8
    assert hp.cop(-10, 55, 1.0) < hp.cop(7, 35, 1.0)


def test_dhw_has_priority_and_needs_hysteresis():
    hp = _hp()
    cmd = HeatPumpCommand(enable=True, dhw_enable=True, flow_setpoint=45, dhw_setpoint=52)
    out = hp.step(1, cmd, 2.0, 30.0, 48.0, 40.0, 1.8)  # WW 48 > 52-5: keine WW-Anforderung
    assert out.mode == "puffer"
    hp2 = _hp()
    out = hp2.step(1, cmd, 2.0, 30.0, 45.0, 40.0, 1.8)
    assert out.mode == "warmwasser" and out.units_on == 1


def test_unit_off_blocks_dhw_by_default():
    hp = _hp()
    out = hp.step(1, HeatPumpCommand(enable=False, dhw_enable=True, dhw_setpoint=52), 2.0, 30.0, 40.0, 40.0, 1.8)
    assert out.mode == "aus" and out.p_el_kw < 0.1


def test_slave_joins_when_master_saturated():
    hp = _hp()
    cmd = HeatPumpCommand(enable=True, flow_setpoint=55)
    for _ in range(15):
        out = hp.step(1, cmd, -10.0, 25.0, 50.0, 50.0, 1.8)
    assert out.units_on == 2


def test_buffer_energy_balance_over_a_day():
    sc = load_scenario("schnelltest")
    sim = Simulation(sc, "fallback")
    tank = sim.plant.buffer
    e0 = tank.energy_kwh(0)
    heat_in = heat_out = loss = 0.0
    while not sim.finished:
        sim.step()
        r = sim.plant.last
        if r.wp and r.wp.mode == "puffer":
            heat_in += r.wp.q_th_kw / 60
        heat_in += r.wood_kw / 60
        heat_out += r.heating_kw / 60
        loss += tank.loss_w_per_k * (tank.temps.mean() - tank.t_ambient) / 1000 / 60
    delta = tank.energy_kwh(0) - e0
    assert abs(delta - (heat_in - heat_out - loss)) < 0.03 * heat_in


def test_rooms_stay_comfortable_in_fallback():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    sim.run()
    k = sim.kpi()
    assert k["komfort_raum_kh"] < 1.0 and k["kalte_duschen"] == 0
    assert 2.0 < k["scop"] < 4.5
    assert 150 < k["heizkreise_kwh"] < 300  # ~8 kW Heizlast bei 0 °C


def test_weather_forecast_differs_but_tracks_truth():
    p = Plant(load_scenario("schnelltest").anlage, load_scenario("schnelltest").start, 2)
    fc = p.weather.forecast(p.now, 24)
    errs = [abs(temp - p.weather.at(t)[0]) for t, temp, _ in fc]
    assert 0 < max(errs) < 6
    assert p.weather.forecast(p.now, 24) == fc  # reproduzierbar
    noon = p.now.replace(hour=12)
    assert p.weather.at(noon)[1] > 50 and p.weather.at(noon - timedelta(hours=11))[1] == 0


def test_weather_falls_back_to_synthetic_without_internet(monkeypatch):
    import ki_sim.weather as w

    def boom(*a, **k):
        raise OSError("offline")

    monkeypatch.setattr(w, "_openmeteo_live", boom)
    sc = load_scenario("schnelltest")
    weather = w.Weather({**sc.anlage["wetter"], "typ": "openmeteo_live"}, 48.1, 11.6, sc.start, 2)
    assert -30 < weather.at(sc.start)[0] < 30
