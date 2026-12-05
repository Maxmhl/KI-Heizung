"""MPC-Optimierer als gemischt-ganzzahliges lineares Programm (MILP, Solver HiGHS
über ``scipy.optimize.milp``).

Entscheidungen je 15-min-Schritt über 24 bis 48 h:

* Wärmepumpen-Kaskade an/aus (binär) und thermische Leistung (kontinuierlich),
  aufgeteilt auf Puffer und Warmwasserspeicher
* Heizstab an/aus (binär, feste Leistung)
* Start eines Holz-Abbrands im Fröling S9 (binär, höchstens einer je Horizont);
  daraus wird die Benachrichtigung "Ofen anheizen"

Zustände: Energie im Puffer E und im Warmwasserspeicher W (kWh). Die Obergrenze
von E sorgt automatisch dafür, dass vor einem geplanten Abbrand genug Platz im
Puffer bleibt (Kollisionsschutz WP gegen Holz).

Kosten: Strom (Preis / COP), Holz (ct/kWh plus Komfort-Malus je Anheizen),
Strafkosten je Kompressorstart (gegen Jo-Jo-Pläne), hohe Strafkosten für
Komfortverletzungen, abzüglich eines Restwerts der Energie am Horizontende.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp


@dataclass
class OptimizerConfig:
    step_h: float = 0.25
    wp_max_kw: float = 32.0  # 2 x 16 kW Kaskade (thermisch)
    wp_min_kw: float = 5.0  # kleinste stabile Leistung der Kaskade
    wp_min_run_steps: int = 2
    start_penalty_ct: float = 5.0
    rod_kw: float = 0.0  # 0 = kein Heizstab im Optimierer
    rod_target: str = "buffer"  # "buffer" oder "dhw"
    buffer_loss_per_h: float = 0.003  # Anteil je Stunde
    dhw_loss_per_h: float = 0.01
    wood_enabled: bool = True
    wood_burn_kwh: float = 50.0  # Wärme je Abbrand in den Puffer
    wood_burn_h: float = 4.0
    wood_price_ct_per_kwh: float = 7.0
    wood_comfort_malus_ct: float = 150.0  # "lohnt sich der Gang in den Keller?"
    wood_lead_h: float = 1.0  # frühester Start ab jetzt
    wood_hours: tuple[int, int] = (7, 21)  # erlaubte Anheiz-Stunden (lokal)
    comfort_penalty_ct_per_kwh: float = 500.0
    terminal_value_factor: float = 0.9


@dataclass
class OptimizerInput:
    start_hour: float  # lokale Uhrzeit des ersten Schritts (für Holz-Fenster)
    price_ct: list[float]  # je Schritt, ct/kWh Strom
    heat_demand_kw: list[float]  # Raumheizung aus dem Puffer
    dhw_demand_kw: list[float]  # Warmwasser-Zapfung (0, wenn FriWa: dann in heat_demand)
    cop_buffer: list[float]
    cop_dhw: list[float]
    e0: float  # kWh Puffer jetzt
    e_min: float
    e_cap: float
    w0: float = 0.0
    w_min: float = 0.0
    w_cap: float = 0.0  # 0 = kein separater WW-Speicher (FriWa)
    wp_on_now: bool = False
    wp_run_steps_now: int = 0  # wie lange die WP schon läuft (Schritte)
    wp_locked_steps: int = 0  # HA-Sperre (Holz, Takt, Störung) für die ersten n Schritte
    wood_burning: bool = False  # S9 brennt gerade: kein weiterer Abbrand
    rod_forced_steps: list[int] = field(default_factory=list)  # z. B. Legionellen-Hub
    w_required_at: dict[int, float] = field(default_factory=dict)  # Schritt -> W mindestens


@dataclass
class OptimizerResult:
    status: str
    cost_ct: float
    wp_on: np.ndarray
    q_buffer: np.ndarray
    q_dhw: np.ndarray
    rod_on: np.ndarray
    wood_start: int | None
    energy_buffer: np.ndarray  # N+1
    energy_dhw: np.ndarray  # N+1
    starts: int


class _Idx:
    def __init__(self) -> None:
        self.n = 0
        self.blocks: dict[str, tuple[int, int]] = {}

    def add(self, name: str, size: int) -> slice:
        self.blocks[name] = (self.n, size)
        self.n += size
        return slice(self.n - size, self.n)

    def __getitem__(self, name: str) -> slice:
        s, k = self.blocks[name]
        return slice(s, s + k)


def optimize(inp: OptimizerInput, cfg: OptimizerConfig, time_limit_s: float = 10.0) -> OptimizerResult:
    N = len(inp.price_ct)
    dt = cfg.step_h
    has_dhw = inp.w_cap > 0
    burn_steps = max(1, int(round(cfg.wood_burn_h / dt)))
    wood_per_step = cfg.wood_burn_kwh / burn_steps

    ix = _Idx()
    qb, qd, u, s, r, wb = (ix.add(n, N) for n in ("qb", "qd", "u", "s", "r", "wb"))
    E, W = ix.add("E", N + 1), ix.add("W", N + 1)
    slE, slW = ix.add("slE", N + 1), ix.add("slW", N + 1)
    nv = ix.n

    lo = np.zeros(nv)
    hi = np.full(nv, np.inf)
    integ = np.zeros(nv)
    for blk in (u, s, r, wb):
        hi[blk] = 1
        integ[blk] = 1
    hi[qb] = cfg.wp_max_kw
    hi[qd] = cfg.wp_max_kw if has_dhw else 0.0

    # Zustandsgrenzen (Untergrenzen weich über Schlupf, Obergrenzen hart)
    lo[E], hi[E] = 0.0, inp.e_cap
    lo[W], hi[W] = 0.0, (inp.w_cap if has_dhw else 0.0)
    e_start = min(max(inp.e0, 0.0), inp.e_cap)
    w_start = min(max(inp.w0, 0.0), inp.w_cap) if has_dhw else 0.0
    lo[E.start] = hi[E.start] = e_start
    lo[W.start] = hi[W.start] = w_start
    hi[slW] = hi[slW] if has_dhw else 0.0

    # Sperren aus HA
    for t in range(min(inp.wp_locked_steps, N)):
        hi[u.start + t] = 0
    # Mindestlaufzeit, wenn die WP gerade läuft
    if inp.wp_on_now and inp.wp_locked_steps == 0:
        for t in range(max(0, cfg.wp_min_run_steps - inp.wp_run_steps_now)):
            if t < N:
                lo[u.start + t] = 1
    # Heizstab
    if cfg.rod_kw <= 0:
        hi[r] = 0
    for t in inp.rod_forced_steps:
        if 0 <= t < N and cfg.rod_kw > 0:
            lo[r.start + t] = 1
    # Holz: nur im erlaubten Fenster, mit Vorlauf, nicht wenn er schon brennt
    lead = int(math.ceil(cfg.wood_lead_h / dt))
    for t in range(N):
        hour = (inp.start_hour + t * dt) % 24
        allowed = (
            cfg.wood_enabled
            and not inp.wood_burning
            and t >= lead
            and cfg.wood_hours[0] <= hour < cfg.wood_hours[1]
        )
        if not allowed:
            hi[wb.start + t] = 0

    rows: list[np.ndarray] = []
    lbs: list[float] = []
    ubs: list[float] = []

    def row() -> np.ndarray:
        return np.zeros(nv)

    def add(a: np.ndarray, lb: float, ub: float) -> None:
        rows.append(a)
        lbs.append(lb)
        ubs.append(ub)

    for t in range(N):
        # Leistung nur, wenn WP an; Mindestleistung, wenn an
        a = row(); a[qb.start + t] = 1; a[qd.start + t] = 1; a[u.start + t] = -cfg.wp_max_kw
        add(a, -np.inf, 0)
        a = row(); a[qb.start + t] = 1; a[qd.start + t] = 1; a[u.start + t] = -cfg.wp_min_kw
        add(a, 0, np.inf)
        # Starts: s_t >= u_t - u_{t-1}
        a = row(); a[s.start + t] = 1; a[u.start + t] = -1
        if t > 0:
            a[u.start + t - 1] = 1
            add(a, 0, np.inf)
        else:
            add(a, -(1.0 if inp.wp_on_now else 0.0), np.inf)
        # Mindestlaufzeit: nach einem Start k Schritte an
        for k in range(1, cfg.wp_min_run_steps):
            if t + k < N:
                a = row(); a[u.start + t + k] = 1; a[s.start + t] = -1
                add(a, 0, np.inf)

        # Pufferbilanz
        a = row()
        a[E.start + t + 1] = 1
        a[E.start + t] = -(1 - cfg.buffer_loss_per_h * dt)
        a[qb.start + t] = -dt
        if cfg.rod_target == "buffer":
            a[r.start + t] = -cfg.rod_kw * dt
        for k in range(max(0, t - burn_steps + 1), t + 1):
            a[wb.start + k] -= wood_per_step
        d = -inp.heat_demand_kw[t] * dt
        add(a, d, d)

        # WW-Bilanz
        if has_dhw:
            a = row()
            a[W.start + t + 1] = 1
            a[W.start + t] = -(1 - cfg.dhw_loss_per_h * dt)
            a[qd.start + t] = -dt
            if cfg.rod_target == "dhw":
                a[r.start + t] = -cfg.rod_kw * dt
            d = -inp.dhw_demand_kw[t] * dt
            add(a, d, d)

    for t in range(N + 1):
        a = row(); a[E.start + t] = 1; a[slE.start + t] = 1
        add(a, inp.e_min, np.inf)
        if has_dhw:
            w_need = max(inp.w_min, inp.w_required_at.get(t, 0.0))
            a = row(); a[W.start + t] = 1; a[slW.start + t] = 1
            add(a, w_need, np.inf)

    a = row(); a[wb] = 1
    add(a, 0, 1)

    # Zielfunktion
    c = np.zeros(nv)
    price = np.asarray(inp.price_ct, float)
    c[qb] = price * dt / np.maximum(1.0, np.asarray(inp.cop_buffer, float))
    if has_dhw:
        c[qd] = price * dt / np.maximum(1.0, np.asarray(inp.cop_dhw, float))
    c[r] = price * cfg.rod_kw * dt
    c[s] = cfg.start_penalty_ct
    c[wb] = cfg.wood_price_ct_per_kwh * cfg.wood_burn_kwh + cfg.wood_comfort_malus_ct
    c[slE] = cfg.comfort_penalty_ct_per_kwh
    c[slW] = cfg.comfort_penalty_ct_per_kwh
    # Restwert der gespeicherten Energie am Ende (sonst leert der Plan alles)
    unit_value = cfg.terminal_value_factor * float(np.median(price / np.maximum(1.0, inp.cop_buffer)))
    c[E.start + N] = -unit_value
    if has_dhw:
        c[W.start + N] = -unit_value

    res = milp(
        c,
        constraints=LinearConstraint(np.vstack(rows), np.asarray(lbs), np.asarray(ubs)),
        integrality=integ,
        bounds=Bounds(lo, hi),
        options={"time_limit": time_limit_s, "mip_rel_gap": 0.01},
    )
    if res.x is None:
        raise RuntimeError(f"Optimierer ohne Lösung: {res.message}")
    x = res.x
    wood = np.flatnonzero(x[wb] > 0.5)
    return OptimizerResult(
        status=str(res.message),
        cost_ct=float(res.fun),
        wp_on=x[u] > 0.5,
        q_buffer=x[qb],
        q_dhw=x[qd],
        rod_on=x[r] > 0.5,
        wood_start=int(wood[0]) if len(wood) else None,
        energy_buffer=x[E],
        energy_dhw=x[W],
        starts=int(round(x[s].sum())),
    )
