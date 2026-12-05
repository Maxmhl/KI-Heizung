import json

import pytest

from ki_heizung.learning import BaseLoadProfile, DhwProfile


def test_dhw_profile_load_rejects_wrong_length_and_nan(tmp_path):
    path = tmp_path / "dhw.json"
    path.write_text(json.dumps({"kwh_per_hour": [0.0] * 167 + [float("nan")], "weeks_seen": 2}))
    with pytest.raises(ValueError, match="Ungültiges Warmwasser-Lernprofil"):
        DhwProfile.load(path)


def test_base_load_update_rejects_implausible_values():
    profile = BaseLoadProfile()
    with pytest.raises(ValueError, match="plausiblen Bereich"):
        profile.update(__import__("datetime").datetime(2026, 12, 5), float("inf"))


def test_dhw_learning_ignores_implausible_draw_events():
    from datetime import datetime
    profile = DhwProfile()
    profile.learn_week([(datetime(2026, 12, 5, 6), 500.0)])
    assert sum(profile.kwh_per_hour) == 0.0
