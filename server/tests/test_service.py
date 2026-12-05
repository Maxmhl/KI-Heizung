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
