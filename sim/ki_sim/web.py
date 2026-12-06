"""HTTP- und WebSocket-API für die Web-Oberfläche (sim/web), Port 8090.

Die Simulation rechnet in einem eigenen Thread (ein KI-Plan braucht Sekunden), die
API liest Schnappschüsse unter einer Sperre. Zeitraffer ``speed`` = Simulations-
sekunden je echter Sekunde; 0 = so schnell wie möglich.

Endpunkte (Details: sim/SCHNITTSTELLE.md):
GET  /api/info, /api/state, /api/history?hours=, /api/plan, /api/kpi, /api/compare, /api/export?hours=
POST /api/control, /api/event, /api/compare
WS   /api/ws   (Schnappschuss etwa zweimal je Sekunde)
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import logging
import queue
import threading
import time
from concurrent.futures import Future
from typing import Any

from aiohttp import WSMsgType, web

from .config import SZENARIO_DIR, SIM_DIR, load_scenario
from .export import Recorder, export_sim
from .sim import Simulation

_LOGGER = logging.getLogger("ki_sim.web")
WEB_DIR = SIM_DIR / "web"
SPEEDS = [1, 10, 60, 360, 3600, 0]

PARAMS = [
    ("waermepumpe.guetegrad", "WP Gütegrad (COP)", "", 0.3, 0.6, 0.01),
    ("waermepumpe.hysterese_k", "WP Heiz-Hysterese", "K", 1, 10, 0.5),
    ("waermepumpe.ww_hysterese_k", "WP WW-Hysterese", "K", 1, 10, 0.5),
    ("waermepumpe.min_aus_min", "WP Wiederanlaufsperre", "min", 0, 30, 1),
    ("haus.heizkreise.0.ua_kw_k", "HK1 Wärmeverlust UA", "kW/K", 0.05, 0.5, 0.01),
    ("haus.heizkreise.1.ua_kw_k", "HK2 Wärmeverlust UA", "kW/K", 0.05, 0.5, 0.01),
    ("haus.heizkreise.2.ua_kw_k", "HK3 Wärmeverlust UA", "kW/K", 0.05, 0.5, 0.01),
    ("warmwasser.wendel_ua_kw_k", "WW-Wendel UA", "kW/K", 0.5, 5, 0.1),
    ("bewohner.dusche_l_min", "Duschbrause", "l/min", 4, 15, 0.5),
    ("bewohner.dusche_wahrscheinlichkeit", "Duschwahrscheinlichkeit", "", 0, 1, 0.05),
    ("strom.grundlast_kw", "Grundlast Haus", "kW", 0.1, 2, 0.05),
    ("holz.reaktion_wahrscheinlichkeit", "Mensch reagiert auf Ofen-Nachricht", "", 0, 1, 0.05),
    ("ha.wp_vorlauf_max", "HA: WP Vorlauf max.", "°C", 35, 65, 1),
]


def _get_path(d: Any, path: str) -> Any:
    for p in path.split("."):
        d = d[int(p)] if isinstance(d, list) else d[p]
    return d


class SimRunner:
    """Hält eine Simulation und lässt sie im Hintergrund-Thread laufen.

    Nur der Simulations-Thread fasst die Simulation an. Die API liest einen
    zwischengespeicherten Schnappschuss und schickt alles andere als Auftrag
    (``call``) an den Thread, der ihn zwischen zwei Simulationsschritten ausführt.
    """

    def __init__(self, scenario: str | None = None, controller: str | None = None, speed: float = 60,
                 factory: Any = None, data_dir: str | Path | None = None,
                 server_data_dir: str | Path | None = None) -> None:
        self.lock = threading.RLock()
        self.data_dir = Path(data_dir) if data_dir else None
        self.server_data_dir = Path(server_data_dir) if server_data_dir else None
        self.scenario_name = scenario or "winterwoche"
        self.factory = factory or (lambda name, ctl: Simulation(load_scenario(name), ctl, scenario_id=name))
        self.sim = self._attach(self.factory(self.scenario_name, controller))
        self.live = factory is not None  # Live-Betrieb: Echtzeit, kein Szenario-/Tempowechsel
        self.running = False
        self.speed = speed
        self.compare: dict[str, Any] = {"status": "none", "progress": 0.0}
        self._calls: queue.Queue[tuple[Any, Future]] = queue.Queue()
        self._snap: dict[str, Any] = self.sim.snapshot()
        self._snap_at = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="sim", daemon=True)
        self._thread.start()

    def _attach(self, sim: Simulation) -> Simulation:
        if self.data_dir is not None:
            sim.recorder = Recorder(self.data_dir, sim)
            _LOGGER.info("Aufzeichnung nach %s", sim.recorder.dir)
        return sim

    def call(self, fn: Any) -> Future:
        """fn(runner) im Simulations-Thread ausführen."""
        fut: Future = Future()
        self._calls.put((fn, fut))
        return fut

    def _drain(self) -> bool:
        did = False
        while True:
            try:
                fn, fut = self._calls.get_nowait()
            except queue.Empty:
                return did
            did = True
            try:
                fut.set_result(fn(self))
            except Exception as exc:  # an den Aufrufer weiterreichen
                fut.set_exception(exc)
            self._refresh(force=True)

    def _refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._snap_at >= 0.25:
            snap = self.sim.snapshot()
            snap.update(running=self.running, speed=self.speed)
            self._snap = snap
            self._snap_at = now

    def _loop(self) -> None:
        budget = 0.0
        last = time.monotonic()
        while not self._stop.is_set():
            self._drain()
            now = time.monotonic()
            elapsed, last = now - last, now
            if not self.running:
                budget = 0.0
                time.sleep(0.02)
                continue
            if self.speed and self.speed > 0:
                budget = min(budget + elapsed * self.speed, 3600.0)
                if budget < self.sim.dt_s:
                    time.sleep(min(0.02, (self.sim.dt_s - budget) / self.speed))
                    continue
                budget -= self.sim.dt_s
            with self.lock:
                if self.sim.finished:
                    self.running = False
                    self._refresh(force=True)
                    continue
                self.sim.step()
            self._refresh()

    def stop(self) -> None:
        self._stop.set()

    def reset(self, scenario: str | None = None, controller: str | None = None) -> None:
        self.scenario_name = scenario or self.scenario_name
        listeners = self.sim.listeners
        self.sim = self._attach(self.factory(self.scenario_name, controller or self.sim.controller))
        self.sim.listeners.extend(listeners)
        self.running = self.live

    def snapshot(self) -> dict[str, Any]:
        return self._snap

    # ------------------------------------------------------------------ Vergleich
    def start_compare(self, scenario: str) -> None:
        if self.compare.get("status") == "running":
            raise ValueError("Ein Vergleich läuft bereits")
        self.compare = {"status": "running", "progress": 0.0, "scenario": scenario}

        def job() -> None:
            try:
                sc = load_scenario(scenario)
                out: dict[str, Any] = {}
                for i, ctl in enumerate(("fallback", "ki")):
                    sim = Simulation(sc, ctl)
                    total = (sim.end - sim.start).total_seconds()
                    while not sim.finished:
                        sim.step()
                        done = (sim.now - sim.start).total_seconds() / total
                        self.compare["progress"] = round((i + done) / 2, 3)
                    out[ctl] = sim.kpi()
                from .runner import difference
                self.compare = {"status": "done", "progress": 1.0, "scenario": scenario, **out,
                                "differenz": difference(out["ki"], out["fallback"])}
            except Exception as exc:  # Fehler sichtbar machen statt Thread still sterben lassen
                _LOGGER.exception("Vergleich fehlgeschlagen")
                self.compare = {"status": "error", "progress": 0.0, "scenario": scenario, "error": str(exc)}

        threading.Thread(target=job, name="vergleich", daemon=True).start()


# ---------------------------------------------------------------------- Handler
RUNNER = web.AppKey("runner", SimRunner)
SOCKETS = web.AppKey("sockets", set)
BROADCAST = web.AppKey("broadcast", asyncio.Task)


def _runner(req: web.Request) -> SimRunner:
    return req.app[RUNNER]


async def _body(req: web.Request) -> dict[str, Any]:
    try:
        b = await req.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text="JSON erwartet")
    if not isinstance(b, dict):
        raise web.HTTPBadRequest(text="JSON-Objekt erwartet")
    return b


async def _in_sim(req: web.Request, fn: Any) -> Any:
    return await asyncio.wrap_future(_runner(req).call(fn))


async def h_info(req: web.Request) -> web.Response:
    return web.json_response(await _in_sim(req, _info))


def _info(r: "SimRunner") -> dict[str, Any]:
    if True:
        sim = r.sim
        scenarios = []
        for p in sorted(SZENARIO_DIR.glob("*.yaml")):
            try:
                sc = load_scenario(p)
                scenarios.append({"id": p.stem, "name": sc.name, "description": sc.beschreibung, "tage": sc.tage,
                                  "start": sc.start.isoformat()})
            except Exception as exc:  # kaputtes Szenario nicht die ganze API blockieren lassen
                scenarios.append({"id": p.stem, "name": p.stem, "description": f"Fehler: {exc}"})
        params = []
        for path, name, unit, lo, hi, step in PARAMS:
            try:
                value = _get_path(sim.anlage, path)
            except (KeyError, IndexError, ValueError):
                continue
            params.append({"path": path, "name": name, "unit": unit, "min": lo, "max": hi, "step": step, "value": value})
        sensors = [{"id": k, "name": k.replace("_", " ")} for k in sim.plant.sensors()]
        a = sim.anlage
        info = {
            "scenarios": scenarios,
            "scenario": r.scenario_name,
            "circuits": [{"id": c.name, "name": c.cfg.get("bezeichnung", c.name)} for c in sim.plant.house.circuits],
            "sensors": sensors,
            "params": params,
            "speeds": SPEEDS,
            "timezone": a.get("zeitzone", "Europe/Berlin"),
            "events": ["holz_anheizen", "dusche", "sensorfehler", "server_aus", "aussentemperatur", "fenster_offen",
                       "thermostat"],
            "household": {"enabled": sim.household_enabled,
                          "persons": [{"name": p["name"], "role": p.get("rolle", "erwachsen")}
                                      for p in sim.household.persons]},
            "plant": {
                "buffers": a["puffer"]["anzahl"], "buffer_volume_l": a["puffer"]["volumen_l"],
                "buffer_nodes_per_tank": a["puffer"]["knoten_je_puffer"],
                "heatpumps": a["waermepumpe"]["einheiten"], "heatpump_kw": a["waermepumpe"]["nenn_kw"],
                "dhw_volume_l": a["warmwasser"]["volumen_l"], "rod_kw": a["warmwasser"]["heizstab_kw"],
                "pv_kwp": a["strom"]["pv_kwp"], "battery_kwh": a["strom"]["batterie_kwh"],
                "wood_kw": a["holz"]["nenn_kw"],
            },
        }
    return info


async def h_state(req: web.Request) -> web.Response:
    return web.json_response(_runner(req).snapshot())


async def h_history(req: web.Request) -> web.Response:
    try:
        hours = float(req.query.get("hours", 0)) or None
    except ValueError:
        raise web.HTTPBadRequest(text="hours muss eine Zahl sein")
    return web.json_response(await _in_sim(req, lambda r: r.sim.history_series(hours)))


async def h_plan(req: web.Request) -> web.Response:
    plan = await _in_sim(req, lambda r: r.sim.server.last_plan if r.sim.server else r.sim.external_plan)
    return web.json_response(plan or {})


async def h_kpi(req: web.Request) -> web.Response:
    return web.json_response(await _in_sim(req, lambda r: r.sim.kpi()))


async def h_control(req: web.Request) -> web.Response:
    b = await _body(req)

    def apply(r: SimRunner) -> dict[str, Any]:
        if r.live and ("speed" in b or "scenario" in b):
            raise ValueError("Im Live-Betrieb läuft der Simulator in Echtzeit mit festem Szenario")
        if "scenario" in b or "controller" in b or b.get("action") == "reset":
            ctl = b.get("controller")
            if ctl is not None and ctl not in ("ki", "fallback"):
                raise ValueError("controller muss 'ki' oder 'fallback' sein")
            r.reset(b.get("scenario"), ctl)
        if "speed" in b:
            sp = float(b["speed"])
            if sp < 0:
                raise ValueError("speed muss >= 0 sein")
            r.speed = sp
        for path, value in (b.get("params") or {}).items():
            r.sim.set_param(path, value)
        if "observe" in b:
            if not isinstance(b["observe"], bool):
                raise ValueError("observe muss true oder false sein")
            r.sim.set_observe(b["observe"])
        if "household" in b:
            if not isinstance(b["household"], bool):
                raise ValueError("household muss true oder false sein")
            r.sim.set_household(b["household"])
        action = b.get("action")
        if action == "start":
            r.running = True
        elif action in ("pause", "stop"):
            r.running = False
        elif action == "step":
            n = int(b.get("minutes", 1))
            for _ in range(max(1, min(n, 1440))):
                if not r.sim.finished:
                    r.sim.step()
        elif action not in (None, "reset"):
            raise ValueError(f"Unbekannte action {action!r}")
        r._refresh(force=True)
        return r.snapshot()

    try:
        return web.json_response(await _in_sim(req, apply))
    except (ValueError, KeyError, IndexError, TypeError, FileNotFoundError) as exc:
        raise web.HTTPBadRequest(text=str(exc))


async def h_event(req: web.Request) -> web.Response:
    b = await _body(req)
    try:
        msg = await _in_sim(req, lambda r: r.sim.event(b))
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise web.HTTPBadRequest(text=str(exc))
    return web.json_response({"ok": True, "message": msg})


async def h_export(req: web.Request) -> web.Response:
    """ZIP mit Verlauf (CSV/JSONL), Plänen, Protokoll, Kennzahlen, Anlage; ?hours=48 begrenzt."""
    try:
        hours = float(req.query.get("hours", 0)) or None
    except ValueError:
        raise web.HTTPBadRequest(text="hours muss eine Zahl sein")
    with_server = req.query.get("server", "1") != "0"
    r = _runner(req)
    data = await _in_sim(req, lambda r: export_sim(r.sim, hours, r.server_data_dir if with_server else None))
    name = f"ki-sim_{r.sim.scenario_id}_{r.sim.controller}_{r.sim.now:%Y%m%d-%H%M}.zip"
    return web.Response(body=data, content_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})


async def h_compare_get(req: web.Request) -> web.Response:
    return web.json_response(_runner(req).compare)


async def h_compare_post(req: web.Request) -> web.Response:
    r = _runner(req)
    b = await _body(req)
    try:
        r.start_compare(str(b.get("scenario") or r.scenario_name))
    except ValueError as exc:
        raise web.HTTPConflict(text=str(exc))
    return web.json_response(r.compare)


async def h_ws(req: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(req)
    req.app[SOCKETS].add(ws)
    try:
        await ws.send_json(_runner(req).snapshot())
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
    finally:
        req.app[SOCKETS].discard(ws)
    return ws


async def h_index(req: web.Request) -> web.StreamResponse:
    index = WEB_DIR / "index.html"
    if not index.exists():
        return web.Response(text="Web-Oberfläche fehlt (sim/web/index.html). Die API läuft unter /api/.",
                            content_type="text/plain")
    return web.FileResponse(index)


async def h_options(req: web.Request) -> web.Response:
    return web.Response()


@web.middleware
async def cors(req: web.Request, handler: Any) -> web.StreamResponse:
    if req.method == "OPTIONS":
        resp: web.StreamResponse = web.Response()
    else:
        resp = await handler(req)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


async def _broadcast(app: web.Application) -> None:
    while True:
        await asyncio.sleep(0.5)
        socks = list(app[SOCKETS])
        if not socks:
            continue
        data = json.dumps(app[RUNNER].snapshot())
        for ws in socks:
            try:
                await ws.send_str(data)
            except (ConnectionError, RuntimeError):
                app[SOCKETS].discard(ws)


def make_app(runner: SimRunner) -> web.Application:
    app = web.Application(middlewares=[cors])
    app[RUNNER] = runner
    app[SOCKETS] = set()
    app.router.add_get("/api/info", h_info)
    app.router.add_get("/api/state", h_state)
    app.router.add_get("/api/history", h_history)
    app.router.add_get("/api/plan", h_plan)
    app.router.add_get("/api/kpi", h_kpi)
    app.router.add_get("/api/compare", h_compare_get)
    app.router.add_get("/api/export", h_export)
    app.router.add_post("/api/control", h_control)
    app.router.add_post("/api/event", h_event)
    app.router.add_post("/api/compare", h_compare_post)
    app.router.add_get("/api/ws", h_ws)
    app.router.add_route("OPTIONS", "/api/{tail:.*}", h_options)
    app.router.add_get("/", h_index)
    if WEB_DIR.exists():
        app.router.add_static("/", WEB_DIR, show_index=False)

    async def on_start(a: web.Application) -> None:
        a[BROADCAST] = asyncio.create_task(_broadcast(a))

    async def on_cleanup(a: web.Application) -> None:
        a[BROADCAST].cancel()
        a[RUNNER].stop()

    app.on_startup.append(on_start)
    app.on_cleanup.append(on_cleanup)
    return app


def serve(host: str = "0.0.0.0", port: int = 8090, scenario: str | None = None, controller: str | None = None,
          speed: float = 60, runner: SimRunner | None = None, data_dir: str | None = None,
          server_data_dir: str | None = None) -> None:
    runner = runner or SimRunner(scenario, controller, speed, data_dir=data_dir, server_data_dir=server_data_dir)
    _LOGGER.info("Simulator-API auf http://%s:%d/ (Szenario %s)", host, port, runner.scenario_name)
    web.run_app(make_app(runner), host=host, port=port, print=None)


