from datetime import datetime, timedelta

from ki_heizung.dhw import FriwaDrawDetector


def _feed(det, samples):
    t0 = datetime(2026, 12, 5, 6, 30)
    events = []
    for i, (top, bottom) in enumerate(samples):
        ev = det.update(t0 + timedelta(minutes=i), top, bottom)
        if ev:
            events.append(ev)
    return events


def test_shower_detected_from_spread():
    idle = [(55, 50)] * 5
    shower = [(55, 30), (55, 22), (55, 20)] + [(55, 20)] * 6
    after = [(55, 45), (55, 50), (55, 51)]
    ev = _feed(FriwaDrawDetector(), idle + shower + after)
    assert len(ev) == 1
    assert ev[0].shower and 8 <= ev[0].minutes <= 11
    assert 2.0 < ev[0].energy_kwh < 3.5


def test_hand_wash_is_short_not_shower():
    ev = _feed(FriwaDrawDetector(), [(55, 50)] * 3 + [(55, 30)] + [(55, 50)] * 3)
    assert len(ev) == 1 and not ev[0].shower


def test_slow_cooling_is_no_draw():
    samples = [(55 - i * 0.1, 50 - i * 0.2) for i in range(30)]
    assert _feed(FriwaDrawDetector(), samples) == []
