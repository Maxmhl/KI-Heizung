from datetime import timedelta
import yaml
from pathlib import Path

from ki_heizung.service import snapshot_from_state

CFG = yaml.safe_load((Path(__file__).parents[1] / "config.example.yaml").read_text())


def test_snapshot_from_home_assistant_state():
    msg = {
        "time": "2026-12-05T14:07:00+01:00",
        "outdoor": 1.5,
        "puffer": [[60, 50, 40], [45, None, 35], [35, 32, 30]],
        "ww": [50, 48, 40],
        "wp_laeuft": True,
        "wp_laufzeit_min": 20,
        "wp_gesperrt_bis": "unknown",
        "holz_sperre": False,
        "legionellen_letzte": "2026-12-01 10:00:00",
    }
    snap = snapshot_from_state(msg, CFG)
    assert snap.buffer.top == 60 and snap.wp_run_steps == 1
    assert snap.wp_locked_until is None and snap.last_legionella.day == 1
    assert snap.now - snap.last_legionella > timedelta(days=4)


def test_example_config_plans_with_dhw_tank_and_octopus_windows():
    from datetime import datetime, timedelta, timezone

    from ki_heizung.optimizer import OptimizerConfig
    from ki_heizung.planner import PlannerConfig, plan
    from ki_heizung.rc_model import HouseHeatModel
    from ki_heizung.tariff import TimeOfUseTariff

    msg = {
        "time": "2026-12-05T10:00:00+01:00",
        "outdoor": -2.0,
        "puffer": [[62, 58, 52], [50, 45, 40], [38, 34, 30]],
        "ww": [52.0, 40.0],
    }
    snap = snapshot_from_state(msg, CFG)
    assert snap.dhw is not None and snap.dhw.volume_l == 300  # Warmwasserspeicher
    ocfg = dict(CFG["optimizer"]); ocfg["wood_hours"] = tuple(ocfg["wood_hours"])
    full, res = plan(snap, TimeOfUseTariff.from_config(CFG["tariff"]), [-2.0] * 48, [0.0] * 48,
                     [0.8] * 192, HouseHeatModel(**CFG["house"]), PlannerConfig(**CFG["planner"]),
                     OptimizerConfig(**ocfg))
    on = [s for s in full["steps"] if s["wp_enable"]]
    assert on, "WP muss bei -2 °C laufen"
    cheap = [s for s in on if s["price_ct"] == 18.0]
    assert len(cheap) / len(on) > 0.6
