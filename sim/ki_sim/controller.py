"""Der echte KI-Server (Paket ``ki_heizung``) im Zeitraffer, ohne MQTT.

Bildet ``Service._plan_once`` / ``_publish_current`` nach, nur mit Simulationszeit statt
Wanduhr und mit der Wetterprognose des Simulators statt Open-Meteo. Benutzt werden
die Originalfunktionen: ``snapshot_from_state``, ``plan``, ``current_step``,
``BufferDrawDetector``, ``DhwProfile``, ``BaseLoadProfile``.
"""
from __future__ import annotations

import copy
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import yaml

from ki_heizung.dhw import BufferDrawDetector
from ki_heizung.learning import BaseLoadProfile, DhwProfile, Excitation, base_load_from_state
from ki_heizung.optimizer import OptimizerConfig
from ki_heizung.planner import PlannerConfig, current_step, plan
from ki_heizung.rc_model import HouseHeatModel
from ki_heizung.service import snapshot_from_state
from ki_heizung.tariff import TimeOfUseTariff
from ki_heizung.weather import resample

from .config import SIM_DIR

_LOGGER = logging.getLogger("ki_sim.server")


def load_server_config(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_absolute():
        p = (SIM_DIR / p).resolve()
    return yaml.safe_load(p.read_text())


class SimServer:
    def __init__(self, server_cfg: dict[str, Any], sim_cfg: dict[str, Any], forecast: Callable[[datetime, int], list],
                 dhw_history: list[tuple[datetime, float]] | None = None) -> None:
        cfg = copy.deepcopy(server_cfg)
        cfg.setdefault("planner", {})["horizon_h"] = float(sim_cfg.get("horizont_h", cfg["planner"].get("horizon_h", 48)))
        cfg.setdefault("optimizer", {})["time_limit_s"] = float(sim_cfg.get("zeitlimit_s", 10))
        self.cfg = cfg
        self.replan = timedelta(minutes=float(sim_cfg.get("neuplanen_min", 60)))
        self.forecast = forecast
        self.tariff = TimeOfUseTariff.from_config(cfg["tariff"])
        self.pcfg = PlannerConfig(**cfg.get("planner", {}))
        ocfg = dict(cfg.get("optimizer", {}))
        if "wood_hours" in ocfg:
            ocfg["wood_hours"] = tuple(ocfg["wood_hours"])
        self.ocfg = OptimizerConfig(**ocfg)
        self.house = HouseHeatModel(**cfg.get("house", {}))
        self.dhw_profile = DhwProfile()
        if sim_cfg.get("ww_profil", "vorgelernt") == "vorgelernt" and dhw_history:
            by_week: dict[tuple[int, int], list] = {}
            for t, kwh in dhw_history:
                by_week.setdefault(t.isocalendar()[:2], []).append((t, kwh))
            for wk in sorted(by_week):
                self.dhw_profile.learn_week(by_week[wk])
        self.base_load = BaseLoadProfile(default_kw=cfg.get("planner", {}).get("base_load_kw", 0.6))
        dd = cfg.get("draw_detector", {})
        self.draw_detector = BufferDrawDetector(
            volume_l=cfg.get("dhw", {}).get("volume_l", 800),
            drop_k_per_min=dd.get("drop_k_per_min", 0.4),
            quiet=timedelta(minutes=dd.get("quiet_min", 4)),
            min_duration=timedelta(minutes=dd.get("min_duration_min", 3)),
        )
        self.state: dict[str, Any] | None = None
        self.last_plan: dict[str, Any] | None = None
        self.last_plan_at: datetime | None = None
        self.dhw_events: list[tuple[datetime, float]] = []
        self.detected: list[dict[str, Any]] = []
        self.alerts: list[str] = []
        self.notifications: list[dict[str, Any]] = []
        self.solve_s: list[float] = []
        self.offline_until: datetime | None = None
        self._week: tuple[int, int] | None = None

    # ------------------------------------------------------------------ Eingang
    def observe(self, msg: dict[str, Any]) -> None:
        """Wie ``Service._listen`` für ``heizung/state``."""
        self.state = msg
        if msg.get("sensoren_ok") is not True:
            return
        ts = datetime.fromisoformat(msg["time"])
        ww = msg.get("ww") or []
        if len(ww) >= 2 and ww[0] is not None and ww[-1] is not None:
            charging = bool(msg.get("heizstab")) or (bool(msg.get("wp_laeuft")) and msg.get("wp_modus") == "warmwasser")
            ev = self.draw_detector.update(ts, float(ww[0]), float(ww[-1]), charging)
            if ev:
                self.dhw_events.append((ev.start, ev.energy_kwh))
                self.detected.append({"start": ev.start.isoformat(), "kwh": round(ev.energy_kwh, 2), "dusche": ev.shower})
        kw = base_load_from_state(msg, self.ocfg.rod_kw)
        if kw is not None and kw <= 100:
            self.base_load.update(ts, kw)

    def online(self, now: datetime) -> bool:
        return self.offline_until is None or now >= self.offline_until

    # ------------------------------------------------------------------ Planen
    def maybe_plan(self, now: datetime) -> dict[str, Any] | None:
        """Neu planen, wenn fällig. Gibt neue Benachrichtigungen zurück (Ofen anheizen)."""
        if not self.online(now):
            return None
        # wie der Service: feste Taktung; ohne gültigen Plan spätestens nach 15 min neu versuchen
        wait = self.replan if self.last_plan is not None else min(self.replan, timedelta(minutes=15))
        if self.last_plan_at is not None and now - self.last_plan_at < wait:
            return None
        self.last_plan_at = now
        if self.state is None:
            return None
        snap = snapshot_from_state(self.state, self.cfg)
        if snap is None:
            self.last_plan = None
            self.alerts.append(f"{now:%a %H:%M} Ungültige Messwerte – kein Fahrplan")
            return None
        self._learn_if_new_week(now)
        dt = timedelta(hours=self.ocfg.step_h)
        n = int(self.pcfg.horizon_h / self.ocfg.step_h)
        t_out, solar = resample(self.forecast(now, int(self.pcfg.horizon_h) + 2), snap.now, n, dt)
        t0 = time.perf_counter()
        try:
            full, res = plan(
                snap, self.tariff, t_out, solar, self.dhw_profile.forecast_kw(snap.now, n, dt), self.house,
                self.pcfg, self.ocfg, Excitation(**self.cfg.get("excitation", {})),
                self.base_load.forecast_kw(snap.now, n, dt),
            )
        except Exception as exc:  # wie im Service: Plan verwerfen, HA fällt zurück
            _LOGGER.warning("Planung fehlgeschlagen: %s", exc)
            self.last_plan = None
            self.alerts.append(f"{now:%a %H:%M} Optimierung fehlgeschlagen: {exc}")
            return None
        finally:
            self.solve_s.append(time.perf_counter() - t0)
        self.last_plan = full
        self.notifications.extend(full["notifications"])
        return full

    def current(self, now: datetime) -> dict[str, Any] | None:
        """Wie ``_publish_current``: aktueller Schritt oder Invalidierung."""
        if self.last_plan is None:
            return {"version": 2, "valid_until": (now - timedelta(seconds=1)).isoformat(), "wp_enable": False,
                    "wp_mode": "puffer", "heater_rod": False, "reason": "Kein gültiger, aktueller Optimierungsplan"}
        return current_step(self.last_plan, now)

    def _learn_if_new_week(self, now: datetime) -> None:
        week = now.isocalendar()[:2]
        if self._week is None:
            self._week = week
            return
        if week != self._week:
            self.dhw_profile.learn_week(self.dhw_events)
            self.dhw_events = []
            self._week = week
