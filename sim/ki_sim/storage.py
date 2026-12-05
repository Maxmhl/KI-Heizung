"""Geschichteter Speicher (Mehrknotenmodell, 1-D) für Puffer und Warmwasserspeicher.

Knoten 0 ist oben. Ströme treten an einem Knoten ein und an einem anderen aus
(z. B. WP: ein oben, aus unten). Die Nettoströme zwischen benachbarten Knoten
werden im Aufwindverfahren transportiert. Danach werden Temperaturinversionen
innerhalb eines Behälters durch Mischen aufgelöst (Auftrieb). Mehrere Behälter in
Reihe sind ein einziger Knotenstrang mit getrennten Mischgruppen: Kälteres Wasser
oben in Puffer 2 mischt sich nicht mit Puffer 1.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

CP = 4186.0  # J/(kg K)


@dataclass
class Stream:
    m_kg_s: float
    t_in: float  # Eintrittstemperatur
    enter: int  # Knoten, an dem das Wasser eintritt
    leave: int  # Knoten, an dem es austritt


@dataclass
class StratifiedTank:
    volume_l: float
    temps: np.ndarray  # °C je Knoten, oben -> unten
    loss_w_per_k: float = 2.5
    t_ambient: float = 15.0
    groups: list[tuple[int, int]] = field(default_factory=list)  # Mischgruppen [von, bis)
    conduction_w_per_k: float = 1.5  # zwischen benachbarten Knoten (Wasser + Wand)

    def __post_init__(self) -> None:
        self.temps = np.asarray(self.temps, float).copy()
        if not self.groups:
            self.groups = [(0, len(self.temps))]

    @property
    def n(self) -> int:
        return len(self.temps)

    @property
    def node_mass(self) -> float:
        return self.volume_l / self.n

    def energy_kwh(self, t_ref: float) -> float:
        return float(np.sum(self.temps - t_ref) * self.node_mass * CP / 3.6e6)

    def step(self, dt_s: float, streams: list[Stream], heat_w: np.ndarray | None = None) -> None:
        """dt_s Sekunden weiterrechnen; Unterschritte, damit kein Knoten mehr als halb ausgetauscht wird."""
        n = self.n
        flows = np.zeros(n + 1)  # flows[i]: Nettostrom nach unten über die Grenze oberhalb Knoten i
        for s in streams:
            if s.m_kg_s <= 0:
                continue
            if s.enter < s.leave:
                flows[s.enter + 1:s.leave + 1] += s.m_kg_s
            elif s.enter > s.leave:
                flows[s.leave + 1:s.enter + 1] -= s.m_kg_s
        through = np.abs(flows).max() + sum(s.m_kg_s for s in streams)
        sub = max(1, int(np.ceil(through * dt_s / (0.4 * self.node_mass))))
        h = dt_s / sub
        mcp = self.node_mass * CP
        q_ext = np.zeros(n) if heat_w is None else np.asarray(heat_w, float)
        loss_node = self.loss_w_per_k / n
        for _ in range(sub):
            T = self.temps
            dq = q_ext.copy()
            dq -= loss_node * (T - self.t_ambient)
            for s in streams:
                if s.m_kg_s <= 0:
                    continue
                dq[s.enter] += s.m_kg_s * CP * s.t_in
                dq[s.leave] -= s.m_kg_s * CP * T[s.leave]
            for i in range(1, n):
                f = flows[i]  # über Grenze zwischen i-1 und i
                if f > 0:  # nach unten: Wasser von i-1 nach i
                    dq[i - 1] -= f * CP * T[i - 1]
                    dq[i] += f * CP * T[i - 1]
                elif f < 0:
                    dq[i] -= -f * CP * T[i]
                    dq[i - 1] += -f * CP * T[i]
                c = self.conduction_w_per_k * (T[i - 1] - T[i])
                dq[i - 1] -= c
                dq[i] += c
            self.temps = T + dq * h / mcp
            self._mix()

    def _mix(self) -> None:
        """Inversionen (unten wärmer als oben) innerhalb jeder Gruppe ausmischen."""
        T = self.temps
        for a, b in self.groups:
            changed = True
            while changed:
                changed = False
                for i in range(a, b - 1):
                    if T[i + 1] > T[i] + 1e-9:
                        # Block von i abwärts so weit ausdehnen, wie er wärmer ist
                        j = i + 1
                        while j + 1 < b and T[j + 1] > T[i]:
                            j += 1
                        k = i
                        mean = T[k:j + 1].mean()
                        while k > a and T[k - 1] < mean:
                            k -= 1
                            mean = T[k:j + 1].mean()
                        T[k:j + 1] = mean
                        changed = True
