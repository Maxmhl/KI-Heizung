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

Zielfunktion (Energieeffizienz und Kosten gleich wichtig). Alles wird in "Punkten" bewertet:

* Strom: ``energy_weight`` Punkte je kWh Strom plus ``cost_weight`` Punkte je ct.
  Standard 21 / 1: eine kWh Strom zählt so viel wie ihr mittlerer Preis, Effizienz
  und Kosten sind also gleich gewichtet.
* Effizienz der Speichertemperatur: Energie, die den Puffer über das
  Niedertemperatur-Niveau hebt, wird mit dem schlechteren COP bewertet.
  Niedrige Vorlauf- und Speichertemperaturen werden so bevorzugt.
* Holz: Brennstoff-Energie (``wood_energy_factor`` kWh je kWh Wärme) und Preis,
  plus ein fester Komfort-Malus je Anheizen.
* Strafen je Kompressorstart (gegen Jo-Jo-Pläne) und für Komfortverletzungen;
  abzüglich eines Restwerts der Energie am Horizontende.
"""
from __future__ import annotations

import logging
import math
from dataclasses import replace, dataclass, field

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp


_LOGGER = logging.getLogger(__name__)


@dataclass
class OptimizerConfig:
    step_h: float = 0.25
    wp_max_kw: float = 32.0  # 2 x 16 kW Kaskade (thermisch)
    wp_min_kw: float = 5.0  # kleinste stabile Leistung der Kaskade
    # Leistung sinkt mit der Außentemperatur (Datenblatt Newntide R290 prüfen!):
    # wp_max_kw gilt bei A7, je K darunter wp_capacity_slope weniger, höchstens bis wp_capacity_min.
    wp_capacity_slope: float = 0.018
    wp_capacity_min: float = 0.45
    dhw_max_share: float = 0.5  # Warmwasser lädt nur der Master
    wp_min_run_steps: int = 2
    wp_min_off_steps: int = 1  # Verdichter-Mindeststillstand nach Herstellerangabe
    # Effizienz und Kosten gleich wichtig: 1 kWh Strom zählt so viel wie sein mittlerer
    # Preis (~21 ct). Jede kWh kostet also (21 + Preis) Punkte.
    energy_weight: float = 21.0  # Punkte je kWh Strom
    cost_weight: float = 1.0  # Punkte je ct
    start_penalty: float = 100.0  # Punkte je Kompressorstart (Verschleiß, Anlaufverluste)
    rod_kw: float = 0.0  # 0 = kein Heizstab im Optimierer
    rod_penalty_per_kwh: float = 150.0  # Zusatzpunkte je kWh Heizstab: nur Reserve, wenn die WP nicht kann
    rod_target: str = "buffer"  # "buffer" oder "dhw"
    buffer_loss_per_h: float = 0.003  # Anteil je Stunde
    dhw_loss_per_h: float = 0.01
    wood_enabled: bool = True
    wood_burn_kwh: float = 50.0  # Wärme je Abbrand in den Puffer
    wood_burn_h: float = 4.0
    wood_price_ct_per_kwh: float = 7.0
    wood_energy_factor: float = 1.11  # kWh Holz je kWh Wärme (Kesselwirkungsgrad ~90 %)
    wood_comfort_malus: float = 150.0  # Punkte: "lohnt sich der Gang in den Keller?"
    wood_lead_h: float = 1.0  # frühester Start ab jetzt
    wood_hours: tuple[int, int] = (7, 21)  # erlaubte Anheiz-Stunden (lokal)
    comfort_penalty_per_kwh: float = 5000.0
    legionella_penalty_per_kwh: float = 100.0  # Punkte je kWh, die zum 60-°C-Ziel fehlen
    # PV und Hausbatterie (nur wenn eine PV-Prognose übergeben wird)
    feed_in_ct: float = 8.0  # Einspeisevergütung = Wert einer kWh PV-Überschuss
    battery_kwh: float = 0.0
    battery_min_soc: float = 0.1
    battery_max_kw: float = 10.0
    battery_eff: float = 0.95  # je Richtung
    # False: Batterie regelt sich selbst (Victron ESS, Eigenverbrauch). Der Optimierer bildet
    # das nach: sie entlädt, sobald Bedarf da ist, und lädt jeden PV-Überschuss.
    battery_controllable: bool = False
    battery_ems_h: float = 6.0  # so weit voraus wird die Eigenregelung exakt (binär) nachgebildet
    terminal_value_factor: float = 0.9
    max_comfort_shortfall_kwh: float = 0.25  # darüber keinen Stellplan veröffentlichen
    # True: Ventil nur bei stehendem Verdichter (externes Ventil, HA schaltet).
    # False: Die Newntide stellt das Ventil mit ihrer WW-Funktion selbst um (so bei Max).
    valve_switch_needs_stop: bool = True
    valve_switch_penalty: float = 2.0  # Punkte je WW/Puffer-Wechsel bei Stillstandsregel
    exact_horizon_h: float = 3.0  # so weit voraus Ventil und Hochtemperaturanteil ganzzahlig
    time_limit_s: float = 30.0  # Rechenzeit je Plan (neu geplant wird alle 15 min)
    max_mip_gap: float = 0.05  # bei Zeitlimit: Lösung annehmen, wenn höchstens 5 % vom Optimum entfernt


@dataclass
class OptimizerInput:
    start_hour: float  # lokale Uhrzeit des ersten Schritts (für Holz-Fenster)
    price_ct: list[float]  # je Schritt, ct/kWh Strom
    heat_demand_kw: list[float]  # Raumheizung aus dem Puffer
    dhw_demand_kw: list[float]  # Warmwasser-Zapfung (0, wenn FriWa: dann in heat_demand)
    cop_buffer: list[float]  # COP beim Laden auf Niedertemperatur-Niveau
    cop_dhw: list[float]
    e0: float  # kWh Puffer jetzt
    e_min: float
    e_cap: float
    w0: float = 0.0
    w_min: float = 0.0
    w_cap: float = 0.0  # 0 = kein separater WW-Speicher (FriWa)
    wp_on_now: bool = False
    dhw_mode_now: bool = False  # True=WW-Ventil, False=Puffer
    wp_run_steps_now: int = 0  # wie lange die WP schon läuft (Schritte)
    wp_off_steps_now: int = 0  # wie lange der Verdichter bereits aus ist (Schritte)
    wp_locked_steps: int = 0  # HA-Sperre (Holz, Takt, Störung) für die ersten n Schritte
    wood_burning: bool = False  # S9 brennt gerade: kein weiterer Abbrand
    wood_allowed: list[bool] | None = None  # lokale Zeitfenster je Schritt, DST-sicher aus Planner
    rod_forced_steps: list[int] = field(default_factory=list)  # z. B. Legionellen-Hub
    w_required_at: dict[int, float] = field(default_factory=dict)  # Schritt -> W mindestens
    w_cap_at: dict[int, float] = field(default_factory=dict)  # Schritt -> höhere WW-Obergrenze
    e_low: float | None = None  # Puffer-Energie bis Niedertemperatur-Niveau
    cop_buffer_high: list[float] | None = None  # COP oberhalb von e_low
    pv_kw: list[float] | None = None  # PV-Prognose je Schritt; None = ohne PV-Bilanz
    base_load_kw: list[float] | None = None  # Hausverbrauch ohne WP/Heizstab
    battery_soc_kwh: float = 0.0
    t_out: list[float] | None = None  # Außentemperatur je Schritt (Leistungsgrenze der WP)
    e_min_at: list[float] | None = None  # Puffer-Untergrenze je Zustand 0..N (z. B. Heizkurve bei Frost)


@dataclass
class OptimizerResult:
    status: str
    objective: float
    electricity_kwh: float
    cost_ct: float
    wp_on: np.ndarray
    dhw_mode: np.ndarray
    q_buffer: np.ndarray
    q_dhw: np.ndarray
    rod_on: np.ndarray
    wood_start: int | None
    energy_buffer: np.ndarray  # N+1
    energy_dhw: np.ndarray  # N+1
    starts: int
    comfort_shortfall_kwh: float = 0.0  # Untergrenzen verfehlt (sollte 0 sein)
    pv_used_kwh: float = 0.0  # PV-Strom direkt oder über die Batterie in WP/Heizstab
    grid_import: np.ndarray | None = None
    battery_soc: np.ndarray | None = None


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


def optimize(inp: OptimizerInput, cfg: OptimizerConfig, time_limit_s: float | None = None) -> OptimizerResult:
    """Löst den Fahrplan. Ist die nachgebildete Batterie-Eigenregelung in der Zeit nicht lösbar,
    wird ohne sie (Batterie frei planbar, leicht optimistisch) neu gerechnet."""
    if time_limit_s is None:
        time_limit_s = cfg.time_limit_s
    _validate_problem(inp, cfg, time_limit_s)
    ems = inp.pv_kw is not None and cfg.battery_kwh > 0 and not cfg.battery_controllable
    try:
        res = _optimize(inp, cfg, time_limit_s)
    except RuntimeError:
        if not ems:
            raise
        res = None
    if ems and (res is None or (res.status.startswith("Time limit") and res.comfort_shortfall_kwh > 1e-3)):
        res = _optimize(inp, replace(cfg, battery_controllable=True), time_limit_s)
        res.status = "Batterie-Nachbildung vereinfacht: " + res.status
    return res


def _optimize(inp: OptimizerInput, cfg: OptimizerConfig, time_limit_s: float) -> OptimizerResult:
    N = len(inp.price_ct)
    dt = cfg.step_h
    has_dhw = inp.w_cap > 0
    burn_ratio = cfg.wood_burn_h / dt
    if not math.isfinite(burn_ratio) or cfg.wood_burn_h <= 0 or not math.isclose(
        burn_ratio, round(burn_ratio), rel_tol=0.0, abs_tol=1e-8
    ):
        raise ValueError("wood_burn_h muss ein positives Vielfaches von step_h sein")
    if not math.isfinite(cfg.wood_burn_kwh) or cfg.wood_burn_kwh <= 0:
        raise ValueError("wood_burn_kwh muss positiv und endlich sein")
    burn_steps = int(round(burn_ratio))
    wood_per_step = cfg.wood_burn_kwh / burn_steps

    ix = _Idx()
    qb, qd, u, s, r, wb, dhw_mode = (ix.add(n, N) for n in ("qb", "qd", "u", "s", "r", "wb", "dhw_mode"))
    dm = ix.add("dm", N)  # |Ventilwechsel| je Schritt (stetig), für Wechselkosten
    one = ix.add("one", 1)  # fest 1: hebt die Zielfunktion ins Positive (sinnvolle relative Lücke)
    ev = ix.add("ev", 1)
    slL = ix.add("slL", 1)  # Legionellen-Ziel verfehlt (kWh), nicht Teil der Komfortprüfung  # Puffer-Endenergie, die noch einen Wert hat (künftiger Heizbedarf)
    E, W = ix.add("E", N + 1), ix.add("W", N + 1)
    slE, slW = ix.add("slE", N + 1), ix.add("slW", N + 1)
    # Nicht gedeckter Bedarf (Speicher leer und WP gesperrt): hält das Problem lösbar
    unE, unW = ix.add("unE", N), ix.add("unW", N)
    hiE, inc, high_level = ix.add("hiE", N + 1), ix.add("inc", N), ix.add("high_level", N + 1)
    imp, exp_, ch, dis = (ix.add(n, N) for n in ("imp", "exp", "ch", "dis"))
    soc, g = ix.add("soc", N + 1), ix.add("g", N)  # g=1: Netzbezug erlaubt, kein Laden
    # Eigenregelung der Batterie: e leer, w Entladen am Limit, f voll, v Laden am Limit
    be, bw, bf, bv = (ix.add(n, N) for n in ("be", "bw", "bf", "bv"))
    use_pv = inp.pv_kw is not None
    nv = ix.n

    lo = np.zeros(nv)
    hi = np.full(nv, np.inf)
    integ = np.zeros(nv)
    for blk in (u, s, r, wb, dhw_mode, high_level):
        hi[blk] = 1
        integ[blk] = 1
    # Ausgeführt wird immer nur der aktuelle Schritt. Ganzzahlig (exakt) gerechnet wird
    # deshalb nur der nahe Horizont; dahinter genügt die stetige Näherung (WW/Puffer
    # anteilig je Schritt, Hochtemperaturanteil als Untergrenze). Das hält die Rechenzeit klein.
    exact = min(N, int(round(cfg.exact_horizon_h / dt)))
    integ[dhw_mode.start + exact:dhw_mode.stop] = 0
    # Auch Ein/Aus, Starts und Heizstab hinter dem exakten Horizont stetig: dort geht es nur noch
    # um den Wert der gespeicherten Wärme, nicht um konkrete Schaltbefehle.
    for blk in (u, s, r):
        integ[blk.start + exact:blk.stop] = 0
    integ[high_level.start + exact + 1:high_level.stop] = 0
    wp_cap = wp_capacity_kw(inp.t_out, N, cfg)
    hi[qb] = wp_cap
    hi[qd] = wp_cap * cfg.dhw_max_share if has_dhw else 0.0
    hi[dhw_mode] = 1.0 if has_dhw else 0.0

    # Zustandsgrenzen (Untergrenzen weich über Schlupf, Obergrenzen hart)
    lo[E], hi[E] = 0.0, inp.e_cap
    lo[W], hi[W] = 0.0, (inp.w_cap if has_dhw else 0.0)
    e_start = min(max(inp.e0, 0.0), inp.e_cap)
    w_start = min(max(inp.w0, 0.0), inp.w_cap) if has_dhw else 0.0
    lo[E.start] = hi[E.start] = e_start
    lo[W.start] = hi[W.start] = w_start
    for t, cap in inp.w_cap_at.items():
        if has_dhw and 0 <= t <= N:
            hi[W.start + t] = max(hi[W.start + t], cap)
    hi[slW] = hi[slW] if has_dhw else 0.0

    # Sperren aus HA
    for t in range(min(inp.wp_locked_steps, N)):
        hi[u.start + t] = 0
    # Mindestlauf-/Stillstandszeit des Verdichters
    if inp.wp_on_now and inp.wp_locked_steps == 0:
        for t in range(max(0, cfg.wp_min_run_steps - inp.wp_run_steps_now)):
            if t < N:
                lo[u.start + t] = 1
    elif not inp.wp_on_now:
        off_remaining = max(0, cfg.wp_min_off_steps - inp.wp_off_steps_now)
        for t in range(min(off_remaining, N)):
            hi[u.start + t] = 0
    # Das Ventil bleibt während der erforderlichen Verdichter-Lauf-/Stillstands-
    # Schutzzeit in seiner aktuellen Stellung. Danach wird ein Wechsel nur erlaubt,
    # wenn der Verdichter im Umschaltintervall und zuvor mindestens min_off_steps
    # vollständige Intervalle aus war.
    forced_steps = inp.wp_locked_steps  # so lange liegt die Betriebsart fest (für die Komfortprüfung)
    if has_dhw and cfg.valve_switch_needs_stop:
        if inp.wp_on_now:
            first_switch_step = max(
                inp.wp_locked_steps,
                max(0, cfg.wp_min_run_steps - inp.wp_run_steps_now) + cfg.wp_min_off_steps,
            )
        else:
            first_switch_step = max(
                inp.wp_locked_steps,
                max(0, cfg.wp_min_off_steps - inp.wp_off_steps_now),
            )
        current_mode = 1.0 if inp.dhw_mode_now else 0.0
        forced_steps = max(forced_steps, first_switch_step + 1)
        for t in range(min(first_switch_step, N)):
            lo[dhw_mode.start + t] = hi[dhw_mode.start + t] = current_mode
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
        in_window = inp.wood_allowed[t] if inp.wood_allowed is not None else (
            cfg.wood_hours[0] <= hour < cfg.wood_hours[1]
        )
        allowed = cfg.wood_enabled and not inp.wood_burning and t >= lead and t + burn_steps <= N and in_window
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
        # Exklusive hydraulische Pfade: WW-Modus sperrt den Pufferpfad,
        # Puffermodus sperrt den WW-Pfad. Beide Pfade benötigen den Verdichter.
        m = dhw_mode.start + t
        a = row(); a[qb.start + t] = 1; a[m] = cfg.wp_max_kw
        add(a, -np.inf, cfg.wp_max_kw)
        a = row(); a[qb.start + t] = 1; a[u.start + t] = -cfg.wp_max_kw
        add(a, -np.inf, 0)
        a = row(); a[qd.start + t] = 1; a[m] = -cfg.wp_max_kw
        add(a, -np.inf, 0)
        a = row(); a[qd.start + t] = 1; a[u.start + t] = -cfg.wp_max_kw
        add(a, -np.inf, 0)
        # Bei einer Modusänderung muss der Verdichter im aktuellen und in den
        # erforderlichen vorherigen Intervallen aus sein. Die zwei Ungleichungen
        # bilden |mode[t] - mode[t-1]| ab, ohne zusätzliche Binärvariablen.
        if has_dhw:
            a = row(); a[dm.start + t] = 1; a[m] = -1
            if t > 0:
                a[dhw_mode.start + t - 1] = 1
            add(a, -(1.0 if inp.dhw_mode_now else 0.0) if t == 0 else 0.0, np.inf)
            a = row(); a[dm.start + t] = 1; a[m] = 1
            if t > 0:
                a[dhw_mode.start + t - 1] = -1
            add(a, (1.0 if inp.dhw_mode_now else 0.0) if t == 0 else 0.0, np.inf)
        if not cfg.valve_switch_needs_stop or t >= exact:
            # Hinter dem exakten Horizont ist der Modus anteilig; die Stillstandsregel greift,
            # sobald der Schritt in den exakten Horizont rückt (neu geplant wird alle 15 min).
            pass
        elif has_dhw and t == 0:
            if inp.dhw_mode_now:
                a = row(); a[u.start + t] = 1; a[m] = -1
                add(a, -np.inf, 0)
            else:
                a = row(); a[u.start + t] = 1; a[m] = 1
                add(a, -np.inf, 1)
        elif has_dhw:
            prev = dhw_mode.start + t - 1
            for sign in (-1.0, 1.0):
                a = row(); a[u.start + t] = 1
                a[m] = sign; a[prev] = -sign
                add(a, -np.inf, 1)
                for k in range(1, cfg.wp_min_off_steps + 1):
                    if t - k >= 0:
                        a = row(); a[u.start + t - k] = 1
                        a[m] = sign; a[prev] = -sign
                        add(a, -np.inf, 1)
        # Mindestleistung gilt für die Summe der beiden (exklusiven) Verbraucher.
        a = row(); a[qb.start + t] = 1; a[qd.start + t] = 1
        add(a, -np.inf, float(wp_cap[t]))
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
        a[unE.start + t] = -dt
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
            a[unW.start + t] = -dt
            d = -inp.dhw_demand_kw[t] * dt
            add(a, d, d)

    for t in range(N + 1):
        a = row(); a[E.start + t] = 1; a[slE.start + t] = 1
        e_need = inp.e_min
        if inp.e_min_at is not None and t < len(inp.e_min_at):
            e_need = min(inp.e_cap, max(e_need, inp.e_min_at[t]))
        add(a, e_need, np.inf)
        if has_dhw:
            a = row(); a[W.start + t] = 1; a[slW.start + t] = 1
            add(a, inp.w_min, np.inf)
            w_req = inp.w_required_at.get(t, 0.0)
            if w_req > inp.w_min:
                # Legionellen-Ziel mit eigenem, milderem Schlupf: die WP soll es erreichen; den
                # Heizstab dafür stundenlang laufen zu lassen (oben 70 °C, unten kalt) lohnt nicht.
                a = row(); a[W.start + t] = 1; a[slW.start + t] = 1; a[slL.start] = 1
                add(a, w_req, np.inf)

    a = row(); a[wb] = 1
    add(a, 0, 1)

    # Hochtemperatur-Anteil des Puffers: hiE >= E - e_low, inc >= Zuwachs von hiE
    use_tiers = inp.e_low is not None and inp.cop_buffer_high is not None
    if use_tiers:
        # Exakte Positivteil-Linearisierung: hiE = max(E - e_low, 0).
        # Nur eine Untergrenze wäre falsch: der Solver könnte hiE beliebig
        # hochsetzen und damit den kostenpflichtigen Hochtemperatur-Zuwachs umgehen.
        big_e = max(1.0, inp.e_cap)
        for t in range(N + 1):
            z = high_level.start + t
            h = hiE.start + t
            e = E.start + t
            a = row(); a[h] = 1; a[e] = -1
            add(a, -inp.e_low, np.inf)  # hiE >= E - e_low
            a = row(); a[h] = 1; a[z] = -big_e
            add(a, -np.inf, 0)  # hiE <= M*z
            a = row(); a[h] = 1; a[e] = -1; a[z] = big_e
            add(a, -np.inf, big_e - inp.e_low)  # hiE <= E-e_low + M*(1-z)
        for t in range(N):
            a = row(); a[inc.start + t] = 1; a[hiE.start + t + 1] = -1; a[hiE.start + t] = 1
            add(a, 0, np.inf)
    else:
        hi[hiE] = 0
        hi[inc] = 0
        hi[high_level] = 0

    # Strombilanz mit PV und Batterie:
    #   Netzbezug - Einspeisung = WP + Heizstab + Hauslast - PV + Laden - Entladen
    # Die Batterie lädt nur aus PV (wie im Eigenverbrauchsbetrieb), entlädt jederzeit.
    cop_b = np.maximum(1.0, np.asarray(inp.cop_buffer, float))
    cop_d = np.maximum(1.0, np.asarray(inp.cop_dhw, float))
    use_tiers_el = inp.e_low is not None and inp.cop_buffer_high is not None
    if use_tiers_el:
        cop_h = np.maximum(1.0, np.asarray(inp.cop_buffer_high, float))
    if use_pv:
        pv = np.asarray(_pad(inp.pv_kw, N), float)
        base = np.asarray(_pad(inp.base_load_kw or [0.0], N), float)
        eff = cfg.battery_eff
        cap_b = cfg.battery_kwh
        big_kw = cfg.wp_max_kw + cfg.rod_kw + float(base.max()) + cfg.battery_max_kw + 5.0
        ems = cap_b > 0 and not cfg.battery_controllable
        ems_steps = int(round(cfg.battery_ems_h / dt))
        smin, delta, bmax = cfg.battery_min_soc * cap_b, 0.05, cfg.battery_max_kw

        def ems_rows(t: int) -> None:
            """Batterie nicht steuerbar: Netzbezug nur, wenn sie leer ist oder schon voll
            entlädt; Einspeisung nur, wenn sie voll ist oder schon voll lädt."""
            for blk in (be, bw):
                integ[blk.start + t] = 1; hi[blk.start + t] = 1
            a = row(); a[imp.start + t] = 1; a[be.start + t] = -big_kw; a[bw.start + t] = -big_kw
            add(a, -np.inf, 0)
            a = row(); a[dis.start + t] = 1; a[bw.start + t] = -bmax
            add(a, 0, np.inf)
            a = row(); a[soc.start + t + 1] = 1; a[be.start + t] = cap_b
            add(a, -np.inf, smin + delta + cap_b)
            if pv[t] > 0:
                for blk in (bf, bv):
                    integ[blk.start + t] = 1; hi[blk.start + t] = 1
                a = row(); a[exp_.start + t] = 1; a[bf.start + t] = -pv[t]; a[bv.start + t] = -pv[t]
                add(a, -np.inf, 0)
                a = row(); a[ch.start + t] = 1; a[bv.start + t] = -min(bmax, pv[t])
                add(a, 0, np.inf)
                a = row(); a[soc.start + t + 1] = 1; a[bf.start + t] = -cap_b
                add(a, -delta, np.inf)
                # nicht gleichzeitig laden und entladen
                a = row(); a[dis.start + t] = 1; a[g.start + t] = -bmax
                add(a, -np.inf, 0)
        hi[exp_] = pv
        for t in range(N):
            hi[ch.start + t] = min(cfg.battery_max_kw, pv[t]) if cap_b > 0 else 0.0
            hi[dis.start + t] = cfg.battery_max_kw if cap_b > 0 else 0.0
            a = row()
            a[imp.start + t] = 1; a[exp_.start + t] = -1; a[ch.start + t] = -1; a[dis.start + t] = 1
            a[qb.start + t] = -1 / cop_b[t]
            if has_dhw:
                a[qd.start + t] = -1 / cop_d[t]
            a[r.start + t] = -cfg.rod_kw
            if use_tiers_el:
                a[inc.start + t] = -max(0.0, 1 / cop_h[t] - 1 / cop_b[t]) / dt
            add(a, base[t] - pv[t], base[t] - pv[t])
            # Kein Laden aus dem Netz: entweder Bezug oder Laden (nur tagsüber binär)
            if (not ems or t >= ems_steps) and hi[ch.start + t] > 0:
                # Vereinfachung ohne Binärvariable: Laden höchstens aus dem PV-Überschuss
                # über der Hauslast. Die WP kann dann trotzdem Netzstrom beziehen.
                hi[ch.start + t] = min(hi[ch.start + t], max(0.0, pv[t] - base[t]))
                lo[g.start + t] = hi[g.start + t] = 1
            elif hi[ch.start + t] > 0:
                integ[g.start + t] = 1
                hi[g.start + t] = 1
                a = row(); a[imp.start + t] = 1; a[g.start + t] = -big_kw
                add(a, -np.inf, 0)
                a = row(); a[ch.start + t] = 1; a[g.start + t] = hi[ch.start + t]
                add(a, -np.inf, hi[ch.start + t])
            else:
                lo[g.start + t] = hi[g.start + t] = 1
            a = row(); a[soc.start + t + 1] = 1; a[soc.start + t] = -1
            a[ch.start + t] = -eff * dt; a[dis.start + t] = dt / eff
            add(a, 0, 0)
            if ems and t < ems_steps:
                ems_rows(t)
        lo[soc] = cfg.battery_min_soc * cap_b
        hi[soc] = cap_b
        s0 = min(max(inp.battery_soc_kwh, 0.0), cap_b)
        # SoC schon unter dem Mindest-SoC (Victron im Winter): nicht weiter entladen,
        # aber auch nicht sofort auf den Mindest-SoC springen müssen.
        lo[soc] = min(lo[soc.start], s0)
        # Den gemessenen Start-SoC niemals künstlich auf den Mindest-SoC anheben.
        # Falls er darunter liegt, muss das Modell die reale Unterdeckung abbilden.
        lo[soc.start] = hi[soc.start] = s0
    else:
        for blk in (imp, exp_, ch, dis, soc, g):
            hi[blk] = 0
    if not (use_pv and ems):
        for blk in (be, bw, bf, bv):
            hi[blk] = 0
    else:
        for blk in (bf, bv):  # nachts ohne PV nicht gebraucht
            for t in range(N):
                if integ[blk.start + t] == 0:
                    hi[blk.start + t] = 0

    # Zielfunktion: Punkte je kWh Strom = energy_weight + cost_weight * Preis
    c = np.zeros(nv)
    price = np.asarray(inp.price_ct, float)
    el_pts = cfg.energy_weight + cfg.cost_weight * price
    if use_pv:
        # Netzstrom zählt voll (Energie + Preis); PV-Strom kostet die entgangene Einspeisung
        c[imp] = el_pts * dt
        c[exp_] = -cfg.cost_weight * cfg.feed_in_ct * dt
        c[soc.start + N] = -(cfg.cost_weight * cfg.feed_in_ct + 0.5 * cfg.energy_weight) * cfg.battery_eff
    else:
        c[qb] = el_pts * dt / cop_b
        if has_dhw:
            c[qd] = el_pts * dt / cop_d
        c[r] = el_pts * cfg.rod_kw * dt
    c[r] += cfg.rod_penalty_per_kwh * cfg.rod_kw * dt  # Heizstab nur als Reserve
    c[s] = cfg.start_penalty
    # Jeder Ventilwechsel kostet einen Verdichter-Stillstand (wenn verlangt), sonst nur wenig
    c[dm] = cfg.valve_switch_penalty if cfg.valve_switch_needs_stop else 0.01
    c[wb] = (
        cfg.cost_weight * cfg.wood_price_ct_per_kwh * cfg.wood_burn_kwh
        + cfg.energy_weight * cfg.wood_energy_factor * cfg.wood_burn_kwh
        + cfg.wood_comfort_malus
    )
    c[slE] = cfg.comfort_penalty_per_kwh
    c[slW] = cfg.comfort_penalty_per_kwh
    c[slL] = cfg.legionella_penalty_per_kwh
    c[unE] = c[unW] = 4 * cfg.comfort_penalty_per_kwh * dt
    if use_tiers:
        # Mehrverbrauch, wenn Wärme auf höherem Temperaturniveau eingelagert wird
        if not use_pv:
            c[inc] = el_pts * np.maximum(0.0, 1.0 / cop_h - 1.0 / cop_b)
    # Restwert der gespeicherten Energie am Ende (sonst leert der Plan alles)
    unit_value = cfg.terminal_value_factor * float(np.median(el_pts / cop_b))
    # Gespeicherte Pufferwärme ist am Horizontende nur so viel wert, wie danach voraussichtlich
    # verheizt wird (ein Tag Bedarf wie im Horizont). Im Sommer ist das ~0: sonst lädt die KI
    # PV-Strom in einen Puffer, den niemand braucht.
    useful = float(np.mean(inp.heat_demand_kw)) * 24.0 if N else 0.0
    hi[ev] = max(0.0, useful)
    a = row(); a[ev.start] = 1; a[E.start + N] = -1
    add(a, -np.inf, 0.0)
    c[ev] = -unit_value
    if has_dhw:
        c[W.start + N] = -unit_value

    # Die Restwerte am Horizontende sind negativ; ohne Verschiebung liegt die Zielfunktion nahe 0
    # und HiGHS meldet bedeutungslose relative Lücken (> 100 %).
    lo[one] = hi[one] = 1.0
    c[one] = max(0.0, -float(np.sum(np.minimum(c, 0.0) * np.where(np.isfinite(hi), hi, 0.0))))
    res = milp(
        c,
        constraints=LinearConstraint(np.vstack(rows), np.asarray(lbs), np.asarray(ubs)),
        integrality=integ,
        bounds=Bounds(lo, hi),
        options={"time_limit": time_limit_s, "mip_rel_gap": 0.01},
    )
    # Optimal oder, bei Zeitlimit, eine zulässige Lösung mit nachweislich kleiner Lücke zum Optimum.
    gap = getattr(res, "mip_gap", None)
    good_enough = res.status == 1 and res.x is not None and gap is not None and gap <= cfg.max_mip_gap
    if (res.status != 0 and not good_enough) or res.x is None or res.fun is None:
        raise RuntimeError(f"Optimierer nicht optimal/ohne Lösung (Status {res.status}): {res.message}")
    if not np.all(np.isfinite(res.x)) or not math.isfinite(float(res.fun)):
        raise RuntimeError("Optimierer lieferte nicht-endliche Variablen oder Zielfunktion")
    x = res.x
    wood = np.flatnonzero(x[wb] > 0.5)
    el = x[qb] * dt / cop_b + (x[qd] * dt / cop_d if has_dhw else 0.0) + x[r] * cfg.rod_kw * dt
    if use_tiers:
        el = el + x[inc] * np.maximum(0.0, 1.0 / cop_h - 1.0 / cop_b)
    pv_used = 0.0
    if use_pv:
        # Netzbezug, der auf Heizung entfällt: gesamt minus Bezug ohne Heizung (vereinfachte Zuordnung)
        grid = x[imp] * dt
        own = np.maximum(0.0, base - pv) * dt
        heat_grid = np.clip(grid - own, 0.0, el)
        pv_used = float(np.sum(el - heat_grid))
        el_total = float(np.sum(heat_grid))
        cost = float(np.sum(heat_grid * price))
    else:
        el_total = float(np.sum(el))
        cost = float(np.sum(el * price))
    comfort_shortfall = float(x[slE].sum() + x[slW].sum())
    # Eine Unterdeckung, die schon beim Start besteht (z. B. nach dem Duschen), ist nicht
    # vermeidbar. Nur Unterdeckung, die im Plan neu entsteht oder wächst, verwirft den Plan.
    # Wachsende Unterdeckung zählt nur, wo die WP noch Luft hatte (nicht gesperrt, nicht an der
    # Leistungsgrenze): steigt der Bedarf bei Frost schneller als die Kaskade liefern kann, ist das
    # nicht vermeidbar und kein Grund, den Plan zu verwerfen.
    headroom = (hi[u] > 0) & (x[qb] + x[qd] < wp_cap - 0.1)
    headroom[:min(forced_steps, N)] = False  # Ventil darf erst nach Lauf-/Stillstandszeit wechseln
    avoidable = sum(float(np.sum(np.maximum(0.0, np.diff(x[sl])) * headroom)) for sl in (slE, slW))
    # Ungedeckter Bedarf zählt nur, wo die WP ihn hätte decken können: nicht gesperrt, nicht an der
    # Leistungsgrenze und nicht durch die laufende Betriebsart festgelegt (z. B. WW-Ladung, die erst
    # nach Mindestlaufzeit und Ventil-Stillstand auf Heizen wechseln darf). Der Solver nimmt
    # ungedeckten Bedarf auch als billigeren Ersatz für eine länger anhaltende Unterdeckung
    # (Pufferziel bei Frost beim Start noch nicht erreicht) – das ist dann genauso unvermeidbar.
    wp_free = int(np.argmax(hi[u] > 0)) if np.any(hi[u] > 0) else N
    unserved = (x[unE] + x[unW]) * dt
    comfort_shortfall += float(unserved.sum())
    serve_ok = headroom.copy()
    serve_ok[:min(wp_free + 1, N)] = False
    avoidable += float(np.sum(unserved * serve_ok))
    # Bewiesen optimal (Lücke <= mip_rel_gap): Unterdeckung kostet 5000 Punkte je kWh und Schritt,
    # mehr als jeder Strom-, Start- oder Heizstab-Vorteil. Bleibt trotzdem welche, ist sie im Modell
    # unvermeidbar (z. B. Ventilwechsel mit Stillstand, Pufferziel bei Frost beim Start verfehlt).
    # Nur eine nach Zeitlimit abgebrochene Lösung kann Komfort „verschenken“ – nur die wird geprüft.
    if res.status != 0 and avoidable > cfg.max_comfort_shortfall_kwh:
        raise RuntimeError(f"Vermeidbare Komfort-Unterdeckung {avoidable:.2f} kWh überschreitet das Limit {cfg.max_comfort_shortfall_kwh:.2f} kWh")
    return OptimizerResult(
        status=str(res.message),
        objective=float(res.fun) - float(c[one][0]),
        electricity_kwh=el_total,
        cost_ct=cost,
        wp_on=x[u] > 0.5,
        dhw_mode=x[dhw_mode] > 0.5,
        q_buffer=x[qb],
        q_dhw=x[qd],
        rod_on=x[r] > 0.5,
        wood_start=int(wood[0]) if len(wood) else None,
        energy_buffer=x[E],
        energy_dhw=x[W],
        starts=int(round(x[s].sum())),
        comfort_shortfall_kwh=comfort_shortfall,
        pv_used_kwh=pv_used,
        grid_import=x[imp] if use_pv else None,
        battery_soc=x[soc] if use_pv else None,
    )


def _validate_problem(inp: OptimizerInput, cfg: OptimizerConfig, time_limit_s: float) -> None:
    """Fail-fast validation before constructing a potentially unsafe MILP."""
    if not math.isfinite(time_limit_s) or time_limit_s <= 0:
        raise ValueError("time_limit_s muss positiv und endlich sein")
    if not math.isfinite(cfg.step_h) or cfg.step_h <= 0:
        raise ValueError("step_h muss positiv und endlich sein")
    if not inp.price_ct:
        raise ValueError("Leerer Optimierungshorizont")
    n = len(inp.price_ct)
    series = {"price_ct": inp.price_ct, "heat_demand_kw": inp.heat_demand_kw, "dhw_demand_kw": inp.dhw_demand_kw, "cop_buffer": inp.cop_buffer, "cop_dhw": inp.cop_dhw}
    if inp.cop_buffer_high is not None: series["cop_buffer_high"] = inp.cop_buffer_high
    if inp.wood_allowed is not None and len(inp.wood_allowed) != n: raise ValueError(f"wood_allowed muss exakt {n} Werte enthalten")
    if inp.pv_kw is not None: series["pv_kw"] = inp.pv_kw
    if inp.base_load_kw is not None: series["base_load_kw"] = inp.base_load_kw
    for name, values in series.items():
        if len(values) != n: raise ValueError(f"{name} muss exakt {n} Werte enthalten")
        if not np.all(np.isfinite(np.asarray(values, dtype=float))): raise ValueError(f"{name} enthält NaN/Inf")
    for name in ("price_ct", "heat_demand_kw", "dhw_demand_kw", "pv_kw", "base_load_kw"):
        values = getattr(inp, name)
        if values is not None and np.any(np.asarray(values, dtype=float) < 0): raise ValueError(f"{name} darf keine negativen Werte enthalten")
    for name in ("cop_buffer", "cop_dhw", "cop_buffer_high"):
        values = getattr(inp, name)
        if values is not None and np.any(np.asarray(values, dtype=float) <= 1.0): raise ValueError(f"{name} muss COP-Werte > 1 enthalten")
    scalars = (inp.start_hour, inp.e0, inp.e_min, inp.e_cap, inp.w0, inp.w_min, inp.w_cap)
    if not all(math.isfinite(v) for v in scalars): raise ValueError("Energie-/Zeitparameter müssen endlich sein")
    if not (0 <= inp.e_min <= inp.e_cap) or not (0 <= inp.e0 <= inp.e_cap): raise ValueError("Ungültige Pufferenergiegrenzen")
    if inp.w_cap < 0 or inp.w_min < 0 or inp.w0 < 0 or (inp.w_cap > 0 and inp.w_min > inp.w_cap): raise ValueError("Ungültige Warmwasser-Energiegrenzen")
    if (not all(math.isfinite(v) for v in (cfg.wp_min_kw, cfg.wp_max_kw))
            or cfg.wp_min_kw < 0 or cfg.wp_max_kw <= 0 or cfg.wp_min_kw > cfg.wp_max_kw):
        raise ValueError("Ungültige WP-Leistungsgrenzen")
    if cfg.wp_min_run_steps < 0 or cfg.wp_min_off_steps < 0 or inp.wp_run_steps_now < 0 or inp.wp_off_steps_now < 0 or inp.wp_locked_steps < 0:
        raise ValueError("WP-Lauf- und Sperrzeiten dürfen nicht negativ sein")
    if (not math.isfinite(cfg.wood_lead_h) or not math.isfinite(cfg.battery_ems_h)
            or cfg.wood_lead_h < 0 or cfg.battery_ems_h < 0):
        raise ValueError("Holz-Vorlaufzeit und Batterie-EMS-Horizont dürfen nicht negativ sein")
    weights = (cfg.energy_weight, cfg.cost_weight, cfg.start_penalty,
               cfg.comfort_penalty_per_kwh, cfg.terminal_value_factor,
               cfg.wood_price_ct_per_kwh, cfg.wood_energy_factor)
    if not all(math.isfinite(v) and v >= 0 for v in weights):
        raise ValueError("Optimierungsgewichte und Holzkosten müssen endlich und nicht-negativ sein")
    if (not all(math.isfinite(v) for v in (cfg.rod_kw, cfg.battery_kwh, cfg.battery_max_kw))
            or cfg.rod_kw < 0 or cfg.battery_kwh < 0 or cfg.battery_max_kw < 0):
        raise ValueError("Heizstab- und Batterieparameter müssen endlich und nicht-negativ sein")
    if not (0 < cfg.battery_eff <= 1) or not (0 <= cfg.battery_min_soc <= 1): raise ValueError("Ungültiger Batterie-Wirkungsgrad oder Mindest-SoC")
    if cfg.rod_target not in ("buffer", "dhw"): raise ValueError("Ungültiges rod_target")
    if not math.isfinite(cfg.wood_burn_h) or cfg.wood_burn_h <= 0:
        raise ValueError("wood_burn_h muss positiv und endlich sein")
    if not math.isfinite(cfg.wood_burn_kwh) or cfg.wood_burn_kwh <= 0:
        raise ValueError("wood_burn_kwh muss positiv und endlich sein")
    if not math.isfinite(cfg.max_comfort_shortfall_kwh) or cfg.max_comfort_shortfall_kwh < 0:
        raise ValueError("max_comfort_shortfall_kwh muss endlich und nicht-negativ sein")
    if not math.isfinite(inp.battery_soc_kwh) or not 0 <= inp.battery_soc_kwh <= cfg.battery_kwh:
        raise ValueError("Batterie-SoC liegt außerhalb der konfigurierten Kapazität")
    if inp.e_low is not None and (not math.isfinite(inp.e_low) or not 0 <= inp.e_low <= inp.e_cap):
        raise ValueError("e_low liegt außerhalb der Pufferkapazität")
    if (not math.isfinite(cfg.buffer_loss_per_h) or not math.isfinite(cfg.dhw_loss_per_h)
            or cfg.buffer_loss_per_h < 0 or cfg.dhw_loss_per_h < 0):
        raise ValueError("Speicherverluste dürfen nicht negativ sein")
    if cfg.buffer_loss_per_h * cfg.step_h >= 1 or cfg.dhw_loss_per_h * cfg.step_h >= 1:
        raise ValueError("Speicherverluste pro Zeitschritt sind unplausibel hoch")
    if not (0 <= cfg.wood_hours[0] < cfg.wood_hours[1] <= 24):
        raise ValueError("wood_hours muss ein gültiges lokales Zeitfenster sein")
    for mapping in (inp.w_required_at, inp.w_cap_at):
        if any(not (0 <= t <= n and math.isfinite(v) and v >= 0) for t, v in mapping.items()): raise ValueError("Ungültige Warmwasser-Zustandsgrenze")


def _pad(vals: list[float], n: int) -> list[float]:
    vals = list(vals) or [0.0]
    return (vals + [vals[-1]] * n)[:n]


def wp_capacity_kw(t_out: list[float] | None, n: int, cfg: OptimizerConfig) -> np.ndarray:
    """Thermische Höchstleistung der Kaskade je Schritt (sinkt bei Kälte)."""
    if t_out is None:
        return np.full(n, cfg.wp_max_kw)
    t = np.asarray((list(t_out) + [t_out[-1]] * n)[:n] if t_out else [7.0] * n, dtype=float)
    f = np.clip(1 + cfg.wp_capacity_slope * (t - 7.0), cfg.wp_capacity_min, 1.1)
    return np.maximum(cfg.wp_min_kw, cfg.wp_max_kw * f)
