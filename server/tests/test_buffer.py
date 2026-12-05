import pytest

from ki_heizung.buffer import CP_KWH_PER_L_K, build_stack


def test_reserve_ignores_lukewarm_water():
    # 3000 l mit 38 °C: viel Energie über 30 °C, aber keine Reserve für 45 °C Vorlauf
    stack = build_stack([[38, 38, 38]] * 3, 1000, "series")
    assert stack.total_kwh(30) == pytest.approx(3000 * 8 * CP_KWH_PER_L_K)
    assert stack.reserve_kwh(45, 30) == 0


def test_series_keeps_order_of_tanks():
    stack = build_stack([[70, 65, 60], [55, 50, 45], [40, 35, 30]], 1000, "series")
    assert stack.top == 70 and stack.bottom == 30
    assert stack.hot_volume_l(50) == pytest.approx(5 * 1000 / 3)


def test_parallel_averages_levels():
    stack = build_stack([[70, 50, 30], [60, 40, 30], [65, 45, 30]], 1000, "parallel")
    assert [round(l.temp) for l in stack.layers] == [65, 45, 30]
    assert stack.volume_l == pytest.approx(3000)


def test_free_capacity_for_wood_burn():
    stack = build_stack([[80, 80, 80]] * 3, 1000, "series")
    assert stack.free_kwh(80) == pytest.approx(0)
    cold = build_stack([[40, 40, 40]] * 3, 1000, "series")
    assert cold.free_kwh(80) == pytest.approx(3000 * 40 * CP_KWH_PER_L_K)


def test_missing_sensor_is_interpolated():
    stack = build_stack([[60, None, 40]], 1000, "series")
    assert stack.layers[1].temp == pytest.approx(50)
    assert build_stack([[None, None, None]], 1000) is None


def test_build_stack_rejects_invalid_volume_and_temperature():
    with pytest.raises(ValueError):
        build_stack([[40, 35, 30]], volume_per_tank_l=0)
    with pytest.raises(ValueError):
        build_stack([[40, float("nan"), 30]])
