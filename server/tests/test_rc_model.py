import numpy as np
import pytest

from ki_heizung.rc_model import RCParams, cop_estimate, fit, required_flow, simulate


def test_fit_recovers_parameters_and_extrapolates():
    true = RCParams(a=0.02, b=0.05, c=0.001)
    rng = np.random.default_rng(1)
    n = 24 * 4 * 14
    t_out = 5 + 3 * np.sin(np.arange(n) / 40)  # nur +2 .. +8 °C im Training
    pump = (np.arange(n) // 8) % 2
    flow = np.full(n, 40.0)
    solar = np.clip(300 * np.sin(np.arange(n) / 96 * 2 * np.pi), 0, None)
    T = simulate(true, 20, t_out, flow, pump, solar, 0.25)[:-1] + rng.normal(0, 0.01, n)
    p = fit(T, t_out, flow, pump, solar, 0.25)
    assert p.a == pytest.approx(0.02, rel=0.15)
    assert p.b == pytest.approx(0.05, rel=0.15)
    # Physik bleibt bei -15 °C plausibel: höherer Vorlauf nötig als bei +5 °C
    assert required_flow(p, 21, -15) > required_flow(p, 21, 5) > 21


def test_cop_falls_with_lift():
    assert cop_estimate(10, 35) > cop_estimate(-10, 35) > cop_estimate(-10, 55)
    assert 1.5 <= cop_estimate(-20, 60) <= 6
