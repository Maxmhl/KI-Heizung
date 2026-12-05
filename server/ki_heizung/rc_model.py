"""Physikalisches 1R1C-Modell für Räume bzw. das ganze Haus.

    C * dT/dt = (T_out - T) / R  +  k_heat * (T_flow - T) * pumpe_an  +  g * Sonne

Diskretisiert und durch C geteilt ergibt das eine lineare Gleichung in den drei
Parametern a = 1/(R*C), b = k_heat/C, c = g/C:

    dT/dt = a * (T_out - T) + b * (T_flow - T) * pumpe_an + c * Sonne

Die Parameter werden per nicht-negativer kleinster Quadrate (SciPy NNLS) aus
den Messdaten geschätzt. Weil die Struktur physikalisch ist, extrapoliert das
Modell auch auf -15 °C, obwohl im Training vielleicht nur +5 °C vorkamen.
Zeitkonstante des Raums: tau = 1/a (Stunden).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np
from scipy.optimize import nnls


@dataclass
class RCParams:
    a: float  # 1/h, Auskühlrate
    b: float  # 1/h, Heizwirkung je K Übertemperatur Vorlauf
    c: float  # K/h je W/m² Globalstrahlung
    rmse: float = float("nan")  # K/h, Fehler der Ableitung

    @property
    def tau_h(self) -> float:
        return float("inf") if self.a <= 0 else 1.0 / self.a


def fit(
    t_room: Sequence[float],
    t_out: Sequence[float],
    t_flow: Sequence[float],
    pump_on: Sequence[float],
    solar: Sequence[float],
    dt_h: float,
) -> RCParams:
    """Schätzt a, b, c aus gleichmäßig abgetasteten Zeitreihen (Schrittweite dt_h)."""
    T = np.asarray(t_room, float)
    To = np.asarray(t_out, float)
    Tf = np.asarray(t_flow, float)
    P = np.asarray(pump_on, float)
    S = np.asarray(solar, float)
    if len(T) < 10:
        raise ValueError("Zu wenige Daten für das RC-Modell (mind. 10 Punkte)")

    dTdt = (T[1:] - T[:-1]) / dt_h
    X = np.column_stack(
        [To[:-1] - T[:-1], np.maximum(0.0, Tf[:-1] - T[:-1]) * P[:-1], S[:-1]]
    )
    ok = np.all(np.isfinite(X), axis=1) & np.isfinite(dTdt)
    X, y = X[ok], dTdt[ok]
    coef, _ = nnls(X, y)
    rmse = float(np.sqrt(np.mean((X @ coef - y) ** 2))) if len(y) else float("nan")
    return RCParams(a=float(coef[0]), b=float(coef[1]), c=float(coef[2]), rmse=rmse)


def simulate(
    p: RCParams,
    t0: float,
    t_out: Sequence[float],
    t_flow: Sequence[float],
    pump_on: Sequence[float],
    solar: Sequence[float],
    dt_h: float,
) -> np.ndarray:
    """Vorwärtssimulation. Liefert len(t_out)+1 Temperaturen (inkl. Start)."""
    T = [t0]
    for To, Tf, P, S in zip(t_out, t_flow, pump_on, solar):
        cur = T[-1]
        d = p.a * (To - cur) + p.b * max(0.0, Tf - cur) * P + p.c * S
        T.append(cur + d * dt_h)
    return np.asarray(T)


def required_flow(p: RCParams, t_target: float, t_out: float, solar: float = 0.0) -> float | None:
    """Vorlauf, der die Raumtemperatur im Gleichgewicht auf t_target hält (Heizkurve aus dem Modell)."""
    if p.b <= 0:
        return None
    loss = p.a * (t_target - t_out) - p.c * solar
    if loss <= 0:
        return t_target  # keine Heizung nötig
    return t_target + loss / p.b


@dataclass
class HouseHeatModel:
    """Wärmebedarf des ganzen Hauses in kW: UA * (T_innen - T_außen) - Solargewinn."""

    ua_kw_per_k: float = 0.35  # Startwert, wird aus Daten nachgeschätzt
    solar_gain_kw_per_wm2: float = 0.005
    heating_limit: float = 16.0  # °C außen, darüber kein Heizbedarf

    def demand_kw(self, t_in: float, t_out: float, solar_wm2: float = 0.0) -> float:
        if t_out >= self.heating_limit:
            return 0.0
        return max(0.0, self.ua_kw_per_k * (t_in - t_out) - self.solar_gain_kw_per_wm2 * solar_wm2)

    def fit(self, heat_kw: Sequence[float], t_in: Sequence[float], t_out: Sequence[float], solar: Sequence[float]) -> None:
        """Schätzt UA und Solargewinn aus gemessener Heizleistung (z. B. Tagesmittel)."""
        X = np.column_stack([np.asarray(t_in) - np.asarray(t_out), -np.asarray(solar, float)])
        coef, _ = nnls(X, np.asarray(heat_kw, float))
        if coef[0] > 0:
            self.ua_kw_per_k = float(coef[0])
            self.solar_gain_kw_per_wm2 = float(coef[1])


def cop_estimate(t_out: float, t_flow: float, eta: float = 0.45) -> float:
    """Startwert für den COP (Carnot mit Gütegrad), bis das gelernte Kennfeld genug Daten hat."""
    lift = max(5.0, t_flow + 5.0 - (t_out - 5.0))  # Kondensator ~5 K über Vorlauf, Verdampfer ~5 K unter Außen
    cop = eta * (t_flow + 5.0 + 273.15) / lift
    return float(min(6.0, max(1.5, cop)))
