from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ki_heizung.weather import resample


def test_weather_resampling_uses_elapsed_time_across_dst():
    hourly = [
        (datetime(2026, 3, 29, 0, tzinfo=timezone.utc), 1.0, 100.0),
        (datetime(2026, 3, 29, 1, tzinfo=timezone.utc), 3.0, 300.0),
        (datetime(2026, 3, 29, 2, tzinfo=timezone.utc), 5.0, 500.0),
    ]
    start = datetime(2026, 3, 29, 1, 45, tzinfo=ZoneInfo("Europe/Berlin"))
    temps, solar = resample(hourly, start, 2, timedelta(minutes=15))
    assert temps == [1.0, 3.0]
    assert solar == [100.0, 300.0]
