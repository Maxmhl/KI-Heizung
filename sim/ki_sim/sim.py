"""Simulationskern: Anlage + HA-Logik + (optional) KI-Server, Minute für Minute.

Wird vom Stapellauf (``runner``), von der Web-API (``web``) und vom Live-Betrieb
(``live``) benutzt.
"""
from __future__ import annotations

import copy
import re
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from ki_heizung.tariff import TimeOfUseTariff

from .config import Scenario
from .controller import SimServer, load_server_config
from .ha_logic import HaLogic
from .metrics import Metrics
from .household import HouseholdAgent
from .occupants import Draw
from .plant import Plant
from .weather import pv_kw_from_ghi

HISTORY_EVERY_MIN = 5
EVENT_TYPES = ("dusche", "holz_anheizen", "sensorfehler", "server_aus", "aussentemperatur", "fenster_offen", "thermostat")


class Simulation:
    def __init__(self, scenario: Scenario, controller: str | None = None, seed: int | None = None,
                 with_server: bool = True, ha_logic: bool = True, scenario_id: str | None = None) -> None:
        self.scenario = scenario
        self.scenario_id = scenario_id or scenario.name
        self.controller = controller or scenario.steuerung
        if self.controller not in ("ki", "fallback"):
            raise ValueError("controller muss 'ki' oder 'fallback' sein")
        self.anlage = copy.deepcopy(scenario.anlage)
        a = self.anlage
        self.seed = int(seed if seed is not None else a["wetter"].get("seed", 1))
        self.start = scenario.start
        self.end = scenario.start + timedelta(days=scenario.tage)
        self.dt_s = 60.0
        self.plant = Plant(a, scenario.start, scenario.tage + 1, seed=self.seed)
        self.tz = scenario.tz
        hh = a["bewohner"].get("haushalt") or {}
        self.static_occupants = self.plant.occupants
        self.household = HouseholdAgent(hh, self.tz, seed=self.seed,
                                        circuits=[c.name for c in self.plant.house.circuits])
        self.household_enabled = bool(hh.get("aktiv", False))
        if self.household_enabled:
            self.plant.occupants = self.household
        self.ha = HaLogic(a["ha"], self.tz)
        self.ha.legionellen_letzte = scenario.start - timedelta(days=float(a["ha"].get("legionellen_letzte_tage", 3)))
        self.tariff = TimeOfUseTariff.from_config(a["tarif"])
        self.server: SimServer | None = None
        if self.controller == "ki" and with_server:
            scfg = a["server"]
            history = self.plant.occupants.expected_kwh_per_week_slot(scenario.start, 4,
                                                                     a["warmwasser"].get("kaltwasser", 12))
            self.server = SimServer(load_server_config(scfg["config"]), scfg, self._forecast, history)
        self.metrics = Metrics(
            soll=float(a["haus"].get("soll", 21)), toleranz=float(a["haus"].get("komfort_toleranz_k", 0.5)),
            einspeisung_ct=float(a["tarif"].get("einspeisung_ct", 8)), holz_ct=float(a["tarif"].get("holz_ct_je_kwh", 7)),
        )
        self.current_step: dict[str, Any] | None = None  # was HA als heizung/plan/aktuell hat (retained)
        self.ha_logic = ha_logic  # False: echtes HA schaltet (Live-Betrieb "ha"), hier nur die Anlage
        self.external_plan: dict[str, Any] | None = None  # letzter heizung/plan vom echten Server
        self.history: deque[dict[str, Any]] = deque(maxlen=60 * 24 * 60 // HISTORY_EVERY_MIN)
        self.log: list[dict[str, Any]] = []  # {t, text, level}
        self._pv_fc: tuple[datetime, list[dict[str, Any]]] | None = None
        self._timed: list[tuple[datetime, str, Any]] = []  # Ende zeitlich begrenzter Ereignisse
        self._scheduled = self._schedule(scenario.ereignisse)
        self._notified = 0
        self._alerts = 0
        self._woodlog = 0
        self._last_state: dict[str, Any] | None = None
        self.listeners: list[Any] = []  # Callbacks je Schritt (Web-API, MQTT)
        self.plans: deque[dict[str, Any]] = deque(maxlen=400)  # alle KI-Pläne für den Export
        self.recorder: Any = None  # export.Recorder, wenn mit --daten aufgezeichnet wird

    @property
    def now(self) -> datetime:
        return self.plant.now

    @property
    def finished(self) -> bool:
        return self.now >= self.end

    # ------------------------------------------------------------------ Prognosen
    def _forecast(self, now: datetime, hours: int) -> list:
        return self.plant.weather.forecast(now, hours)

    def pv_forecast(self, now: datetime) -> list[dict[str, Any]]:
        """Stündliche PV-Prognose (wie Solcast detailedForecast im HA-Paket), stündlich neu."""
        hour = now.replace(minute=0, second=0, microsecond=0)
        if self._pv_fc is None or self._pv_fc[0] != hour:
            pts = [{"t": t.astimezone(self.tz).isoformat(), "kw": round(pv_kw_from_ghi(g, temp, self.anlage["strom"]), 2)}
                   for t, temp, g in self._forecast(hour, 48)]
            self._pv_fc = (hour, pts)
        return self._pv_fc[1]

    # ------------------------------------------------------------------ Ereignisse
    def _schedule(self, items: list[dict[str, Any]]) -> list[tuple[datetime, dict[str, Any]]]:
        out = []
        for e in items:
            if "zeit" in e:
                t = datetime.fromisoformat(str(e["zeit"]))
                t = t.replace(tzinfo=self.tz) if t.tzinfo is None else t
            else:
                h, m = (int(x) for x in str(e.get("uhrzeit", "00:00")).split(":"))
                t = self.start.replace(hour=0, minute=0) + timedelta(days=int(e.get("tag", 0)), hours=h, minutes=m)
            out.append((t, e))
        return sorted(out, key=lambda x: x[0])

    def event(self, e: dict[str, Any], label: str | None = None) -> str:
        """Eingriff jetzt ausführen (Szenario oder Web-API). Liefert eine Beschreibung."""
        now = self.now
        typ = e.get("type") or e.get("typ")
        dur = timedelta(minutes=float(e.get("dauer_min", 60)))
        if typ == "dusche":
            mins = float(e.get("dauer_min", 8))
            self.plant.occupants.extra.append(Draw(now, mins, float(e.get("l_min", 8)), float(e.get("temp", 40)), "dusche"))
            msg = f"Dusche {mins:.0f} min"
        elif typ == "holz_anheizen":
            self.plant.wood.light(now)
            msg = "Holzofen angeheizt"
        elif typ == "sensorfehler":
            sensor = str(e.get("sensor", "puffer1_oben"))
            self.plant.faults[sensor] = e.get("wert")
            self._timed.append((now + dur, "sensor", sensor))
            msg = f"Sensorfehler {sensor} für {dur}"
        elif typ == "server_aus":
            if self.server:
                self.server.offline_until = now + dur
            msg = f"KI-Server aus für {dur}"
        elif typ == "aussentemperatur":
            self.plant.t_offset = float(e.get("offset_k", -8))
            self._timed.append((now + timedelta(hours=float(e.get("dauer_h", 24))), "offset", None))
            msg = f"Außentemperatur {self.plant.t_offset:+.1f} K (nicht in der Prognose)"
        elif typ == "fenster_offen":
            idx = self._circuit_index(e.get("circuit", 0))
            ua = float(e.get("ua_kw_k", 0.15))
            self.plant.house.circuits[idx].extra_ua += ua
            self._timed.append((now + timedelta(minutes=float(e.get("dauer_min", 30))), "fenster", (idx, ua)))
            msg = f"Fenster offen in {self.plant.house.circuits[idx].name}"
        elif typ == "thermostat":
            idx = self._circuit_index(e.get("circuit", 0))
            self.plant.act.raum_soll[idx] = float(e.get("soll", 24))
            self._timed.append((now + timedelta(minutes=float(e.get("dauer_min", 120))), "thermostat", idx))
            msg = f"Thermostat {self.plant.house.circuits[idx].name} auf {self.plant.act.raum_soll[idx]:.1f} °C"
        else:
            raise ValueError(f"Unbekanntes Ereignis {typ!r} (bekannt: {', '.join(EVENT_TYPES)})")
        self._log(label or msg, "info")
        return msg

    def set_household(self, on: bool) -> None:
        """Haushalt-Agent ein- oder ausschalten (aus: fester Wochenplan der Bewohner)."""
        on = bool(on)
        if on == self.household_enabled:
            return
        self.household_enabled = on
        self.plant.occupants = self.household if on else self.static_occupants
        self._log(f"Haushalt-Agent {'eingeschaltet' if on else 'ausgeschaltet'}", "info")

    def set_observe(self, on: bool) -> None:
        """Beobachtermodus (input_boolean.ki_heizung_schattenmodus): KI lernt, Fallback steuert."""
        if on == self.ha.schattenmodus:
            return
        self.ha.schattenmodus = on
        self._log("Beobachtermodus an: KI lernt und plant, die Regel steuert" if on
                  else "Beobachtermodus aus: KI steuert")

    def _household_tick(self) -> None:
        now = self.now
        nxt = now + timedelta(seconds=self.dt_s)
        hh = self.household
        for text in hh.starting(now, nxt):
            self._log(f"Haushalt: {text}", "info")
        for act in hh.actions(now, nxt):
            if act.needs_home and hh.persons_home(now) == 0:
                continue
            e = dict(act.event)
            if e.get("type") == "holz_anheizen":
                cold = e.pop("nur_wenn_kalt", None)
                t_out = self.plant.weather.at(now)[0] + self.plant.t_offset
                if (cold is not None and t_out > cold) or hh.persons_home(now) == 0 or self.plant.wood.status != "Aus":
                    continue
            try:
                self.event(e, label=f"Haushalt: {act.text}")
            except ValueError:
                continue

    def _log(self, text: str, level: str = "info") -> None:
        entry = {"t": self.now.astimezone(self.tz).isoformat(), "text": text, "level": level}
        self.log.append(entry)
        if self.recorder is not None:
            self.recorder.log(entry)
        if len(self.log) > 2000:
            del self.log[:500]

    def _circuit_index(self, c: Any) -> int:
        if isinstance(c, int):
            return c
        for i, x in enumerate(self.plant.house.circuits):
            if x.name == c:
                return i
        raise ValueError(f"Unbekannter Heizkreis {c!r}")

    def set_param(self, path: str, value: Any) -> None:
        """Anlagenparameter zur Laufzeit ändern, z. B. ``waermepumpe.guetegrad``."""
        if not re.fullmatch(r"[a-z_]+(\.[a-z0-9_]+)+", path):
            raise ValueError(f"Ungültiger Parameterpfad {path!r}")
        node: Any = self.anlage
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[int(p)] if isinstance(node, list) else node[p]
        key: Any = int(parts[-1]) if isinstance(node, list) else parts[-1]
        old = node[key]
        if isinstance(old, (dict, list)):
            raise ValueError("Nur einzelne Werte sind änderbar")
        node[key] = type(old)(value) if old is not None and not isinstance(old, bool) else value
        self._log(f"Parameter {path} = {node[key]}", "info")

    def _expire(self) -> None:
        now = self.now
        keep = []
        for t, kind, arg in self._timed:
            if now < t:
                keep.append((t, kind, arg))
                continue
            if kind == "sensor":
                self.plant.faults.pop(arg, None)
            elif kind == "offset":
                self.plant.t_offset = 0.0
            elif kind == "fenster":
                idx, ua = arg
                c = self.plant.house.circuits[idx]
                c.extra_ua = max(0.0, c.extra_ua - ua)
            elif kind == "thermostat":
                self.plant.act.raum_soll[arg] = float(self.anlage["haus"].get("soll", 21.0))
        self._timed = keep
        while self._scheduled and self._scheduled[0][0] <= now:
            _, e = self._scheduled.pop(0)
            self.event(e)

    # ------------------------------------------------------------------ Schritt
    def step(self) -> None:
        now = self.now
        self._expire()
        if self.household_enabled:
            self._household_tick()
        p = self.plant
        sensors = p.sensors()
        wp_running = p.hp.running
        if self.server and self.server.online(now):
            self.current_step = self.server.current(now)
        wood_before = p.wood.status
        if self.ha_logic:
            self.ha.tick(now, sensors, p.act, self.current_step, p.wood.status, wp_running,
                         wp_running and p.hp.mode == "warmwasser")
        else:
            self.ha.modus = "extern"
        for text in self.ha.events:
            self._log(text.split(" ", 2)[-1], "warn")
        self.ha.events.clear()
        if self.server:
            for text in self.server.alerts[self._alerts:]:
                self._log(text.split(" ", 2)[-1], "error")
            self._alerts = len(self.server.alerts)
        for text in p.wood.log[self._woodlog:]:
            self._log(text.split(" ", 2)[-1], "info")
        self._woodlog = len(p.wood.log)
        r = p.step(self.dt_s)
        price = self.tariff.price_at(now)
        self.metrics.add(now, self.dt_s, r, p, price, self.ha.modus)
        # Mensch drückt "Ich heize gleich an", sobald er den Ofen vorbereitet
        if wood_before == "Aus" and p.wood.status == "Vorbereitung" and not self.ha.ich_heize_an:
            self.ha.ich_heize_an, self.ha.ich_heize_an_seit = True, p.now
        state = self.ha.state_message(
            p.now, p.sensors(), p.act, p.wood.status, p.hp.running, r.pv_kw * 1000, r.house_kw * 1000,
            r.wp.p_el_kw if r.wp else 0.0, p.battery.soc_pct, self.pv_forecast(p.now),
        )
        self._last_state = state
        if self.server:
            self.server.observe(state)
            new_plan = self.server.maybe_plan(p.now)
            if new_plan is not None:
                self.record_plan(new_plan)
                self._handle_notifications()
        minute = int((p.now - self.start).total_seconds() // 60)
        if minute % HISTORY_EVERY_MIN == 0:
            rec = self.history_record()
            self.history.append(rec)
            if self.recorder is not None:
                self.recorder.history(rec)
                self.recorder.tick(self)
        for cb in list(self.listeners):
            cb(self)

    def _handle_notifications(self, external: list[dict[str, Any]] | None = None) -> None:
        if external is not None:
            notes = external
        else:
            assert self.server is not None
            notes = self.server.notifications[self._notified:]
            self._notified = len(self.server.notifications)
        for n in notes:
            if n.get("kind") != "ofen_anheizen":
                continue
            deadline = datetime.fromisoformat(n["deadline"]) if n.get("deadline") else None
            self.plant.wood.notify(self.now, deadline, self.plant.occupants.persons_home(self.now), len(self.log))
            self._log(f"KI: {n['message']}", "info")

    def record_plan(self, plan: dict[str, Any]) -> None:
        """Fahrplan merken (Export); im Live-Betrieb vom echten Server per MQTT."""
        self.plans.append(plan)
        if self.recorder is not None:
            self.recorder.plan(plan)

    def notify(self, note: dict[str, Any]) -> None:
        """Benachrichtigung vom echten Server (heizung/notify) im Live-Betrieb."""
        self._handle_notifications([note])

    def run(self, until: datetime | None = None, progress: Any = None) -> None:
        stop = min(until or self.end, self.end)
        while self.now < stop:
            self.step()
            if progress and int((self.now - self.start).total_seconds()) % 21600 == 0:
                progress(self)

    # ------------------------------------------------------------------ Ausgaben
    def kpi(self) -> dict[str, Any]:
        extra: dict[str, Any] = {"controller": self.controller, "szenario": self.scenario.name}
        if self.server:
            s = self.server.solve_s
            extra["planungen"] = len(s)
            extra["rechenzeit_s_mittel"] = round(sum(s) / len(s), 2) if s else None
            extra["planfehler"] = len(self.server.alerts)
            extra["ofen_nachrichten"] = len(self.server.notifications)
            extra["erkannte_zapfungen"] = len(self.server.detected)
        extra["holz_abbraende"] = self.plant.wood.burns
        return self.metrics.kpi(self.now, self.plant.hp.starts, extra)

    def history_record(self) -> dict[str, Any]:
        p, r = self.plant, self.plant.last
        b = p.buffer_sensors()
        hp = r.wp
        rec: dict[str, Any] = {
            "t": p.now.astimezone(self.tz).isoformat(),
            "outdoor": round(r.t_out, 2), "solar_wm2": round(r.ghi, 1),
            "buffer_top": round(b[0][0], 2), "buffer_mid": round(b[1][1], 2), "buffer_bottom": round(b[2][2], 2),
            "dhw_top": round(float(p.dhw.temps[p.cfg["warmwasser"]["fuehler_oben"]]), 2),
            "dhw_bottom": round(float(p.dhw.temps[p.cfg["warmwasser"]["fuehler_unten"]]), 2),
            "wp_p_el": round(hp.p_el_kw, 3) if hp else 0.0, "wp_p_th": round(hp.q_th_kw, 2) if hp else 0.0,
            "cop": round(hp.cop, 2) if hp else 0.0, "wp_mode": hp.mode if hp else "aus",
            "wp_units": hp.units_on if hp else 0, "wp_flow_set": p.act.wp_vorlauf_soll,
            "rod_kw": r.rod_kw, "wood_p_th": round(r.wood_kw, 2), "heating_kw": round(r.heating_kw, 2),
            "dhw_draw_kw": round(r.dhw_draw_kw, 2), "pv_kw": round(r.pv_kw, 2), "house_kw": round(r.house_kw, 2),
            "battery_soc": round(p.battery.soc_pct, 1), "battery_kw": round(r.battery_kw, 2),
            "grid_kw": round(r.grid_import_kw - r.grid_export_kw, 2), "price_ct": self.tariff.price_at(p.now),
            "mode": self.ha.modus,
        }
        for i, tank in enumerate(b, start=1):
            for pos, v in zip(("o", "m", "u"), tank):
                rec[f"p{i}{pos}"] = round(v, 2)
        for i, c in enumerate(p.house.circuits, start=1):
            rec[f"room_{i}"] = round(c.t_air, 2)
            rec[f"flow_{i}"] = round(c.t_flow, 1) if c.pump_on else None
        return rec

    def history_series(self, hours: float | None = None) -> dict[str, Any]:
        """Verlauf für GET /api/history: {t: [...], series: {name: [...]}}."""
        recs = list(self.history)
        if hours:
            cut = self.now - timedelta(hours=hours)
            recs = [r for r in recs if datetime.fromisoformat(r["t"]) >= cut]
        keys = [k for k in (recs[0] if recs else {}) if k != "t"]
        return {"t": [r["t"] for r in recs], "series": {k: [r.get(k) for r in recs] for k in keys}}

    def snapshot(self) -> dict[str, Any]:
        """Zustand für Web-Oberfläche (GET /api/state, WebSocket)."""
        p, r = self.plant, self.plant.last
        hp = r.wp
        w = p.cfg["warmwasser"]
        units = []
        for i, u in enumerate(p.hp.units):
            units.append({
                "id": f"wp{i + 1}", "unit": "master" if i == 0 else "slave", "on": u.on,
                "mode": (hp.mode if hp and u.on else "aus"), "p_el": round(u.p_el_kw, 3), "p_th": round(u.q_th_kw, 2),
                "flow": round(hp.t_flow, 1) if hp and u.on else None, "ret": round(hp.t_return, 1) if hp and u.on else None,
                "cop": round(u.q_th_kw / u.p_el_kw, 2) if u.on and u.p_el_kw > 0 else None,
                "starts": u.starts,
            })
        circuits = []
        for c, sp in zip(p.house.circuits, p.act.raum_soll):
            e = c.cfg["emitter"]
            valve = 1.0
            if c.cfg.get("thermostat", "offen") == "p_regler":
                valve = min(1.0, max(0.0, (c.setpoint + 0.5 - c.t_air)))
            circuits.append({
                "id": c.name, "name": c.cfg.get("bezeichnung", c.name), "pump": c.pump_on,
                "flow": round(c.t_flow, 1), "ret": round(c.t_return, 1), "mixer": round(c.curve(r.t_out), 1),
                "p_th": round(c.q_kw, 2), "m_kg_s": round(c.m_kg_s, 3),
                "rooms": [{
                    "id": f"{c.name}_raum", "name": c.cfg.get("bezeichnung", c.name), "t": round(c.t_air, 2),
                    "t_mass": round(c.t_mass, 2), "target": sp, "valve": round(valve, 2),
                    "thermostat": c.cfg.get("thermostat", "offen"), "window_open": c.extra_ua > 0,
                    "radiators": [{"id": f"{c.name}_hf", "type": "fussboden" if e.get("exponent", 1.2) < 1.2 else "heizkoerper",
                                   "p_th": round(c.q_kw, 2), "p_nenn": e["q_nenn_kw"]}],
                }],
            })
        step = self.current_step if self.ha.plan_gueltig(self.current_step, p.now) else None
        return {
            "sim_time": p.now.astimezone(self.tz).isoformat(),
            "start": self.start.isoformat(), "end": self.end.isoformat(),
            "scenario": self.scenario.name, "scenario_id": self.scenario_id, "controller": self.controller,
            "outdoor": round(r.t_out, 2), "solar_wm2": round(r.ghi, 1),
            "buffer": [[round(v, 2) for v in tank] for tank in p.buffer_sensors()],
            "buffer_temps_nodes": [round(float(v), 2) for v in p.buffer.temps],
            "dhw": {"top": round(float(p.dhw.temps[w["fuehler_oben"]]), 2),
                    "bottom": round(float(p.dhw.temps[w["fuehler_unten"]]), 2),
                    "nodes": [round(float(v), 2) for v in p.dhw.temps],
                    "rod": r.rod_kw > 0, "rod_kw": r.rod_kw, "draw_kw": round(r.dhw_draw_kw, 2),
                    "shower": "dusche" in r.draw_kinds, "t_delivered": r.dhw_t_delivered,
                    "wp_setpoint": p.act.wp_ww_soll},
            "heatpumps": units,
            "heatpump": {"mode": hp.mode if hp else "aus", "p_el": round(hp.p_el_kw, 3) if hp else 0.0,
                         "p_th": round(hp.q_th_kw, 2) if hp else 0.0, "cop": round(hp.cop, 2) if hp else None,
                         "flow_setpoint": p.act.wp_vorlauf_soll, "enable": p.act.wp_freigabe,
                         "dhw_enable": p.act.wp_warmwasser},
            "wood": {"status": p.wood.status, "p_th": round(r.wood_kw, 2), "burns": p.wood.burns,
                     "planned": p.wood.planned_light.isoformat() if p.wood.planned_light else None},
            "circuits": circuits,
            "pv": {"p": round(r.pv_kw, 2)},
            "battery": {"soc": round(p.battery.soc_pct, 1), "p": round(r.battery_kw, 2)},
            "house_kw": round(r.house_kw, 2), "base_kw": round(r.base_kw, 2),
            "grid_kw": round(r.grid_import_kw - r.grid_export_kw, 2),
            "price_ct": self.tariff.price_at(p.now), "persons_home": r.persons,
            "plan_step": step,
            "observe": self.ha.schattenmodus,
            "household": {
                "enabled": self.household_enabled,
                "persons": self.household.status(p.now) if self.household_enabled else [],
                "today": (self.household.plan(p.now.astimezone(self.tz).date()).notes
                          if self.household_enabled else []),
                "windows_open": [c.name for c in p.house.circuits if c.extra_ua > 0],
            },
            "safety": {
                "mode": "notkuehlung" if self.ha.notkuehlung_aktiv else self.ha.modus,
                "plan_valid": step is not None,
                "locks": {"holz": self.ha.holz_sperre(p.wood.status),
                          "uebertemperatur": self.ha.derived(p.sensors())["uebertemperatur"],
                          "sensoren_ok": self.ha.derived(p.sensors())["sensoren_ok"],
                          "ich_heize_an": self.ha.ich_heize_an},
                "server_online": bool(self.server and self.server.online(p.now)),
                "faults": list(p.faults),
            },
            "kpi": self.kpi(),
            "log": self.log[-30:],
        }
