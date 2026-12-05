from datetime import datetime, timedelta

from ki_heizung.tariff import TimeOfUseTariff


def test_windows_and_midnight_wrap():
    t = TimeOfUseTariff.from_config(
        {"base_price_ct": 30, "windows": [{"start": "22:00", "end": "02:00", "price_ct": 20}]}
    )
    assert t.price_at(datetime(2026, 12, 5, 23, 0)) == 20
    assert t.price_at(datetime(2026, 12, 6, 1, 59)) == 20
    assert t.price_at(datetime(2026, 12, 6, 2, 0)) == 30
    s = t.series(datetime(2026, 12, 5, 21, 30), 4, timedelta(minutes=15))
    assert s == [30, 30, 20, 20]
