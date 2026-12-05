from datetime import datetime, timedelta, timezone

from ki_heizung.tariff import TimeOfUseTariff


def test_windows_and_midnight_wrap():
    t = TimeOfUseTariff.from_config(
        {"base_price_ct": 30, "windows": [{"start": "22:00", "end": "02:00", "price_ct": 20}]}
    )
    assert t.price_at(datetime(2026, 12, 5, 23, 0, tzinfo=timezone.utc)) == 20
    assert t.price_at(datetime(2026, 12, 6, 1, 59, tzinfo=timezone.utc)) == 20
    assert t.price_at(datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)) == 30
    s = t.series(datetime(2026, 12, 5, 21, 30, tzinfo=timezone.utc), 4, timedelta(minutes=15))
    assert s == [30, 30, 20, 20]


def test_tariff_series_uses_elapsed_time_across_dst():
    from zoneinfo import ZoneInfo
    berlin = ZoneInfo("Europe/Berlin")
    tariff = TimeOfUseTariff.from_config({
        "base_price_ct": 30,
        "windows": [{"start": "03:00", "end": "04:00", "price_ct": 10}],
    })
    start = datetime(2026, 3, 29, 1, 45, tzinfo=berlin)
    prices = tariff.series(start, 3, timedelta(minutes=15))
    assert prices == [30, 10, 10]
