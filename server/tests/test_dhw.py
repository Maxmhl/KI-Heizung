from datetime import datetime, timedelta

from ki_heizung.dhw import BufferDrawDetector


def _feed(det, samples, charging=False):
    t0 = datetime(2026, 12, 5, 6, 30)
    out = []
    for i, (top, bottom) in enumerate(samples):
        ev = det.update(t0 + timedelta(minutes=i), top, bottom, charging)
        if ev:
            out.append(ev)
    return out


def test_shower_cools_bottom_sensor():
    idle = [(55.0, 50.0)] * 5
    # 8 min Dusche: unten fällt um ~1,5 K/min, oben kaum
    shower = [(55.0 - 0.1 * i, 50.0 - 1.5 * i) for i in range(1, 9)]
    after = [(54.2, 38.0)] * 6
    ev = _feed(BufferDrawDetector(volume_l=800, t_ref=20), idle + shower + after)
    assert len(ev) == 1
    assert ev[0].shower and 7 <= ev[0].minutes <= 9
    # Energieabnahme: (0,8 + 12) K x 400 l x 1,163 Wh/(l K) ~ 6 kWh
    assert 5.0 < ev[0].energy_kwh < 7.0


def test_short_draw_is_not_a_shower():
    samples = [(55.0, 50.0)] * 3 + [(55.0, 49.0), (55.0, 48.5)] + [(55.0, 48.5)] * 6
    ev = _feed(BufferDrawDetector(), samples)
    assert len(ev) == 1 and not ev[0].shower


def test_standby_loss_and_charging_are_ignored():
    slow = [(55 - i * 0.02, 50 - i * 0.05) for i in range(60)]
    assert _feed(BufferDrawDetector(), slow) == []
    # beim Laden kann unten kurz fallen (Umschichtung) – kein Ereignis
    mixing = [(50.0, 45.0), (52.0, 43.0), (54.0, 42.0), (55.0, 44.0)] + [(55.0, 46.0)] * 6
    assert _feed(BufferDrawDetector(), mixing, charging=True) == []


def test_missing_samples_reset_draw_detector():
    det = BufferDrawDetector()
    t = datetime(2026, 12, 5, 6, 30)
    det.update(t, 55.0, 50.0)
    det.update(t + timedelta(minutes=1), 55.0, 49.0)
    # A long telemetry outage must not be interpreted as a huge shower.
    assert det.update(t + timedelta(minutes=30), 54.0, 35.0) is None
