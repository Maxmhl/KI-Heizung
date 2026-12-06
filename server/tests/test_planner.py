from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ki_heizung.buffer import build_stack
from ki_heizung.optimizer import OptimizerConfig
from ki_heizung.planner import PlannerConfig, PlantSnapshot, current_step, plan
from ki_heizung.rc_model import HouseHeatModel
from ki_heizung.tariff import TimeOfUseTariff

TZ = timezone(timedelta(hours=1))


def _snap(**kw):
    base = dict(
        now=datetime(2026, 12, 5, 14, 7, tzinfo=TZ),
        t_out=2.0,
        buffer=build_stack([[60, 50, 40], [45, 40, 35], [35, 32, 30]]),
        dhw=build_stack([[50, 48, 40]], 500),
        last_legionella=datetime(2026, 12, 3, tzinfo=TZ),
    )
    base.update(kw)
    return PlantSnapshot(**base)


def _run(snap, pcfg=None, **ocfg):
    tariff = TimeOfUseTariff.from_config(
        {"base_price_ct": 32, "windows": [{"start": "02:00", "end": "06:00", "price_ct": 22}]}
    )
    return plan(snap, tariff, [2.0] * 8, [0.0] * 8, [0.5] * 192, HouseHeatModel(),
                pcfg or PlannerConfig(horizon_h=24), OptimizerConfig(**ocfg))


def test_plan_has_valid_until_and_current_step():
    full, _ = _run(_snap())
    assert full["valid_until"] == "2026-12-06T14:00:00+01:00"
    step = current_step(full, datetime(2026, 12, 5, 14, 20, tzinfo=TZ))
    assert step["start"] == "2026-12-05T14:15:00+01:00"
    assert step["valid_until"] == "2026-12-05T14:35:00+01:00"
    assert current_step(full, datetime(2026, 12, 7, tzinfo=TZ)) is None


def test_legionella_lift_uses_heater_rod_in_cheap_hours():
    full, res = _run(_snap(last_legionella=None), PlannerConfig(horizon_h=24, dhw_mode="speicher", legionella_by="heizstab"),
                     rod_kw=6.0, rod_target="dhw")
    # Legionellen-Block mit dem Heizstab in der günstigen Zeit. Mit Verdichter-Stillstand vor
    # jeder Ventilumschaltung darf der Stab außerdem kurz das WW-Minimum halten.
    rod_steps = [s for s in full["steps"] if s["heater_rod"] and s["dhw_target"] == 60]
    assert rod_steps and all(s["price_ct"] == 22 for s in rod_steps)


def test_heating_water_buffer_has_no_legionella_lift():
    full, _ = _run(_snap(last_legionella=None), PlannerConfig(horizon_h=24, dhw_mode="brauchwasser"),
                   rod_kw=2.0, rod_target="dhw")
    assert all(s["dhw_target"] < 60 for s in full["steps"])


def test_legionella_by_heat_pump_800l():
    snap = _snap(last_legionella=None, dhw=build_stack([[52, 45]], 800))
    full, res = _run(snap, rod_kw=2.0, rod_target="dhw")
    assert not any(s["heater_rod"] for s in full["steps"])  # Heizstab nur Reserve
    lift = [s for s in full["steps"] if s["dhw_wp_target"] >= 60]
    assert lift and all(s["dhw_target"] == 60 for s in lift)
    # Das Umschaltventil stellt die Newntide selbst um: kein erzwungener Stillstand nötig.
    i = full["steps"].index(lift[-1]) + 1
    assert res.energy_dhw[i] >= 0.97 * 800 * (60 - 12) * 4.186 / 3600


def test_legionella_by_rod_800l_fits_one_cheap_window():
    snap = _snap(last_legionella=None, dhw=build_stack([[52, 45]], 800))
    full, _ = _run(snap, PlannerConfig(horizon_h=24, legionella_by="heizstab"), rod_kw=2.0, rod_target="dhw")
    rod = [s for s in full["steps"] if s["heater_rod"]]
    assert len(rod) >= 15 and all(s["price_ct"] == 22 for s in rod)


def test_plan_uses_elapsed_time_across_spring_dst_jump():
    berlin = ZoneInfo("Europe/Berlin")
    snap = _snap(now=datetime(2026, 3, 29, 1, 55, tzinfo=berlin))
    full, _ = _run(snap, PlannerConfig(horizon_h=2), wood_enabled=False)
    assert full["steps"][0]["start"] == "2026-03-29T01:45:00+01:00"
    assert full["steps"][1]["start"] == "2026-03-29T03:00:00+02:00"


def test_planner_rejects_missing_dhw_measurements():
    import pytest
    with pytest.raises(ValueError, match="keine gültigen WW-Fühlerdaten"):
        _run(_snap(dhw=None), PlannerConfig(horizon_h=2))


def test_planner_rejects_non_integral_horizon():
    import pytest
    with pytest.raises(ValueError, match="ganzzahliges Vielfaches"):
        _run(_snap(), PlannerConfig(horizon_h=2.1))


def test_plan_distinguishes_repeated_local_hour_at_dst_fall_back():
    berlin = ZoneInfo("Europe/Berlin")
    snap = _snap(now=datetime(2026, 10, 25, 2, 30, tzinfo=berlin, fold=1))
    full, _ = _run(snap, PlannerConfig(horizon_h=1), wood_enabled=False)
    assert full["steps"][0]["start"] == "2026-10-25T02:30:00+01:00"
    assert full["steps"][1]["start"] == "2026-10-25T02:45:00+01:00"


def test_legionella_deadline_is_not_postponed_every_replan():
    # Seit 7 Tagen und 22 h kein Hub: Frist (Fälligkeit + 24 h) läuft in 2 h ab. Der Hub muss
    # jetzt kommen, nicht morgen Nachmittag im günstigsten Fenster.
    now = datetime(2026, 12, 5, 14, 7, tzinfo=TZ)
    snap = _snap(last_legionella=now - timedelta(days=7, hours=22), dhw=build_stack([[52, 45]], 800))
    full, _ = _run(snap)
    lift = [i for i, s in enumerate(full["steps"]) if s["dhw_wp_target"] >= 60]
    assert lift and lift[-1] < 12
