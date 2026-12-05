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


def test_learning_forecasts_skip_nonexistent_dst_hour():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    start = datetime(2026, 3, 29, 1, 45, tzinfo=ZoneInfo("Europe/Berlin"))
    dhw = DhwProfile(kwh_per_hour=[0.0] * 168)
    dhw.kwh_per_hour[6 * 24 + 1] = 1.0
    dhw.kwh_per_hour[6 * 24 + 2] = 2.0
    dhw.kwh_per_hour[6 * 24 + 3] = 3.0
    assert dhw.forecast_kw(start, 2, timedelta(minutes=15)) == [1.0, 3.0]
