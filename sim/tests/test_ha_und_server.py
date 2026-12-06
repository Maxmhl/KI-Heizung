from datetime import timedelta

from ki_heizung.service import snapshot_from_state

from ki_sim.config import load_scenario
from ki_sim.controller import load_server_config
from ki_sim.live import discovery, entity_values
from ki_sim.sim import Simulation


def test_state_message_is_accepted_by_real_server():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    for _ in range(3):
        sim.step()
    snap = snapshot_from_state(sim._last_state, load_server_config("../server/config.example.yaml"))
    assert snap is not None
    assert snap.pv_forecast and snap.battery_soc_pct is not None


def test_fallback_hysteresis_and_dhw_enable():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    sim.step()
    assert sim.ha.modus == "fallback"
    assert sim.plant.act.wp_warmwasser is True
    assert sim.plant.act.heizstab is False


def test_wood_lock_blocks_heat_pump():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    sim.event({"type": "holz_anheizen"})
    for _ in range(5):
        sim.step()
    assert sim.plant.wood.status == "Vorbereitung"
    assert sim.plant.act.wp_freigabe is False
    assert sim._last_state["holz_sperre"] is True


def test_sensor_fault_blocks_generation():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    sim.event({"type": "sensorfehler", "sensor": "puffer1_oben", "dauer_min": 10})
    sim.step()
    assert sim._last_state["sensoren_ok"] is False and sim.plant.act.wp_freigabe is False
    for _ in range(12):
        sim.step()
    assert sim._last_state["sensoren_ok"] is True


def test_emergency_cooling_opens_circuits():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    sim.plant.buffer.temps[:6] = 90.0
    sim.step()
    assert sim.ha.notkuehlung_aktiv and all(sim.plant.act.pumpen)
    assert sim.plant.act.raum_soll == [26.0] * 3


def test_ki_plans_and_ha_executes_plan():
    sc = load_scenario("schnelltest", tage=0.1)
    sim = Simulation(sc, "ki")
    sim.anlage["server"]["horizont_h"] = 6
    sim.run(until=sim.start + timedelta(minutes=30))
    assert sim.server is not None and sim.server.last_plan is not None
    assert sim.ha.modus == "ki"
    assert sim.kpi()["planungen"] >= 1


def test_server_outage_falls_back_after_valid_until():
    sc = load_scenario("schnelltest", tage=0.2)
    sim = Simulation(sc, "ki")
    sim.run(until=sim.start + timedelta(minutes=5))
    assert sim.ha.modus == "ki"
    sim.event({"type": "server_aus", "dauer_min": 120})
    sim.run(until=sim.start + timedelta(minutes=40))
    assert sim.ha.modus == "fallback"  # retained Schritt ist abgelaufen


def test_discovery_covers_package_placeholders():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    ids = {cfg["default_entity_id"] for _, cfg in discovery(sim, "heizung")}
    needed = {f"sensor.puffer{i}_{p}" for i in (1, 2, 3) for p in ("oben", "mitte", "unten")} | {
        "sensor.warmwasser_oben", "sensor.warmwasser_unten", "sensor.aussentemperatur", "switch.wp_freigabe",
        "switch.wp_warmwasser", "number.wp_vorlauf_soll", "number.wp_ww_soll", "binary_sensor.wp_laeuft",
        "switch.heizstab", "switch.heizkreis1_pumpe", "switch.heizkreis2_pumpe", "switch.heizkreis3_pumpe",
        "sensor.froeling_s9_status", "sensor.wp_verdichterleistung_gesamt"}
    assert needed <= ids
    values = entity_values(sim)
    for _, cfg in discovery(sim, "heizung"):
        assert cfg["default_entity_id"].split(".", 1)[1] in values


def _step(**kw):
    s = {"valid_until": "2099-01-01T00:00:00+00:00", "version": 2, "wp_enable": True, "wp_mode": "warmwasser",
         "wp_flow_setpoint": 40.0, "dhw_wp_target": 52.0, "heater_rod": False, "wp_power_kw": 10.0}
    s.update(kw)
    return s


def test_dhw_kick_over_heat_pump_hysteresis_once_per_block():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    ha = sim.ha
    s = {"warmwasser_oben": 52.0, "warmwasser_unten": 40.0}
    # Plan will laden, Speicher hat Platz: Soll über oben + Hysterese, damit die WP anläuft
    assert ha.ww_soll(_step(), s, True, False) == 58.0
    # Sobald sie lädt, gilt der Plan-Soll; danach kein zweiter Anstoß im selben Block
    assert ha.ww_soll(_step(), s, True, True) == 52.0
    assert ha.ww_soll(_step(), s, True, False) == 52.0
    # Neuer Block: wieder anstoßen; Speicher praktisch voll: nicht anstoßen
    assert ha.ww_soll(_step(), s, False, False) == 52.0
    assert ha.ww_soll(_step(), s, True, False) == 58.0
    ha.ww_angestossen = False
    assert ha.ww_soll(_step(), {"warmwasser_oben": 52.0, "warmwasser_unten": 51.5}, True, False) == 52.0


def test_heating_setpoint_keeps_heat_pump_running_in_plan_block():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    d = {"unten": 38.0}
    step = _step(wp_mode="puffer")
    assert sim.ha.heiz_soll(step, d, True, False) == 44.0  # Anlauf: unten + Hysterese + 1
    assert sim.ha.heiz_soll(step, d, True, True) == 41.1  # Lauf: unten + 10 kW / 3,2 kW/K
    assert sim.ha.heiz_soll(step, d, False, False) == 40.0  # kein Heizblock: Plan-Soll


def test_observer_mode_learns_but_fallback_controls():
    sim = Simulation(load_scenario("schnelltest"), "ki")
    sim.set_observe(True)
    for _ in range(90):
        sim.step()
    assert sim.ha.modus == "beobachten"
    assert sim.server.last_plan is not None  # KI rechnet weiter Pläne
    assert sim.snapshot()["observe"] is True
    # Regel-Fallback steuert: WW-Freigabe an, Vorlaufsoll aus der Heizkurve, kein Heizstab
    assert sim.plant.act.wp_warmwasser is True and sim.plant.act.heizstab is False
    sim.set_observe(False)
    sim.step()
    assert sim.ha.modus in ("ki", "fallback")


def test_dhw_kick_gives_up_when_heat_pump_does_not_charge():
    from datetime import datetime, timezone
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    ha, t0 = sim.ha, datetime(2026, 1, 14, 6, 0, tzinfo=timezone.utc)
    s = {"warmwasser_oben": 52.0, "warmwasser_unten": 40.0}
    assert ha.ww_soll(_step(), s, True, False, t0) == 58.0
    assert ha.ww_soll(_step(), s, True, False, t0 + timedelta(minutes=5)) == 58.0
    # WP lädt nach 10 min immer noch nicht: Block gilt als erledigt, kein Dauer-Anstoß
    assert ha.ww_soll(_step(), s, True, False, t0 + timedelta(minutes=10)) == 52.0
    assert ha.ww_angestossen is True
