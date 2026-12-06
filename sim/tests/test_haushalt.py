from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ki_sim.config import load_scenario
from ki_sim.household import HouseholdAgent
from ki_sim.sim import Simulation

TZ = ZoneInfo("Europe/Berlin")


def _agent(seed=1):
    return HouseholdAgent(load_scenario("schnelltest").anlage["bewohner"]["haushalt"], TZ, seed=seed)


def test_reproducible_per_seed_and_day():
    a, b = _agent(4), _agent(4)
    d = date(2026, 1, 16)
    assert [x.start for x in a.plan(d).draws] == [x.start for x in b.plan(d).draws]
    assert [x.start for x in _agent(5).plan(d).draws] != [x.start for x in a.plan(d).draws]


def test_weekend_evenings_have_more_showers_than_weekdays():
    ag = _agent(2)
    eve_we = eve_wd = 0
    days_we = days_wd = 0
    for k in range(70):
        d = date(2026, 1, 5) + timedelta(days=k)
        n = sum(1 for x in ag.plan(d).draws if x.kind == "dusche" and 18 <= x.start.astimezone(TZ).hour < 22)
        if d.weekday() in (4, 5):
            eve_we += n
            days_we += 1
        elif d.weekday() < 4:
            eve_wd += n
            days_wd += 1
    assert eve_we / days_we > 1.25 * eve_wd / days_wd


def test_party_teens_are_away_at_night_and_house_empty_on_school_morning():
    ag = _agent(3)
    parties = [d for d in (date(2026, 1, 2) + timedelta(days=7 * k) for k in range(10)) if ag._party_names(d)]
    assert parties
    d = parties[0]
    night = datetime.combine(d + timedelta(days=1), datetime.min.time(), TZ) + timedelta(minutes=30)
    away = [s["name"] for s in ag.status(night) if not s["home"]]
    assert set(ag._party_names(d)) <= set(away)
    monday = datetime(2026, 1, 12, 10, 0, tzinfo=TZ)
    teens = [s for s in ag.status(monday) if s["role"] == "teen"]
    assert sum(not s["home"] for s in teens) >= 2


def test_agent_actions_reach_the_plant_and_log():
    sim = Simulation(load_scenario("winterwoche"), "fallback")
    assert sim.household_enabled
    sim.run(until=sim.start + timedelta(days=3))
    texts = [e["text"] for e in sim.log]
    assert any("duscht" in t for t in texts)
    assert any("lüften" in t.lower() or "fenster" in t.lower() for t in texts)
    assert all(c.extra_ua >= 0 for c in sim.plant.house.circuits)


def test_switch_off_restores_fixed_schedule():
    sim = Simulation(load_scenario("schnelltest"), "fallback")
    sim.set_household(False)
    assert sim.plant.occupants is sim.static_occupants
    sim.run()
    assert not any(e["text"].startswith("Haushalt:") for e in sim.log)
