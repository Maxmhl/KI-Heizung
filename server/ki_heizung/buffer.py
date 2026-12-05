"""Schichtmodell der Pufferspeicher: Gesamtenergie, Hochtemperatur-Reserve, freie Kapazität.

Warum zwei Werte: 3000 l mit 38 °C enthalten rechnerisch viel Energie, sind für
einen Heizkreis mit 45 °C Vorlauf oder für Warmwasser aber wertlos. Deshalb:

* ``total_kwh``: Energie oberhalb der Rücklauftemperatur (was überhaupt drin ist)
* ``reserve_kwh``: nur Schichten, die mindestens die benötigte Temperatur haben
  (was gerade nutzbar ist)
* ``free_kwh``: wie viel noch hineinpasst bis zur Maximaltemperatur
  (wichtig, damit ein Holz-Abbrand von 30 bis 70 kWh Platz hat)

Verschaltung:

* ``series`` (Reihe): Wasser wandert von Puffer 1 nach Puffer 3. Die Schichten
  werden hintereinander gelegt: P1 oben, P1 mitte, P1 unten, P2 oben, ..., P3 unten.
  Heißester Punkt = P1 oben, kältester = P3 unten.
* ``parallel`` (Tichelmann): alle Puffer schichten gleich. Gleiche Höhen werden
  gemittelt, jede Höhe trägt das Volumen aller Puffer.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Literal, Sequence

CP_KWH_PER_L_K = 4.186 / 3600.0  # 1 l Wasser ~ 1 kg

Topology = Literal["series", "parallel"]


@dataclass(frozen=True)
class Layer:
    temp: float
    volume_l: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.temp) or not -20 <= self.temp <= 120:
            raise ValueError("Pufferschichttemperatur außerhalb des plausiblen Bereichs")
        if not math.isfinite(self.volume_l) or self.volume_l <= 0:
            raise ValueError("Pufferschichtvolumen muss positiv und endlich sein")


@dataclass(frozen=True)
class BufferStack:
    layers: list[Layer]  # vom heißesten Ende (oben) zum kältesten Ende (unten)

    def __post_init__(self) -> None:
        if not self.layers:
            raise ValueError("BufferStack benötigt mindestens eine Schicht")

    @property
    def volume_l(self) -> float:
        return sum(layer.volume_l for layer in self.layers)

    @property
    def top(self) -> float:
        return self.layers[0].temp

    @property
    def bottom(self) -> float:
        return self.layers[-1].temp

    def total_kwh(self, t_return: float) -> float:
        """Energie oberhalb der Rücklauftemperatur."""
        return sum(max(0.0, l.temp - t_return) * l.volume_l * CP_KWH_PER_L_K for l in self.layers)

    def reserve_kwh(self, t_required: float, t_return: float) -> float:
        """Hochtemperatur-Reserve: nur Schichten mit mindestens t_required zählen,
        jeweils bis hinunter zur Rücklauftemperatur."""
        return sum(
            (l.temp - t_return) * l.volume_l * CP_KWH_PER_L_K
            for l in self.layers
            if l.temp >= t_required and l.temp > t_return
        )

    def hot_volume_l(self, t_required: float) -> float:
        return sum(l.volume_l for l in self.layers if l.temp >= t_required)

    def free_kwh(self, t_max: float) -> float:
        """Wie viel Energie bis t_max noch hineinpasst."""
        return sum(max(0.0, t_max - l.temp) * l.volume_l * CP_KWH_PER_L_K for l in self.layers)


def build_stack(
    tanks: Sequence[Sequence[float | None]],
    volume_per_tank_l: float = 1000.0,
    topology: Topology = "series",
) -> BufferStack | None:
    """tanks: je Puffer die Fühler oben -> unten (fehlende Werte = None)."""
    if not math.isfinite(volume_per_tank_l) or volume_per_tank_l <= 0:
        raise ValueError("volume_per_tank_l muss positiv und endlich sein")
    if topology not in ("series", "parallel"):
        raise ValueError(f"Unbekannte Verschaltung: {topology}")
    if not tanks or any(not t for t in tanks):
        return None
    filled = [_fill_missing(list(t)) for t in tanks]
    if any(f is None for f in filled) or not filled:
        return None
    tanks_ok: list[list[float]] = [f for f in filled if f is not None]

    if topology == "series":
        layers = [
            Layer(temp, volume_per_tank_l / len(t)) for t in tanks_ok for temp in t
        ]
    elif topology == "parallel":
        n_levels = max(len(t) for t in tanks_ok)
        layers = []
        for level in range(n_levels):
            vals = [t[min(level, len(t) - 1)] for t in tanks_ok]
            layers.append(Layer(sum(vals) / len(vals), volume_per_tank_l * len(tanks_ok) / n_levels))
    else:
        raise ValueError(f"Unbekannte Verschaltung: {topology}")
    return BufferStack(layers)


def energy_to_top_temp(energy_kwh: float, volume_l: float, t_return: float) -> float:
    """Grobe Umrechnung einer Energiemenge in eine 'Mischtemperatur' (für Sollwerte)."""
    return t_return + energy_kwh / (volume_l * CP_KWH_PER_L_K)


def _fill_missing(vals: list[float | None]) -> list[float] | None:
    known = [(i, v) for i, v in enumerate(vals) if v is not None]
    if not known:
        return None
    out: list[float] = []
    for i, v in enumerate(vals):
        if v is not None:
            out.append(v)
            continue
        below = [(j, w) for j, w in known if j < i]
        above = [(j, w) for j, w in known if j > i]
        if below and above:
            (j0, w0), (j1, w1) = below[-1], above[0]
            out.append(w0 + (w1 - w0) * (i - j0) / (j1 - j0))
        elif below:
            out.append(below[-1][1])
        else:
            out.append(above[0][1])
    return out
