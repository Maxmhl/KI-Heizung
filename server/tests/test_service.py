from datetime import timedelta
import yaml
from pathlib import Path

from ki_heizung.service import snapshot_from_state

CFG = yaml.safe_load((Path(__file__).parents[1] / "config.example.yaml").read_text())


def test_snapshot_from_home_assistant_state():
    msg = {
        "time": "2026-12-05T14:07:00+01:00",
        "outdoor": 1.5,
        "puffer": [[60, 50, 40], [45, 40, 35], [35, 32, 30]],
        "ww": [50, 48, 40],
        "wp_laeuft": True,
        "wp_modus": "puffer",
        "sensoren_ok": True,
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
        "wp_modus": "puffer",
        "sensoren_ok": True,
        "wp_laeuft": False,
    }
    snap = snapshot_from_state(msg, CFG)
    assert snap.dhw is not None and snap.dhw.volume_l == 800  # Warmwasserspeicher
    ocfg = dict(CFG["optimizer"]); ocfg["wood_hours"] = tuple(ocfg["wood_hours"])
    full, res = plan(snap, TimeOfUseTariff.from_config(CFG["tariff"]), [-2.0] * 48, [0.0] * 48,
                     [0.8] * 192, HouseHeatModel(**CFG["house"]), PlannerConfig(**CFG["planner"]),
                     OptimizerConfig(**ocfg))
    on = [s for s in full["steps"] if s["wp_enable"]]
    assert on, "WP muss bei -2 °C laufen"
    # Der Großteil der Wärme kommt im günstigen Fenster (die WP darf dazwischen mit kleiner
    # Leistung weiterlaufen, statt neu zu starten)
    heat = [s["wp_power_kw"] for s in full["steps"]]
    cheap = [s["wp_power_kw"] for s in full["steps"] if s["price_ct"] == 18.0]
    assert sum(cheap) / sum(heat) > 0.6


import pytest


@pytest.mark.parametrize("legionella_due", [False, True])
def test_example_config_plans_with_pv_forecast_and_battery(legionella_due):
    import time
    from datetime import datetime, timedelta

    from ki_heizung.optimizer import OptimizerConfig
    from ki_heizung.planner import PlannerConfig, plan
    from ki_heizung.rc_model import HouseHeatModel
    from ki_heizung.tariff import TimeOfUseTariff

    now = datetime.fromisoformat("2026-03-20T08:00:00+01:00")
    # Frühlingstag: PV-Glocke um 13 Uhr mit 15 kW, heute und morgen
    pv = []
    for d in range(3):
        for h in range(24):
            t = now.replace(hour=0) + timedelta(days=d, hours=h)
            pv.append({"t": t.isoformat(), "kw": max(0.0, 15.0 * (1 - abs(h - 13) / 6))})
    msg = {
        "time": now.isoformat(),
        "outdoor": 6.0,
        "puffer": [[45, 42, 38], [38, 35, 33], [33, 31, 30]],
        "ww": [50.0, 42.0],
        "wp_modus": "puffer",
        "sensoren_ok": True,
        "wp_laeuft": False,
        "pv_prognose": pv,
        "batterie_soc": 40,
        "legionellen_letzte": None if legionella_due else (now - timedelta(days=2)).isoformat(),
    }
    snap = snapshot_from_state(msg, CFG)
    assert len(snap.pv_forecast) == 72 and snap.battery_soc_pct == 40
    ocfg = dict(CFG["optimizer"]); ocfg["wood_hours"] = tuple(ocfg["wood_hours"])
    t0 = time.monotonic()
    full, res = plan(snap, TimeOfUseTariff.from_config(CFG["tariff"]), [6.0] * 48, [0.0] * 48,
                     [0.8] * 192, HouseHeatModel(**CFG["house"]), PlannerConfig(**CFG["planner"]),
                     OptimizerConfig(**ocfg))
    # Zeitlimit des Solvers 30 s; danach gilt eine Lösung mit <= 5 % Lücke. Plus Modellaufbau.
    assert time.monotonic() - t0 < 40
    assert res.comfort_shortfall_kwh < 1e-3
    assert res.pv_used_kwh > 0
    assert any(r.startswith("PV:") for r in full["reasons"])
    # Wärme soll überwiegend in den Sonnenstunden (10-16 Uhr) erzeugt werden
    sun = sum(s["wp_enable"] for s in full["steps"] if 10 <= datetime.fromisoformat(s["start"]).hour < 16)
    night = sum(s["wp_enable"] for s in full["steps"] if datetime.fromisoformat(s["start"]).hour < 6)
    assert sun > night



def test_snapshot_rejects_missing_buffer_sensor():
    msg = {
        "time": "2026-12-05T14:07:00+01:00",
        "outdoor": 1.5,
        "puffer": [[60, 50, 40], [45, None, 35], [35, 32, 30]],
        "ww": [50, 48, 40],
        "wp_modus": "puffer",
        "sensoren_ok": True,
    }
    assert snapshot_from_state(msg, CFG) is None


def test_snapshot_rejects_missing_dhw_sensor():
    msg = {
        "time": "2026-12-05T14:07:00+01:00",
        "outdoor": 1.5,
        "puffer": [[60, 50, 40], [45, 40, 35], [35, 32, 30]],
        "ww": [50, None],
        "wp_modus": "puffer",
        "sensoren_ok": True,
    }
    assert snapshot_from_state(msg, CFG) is None


def test_snapshot_requires_valid_diverter_position():
    msg = {
        "time": "2026-12-05T14:07:00+01:00",
        "outdoor": 1.5,
        "puffer": [[60, 50, 40], [45, 40, 35], [35, 32, 30]],
        "ww": [50, 48, 40],
        "wp_modus": "unknown",
        "sensoren_ok": True,
    }
    assert snapshot_from_state(msg, CFG) is None


def test_snapshot_uses_configured_iana_timezone_for_dst():
    msg = {
        "time": "2026-03-29T01:55:00+01:00",
        "outdoor": 1.5,
        "puffer": [[60, 50, 40], [45, 40, 35], [35, 32, 30]],
        "ww": [50, 48, 40],
        "wp_laeuft": False,
        "wp_modus": "puffer",
        "sensoren_ok": True,
    }
    snap = snapshot_from_state(msg, CFG)
    assert snap is not None
    assert getattr(snap.now.tzinfo, "key", None) == "Europe/Berlin"


def test_snapshot_rejects_naive_timestamp():
    msg = {
        "time": "2026-12-05T14:07:00",
        "outdoor": 1.5,
        "puffer": [[60, 50, 40], [45, 40, 35], [35, 32, 30]],
        "ww": [50, 48, 40],
        "wp_laeuft": False,
        "wp_modus": "puffer",
        "sensoren_ok": True,
    }
    assert snapshot_from_state(msg, CFG) is None
