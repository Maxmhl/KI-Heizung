"""Attrappe der Simulator-API zum Testen der Web-Oberfläche ohne echten Simulator.

Start:  python sim/web/dev/mock_server.py   → http://localhost:8090
Die Werte sind grob plausibel, aber KEINE Physik. Formate wie in sim/SCHNITTSTELLE.md.
"""
from __future__ import annotations

import asyncio
import json
import math
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import WSMsgType, web

WEB = Path(__file__).resolve().parents[1]
TZ = timezone(timedelta(hours=1))
STEP = timedelta(minutes=1)

SCENARIOS = [
    {"id": "kaeltewelle", "name": "Kältewelle Januar", "description": "−12 °C nachts, wenig Sonne"},
    {"id": "uebergang", "name": "Übergangszeit mit PV", "description": "5–15 °C, viel PV mittags"},
    {"id": "sommer", "name": "Sommer (nur Warmwasser)", "description": "Heizkreise aus"},
]
CIRCUITS = [
    {"id": 1, "name": "HK 1 Erdgeschoss", "type": "Fußboden"},
    {"id": 2, "name": "HK 2 Obergeschoss", "type": "Heizkörper"},
    {"id": 3, "name": "HK 3 Bad/Anbau", "type": "Heizkörper"},
]
SENSORS = [{"id": f"puffer{i}_{p}", "name": f"Puffer {i} {p}"} for i in (1, 2, 3) for p in ("oben", "mitte", "unten")]
SENSORS += [{"id": "warmwasser_oben", "name": "Warmwasser oben"}, {"id": "warmwasser_unten", "name": "Warmwasser unten"},
            {"id": "aussentemperatur", "name": "Außenfühler"}]
PARAMS = [
    {"path": "waermepumpe.guetegrad", "name": "WP Gütegrad", "unit": "", "min": 0.3, "max": 0.6, "step": 0.01, "value": 0.45},
    {"path": "gebaeude.ua_w_k", "name": "Gebäude UA", "unit": "W/K", "min": 100, "max": 800, "step": 10, "value": 380},
    {"path": "warmwasser.dusche_l", "name": "Liter je Dusche", "unit": "l", "min": 20, "max": 120, "step": 5, "value": 45},
]


class Sim:
    def __init__(self) -> None:
        self.reset("kaeltewelle")

    def reset(self, scenario: str) -> None:
        self.scenario = scenario
        self.t = datetime(2027, 1, 11, 0, 0, tzinfo=TZ)
        self.running = False
        self.speed = 60
        self.controller = "ki"
        self.buffer = [[60.0, 55.0, 50.0], [48.0, 44.0, 40.0], [38.0, 35.0, 32.0]]
        self.dhw = [51.0, 38.0]
        self.rooms = [21.0, 20.5, 22.0]
        self.kpi = dict(strom_kwh=0.0, waerme_kwh=0.0, kosten_eur=0.0, wp_starts=0, netz_kwh=0.0, pv_eigen_kwh=0.0,
                        einspeisung_kwh=0.0, heizstab_kwh=0.0, holz_kwh=0.0, komfort_raum_kh=0.0, komfort_ww_min=0.0,
                        kalte_duschen=0, legionellen_ok=True)
        self.hp_on = [False, False]
        self.events: list[dict] = []
        self.wood_until: datetime | None = None
        self.shower_until: datetime | None = None
        self.offset = (0.0, self.t)
        self.history: list[dict] = []
        self.compare = {"status": "none"}

    # grobe Fantasie-Dynamik
    def step(self) -> None:
        h = self.t.hour + self.t.minute / 60
        base = {"kaeltewelle": -8, "uebergang": 9, "sommer": 22}[self.scenario]
        outdoor = base + 4 * math.sin((h - 9) / 24 * 2 * math.pi) + (self.offset[0] if self.t < self.offset[1] else 0)
        cheap = 2 <= h < 6 or 12 <= h < 16
        price = 18 if cheap else 24
        top = self.buffer[0][0]
        want = [cheap and top < 70 or top < 45, cheap and top < 60 and outdoor < 0]
        for i, w in enumerate(want):
            if w and not self.hp_on[i]:
                self.kpi["wp_starts"] += 1
            self.hp_on[i] = w and self.controller in ("ki", "fallback")
        p_th = sum(14.5 if on else 0 for on in self.hp_on)
        cop = max(2.0, 4.5 - (top - outdoor) * 0.035)
        p_el = p_th / cop if p_th else 0
        wood = 25.0 if self.wood_until and self.t < self.wood_until else 0.0
        demand = max(0.0, (20.5 - outdoor) * 0.38) if self.scenario != "sommer" else 0
        dt_h = STEP.total_seconds() / 3600
        dE = (p_th + wood - demand) * dt_h
        k = dE / (3000 * 4.186 / 3600)
        self.buffer = [[min(90, max(20, t + k * (1.3 - 0.15 * (i * 3 + j)))) for j, t in enumerate(row)] for i, row in enumerate(self.buffer)]
        shower = bool(self.shower_until and self.t < self.shower_until) or (h in (7.0, 19.5))
        if shower and not (self.shower_until and self.t < self.shower_until):
            self.shower_until = self.t + timedelta(minutes=10)
        draw = 18.0 if shower else 0.0
        self.dhw[1] = max(12, self.dhw[1] - (0.9 if shower else 0.01))
        self.dhw[0] = max(30, self.dhw[0] - (0.15 if shower else 0.005))
        if self.dhw[0] < 46 and not shower:
            self.dhw = [self.dhw[0] + 0.3, self.dhw[1] + 0.4]
        for i in range(3):
            self.rooms[i] += ((p_th + wood) / 30 - 0.4) * 0.01 + random.uniform(-0.01, 0.01)
            self.rooms[i] = min(24, max(15, self.rooms[i]))
        pv = max(0.0, 18 * math.sin((h - 8) / 8 * math.pi)) * (0.2 if self.scenario == "kaeltewelle" else 1)
        house = 0.6 + p_el
        grid = max(0, house - pv)
        self.kpi["strom_kwh"] += p_el * dt_h
        self.kpi["waerme_kwh"] += p_th * dt_h
        self.kpi["netz_kwh"] += grid * dt_h
        self.kpi["kosten_eur"] += grid * dt_h * price / 100
        self.kpi["pv_eigen_kwh"] += min(p_el, pv) * dt_h
        self.kpi["einspeisung_kwh"] += max(0, pv - house) * dt_h
        self.kpi["holz_kwh"] += wood * dt_h
        self.kpi["scop"] = self.kpi["waerme_kwh"] / self.kpi["strom_kwh"] if self.kpi["strom_kwh"] else None
        self.snap = {
            "sim_time": self.t.isoformat(), "speed": self.speed, "running": self.running, "scenario": self.scenario,
            "controller": self.controller, "outdoor": round(outdoor, 1), "persons_home": 3,
            "buffer": [[round(x, 1) for x in r] for r in self.buffer],
            "buffer_temps_nodes": [round(self.buffer[i][min(2, j // 2)] - (j % 2) * 0.8, 1) for i in range(3) for j in range(6)],
            "dhw": {"top": round(self.dhw[0], 1), "bottom": round(self.dhw[1], 1), "rod": False, "draw_kw": draw, "shower": shower},
            "heatpumps": [{"id": i + 1, "unit": u, "on": on, "mode": "puffer", "p_el": round(p_el / max(1, sum(self.hp_on)) if on else 0, 2),
                           "p_th": 14.5 if on else 0, "flow": round(top + 4, 1) if on else None, "ret": round(self.buffer[2][2], 1) if on else None,
                           "cop": round(cop, 2) if on else None} for i, (u, on) in enumerate(zip(("master", "slave"), self.hp_on))],
            "wood": {"status": "Heizen" if wood else "Aus", "p_th": wood},
            "circuits": [{"id": c["id"], "name": c["name"], "pump": self.scenario != "sommer", "flow": round(30 + max(0, 20 - outdoor) * (0.5 + 0.3 * i), 1),
                          "ret": round(27 + max(0, 20 - outdoor) * 0.35, 1), "mixer": round(30 + max(0, 20 - outdoor) * (0.5 + 0.3 * i), 1),
                          "rooms": [{"id": f"raum{c['id']}", "name": c["name"].split(" ", 2)[-1], "t": round(self.rooms[i], 2), "target": 21.0 + (1 if i == 2 else 0),
                                     "valve": 0.6, "radiators": [{"id": f"hf{c['id']}", "type": c["type"], "p_th": round(demand / 3, 2)}]}]}
                         for i, c in enumerate(CIRCUITS)],
            "pv": {"p": round(pv, 2)}, "battery": {"soc": 47, "p": 0.0}, "house_kw": round(house, 2), "grid_kw": round(grid, 2),
            "price_ct": price,
            "plan_step": {"wp_enable": any(self.hp_on), "wp_mode": "puffer", "wp_power_kw": p_th, "wp_flow_setpoint": 55, "buffer_target": 62,
                          "dhw_wp_target": 52, "heater_rod": False, "valid_until": (self.t + timedelta(minutes=20)).isoformat()}
            if self.controller == "ki" else None,
            "safety": {"mode": self.controller, "plan_valid": self.controller == "ki", "locks": ["holz"] if wood else []},
            "kpi": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in self.kpi.items()},
        }
        if self.t.minute % 5 == 0:
            self.history.append(self.snap)
        self.t += STEP

    def plan(self) -> dict:
        start = self.t.replace(minute=self.t.minute // 15 * 15, second=0)
        steps = []
        for i in range(192):
            st = start + timedelta(minutes=15 * i)
            h = st.hour
            cheap = 2 <= h < 6 or 12 <= h < 16
            steps.append({"start": st.isoformat(), "wp_enable": cheap, "wp_mode": "puffer", "wp_power_kw": 29.0 if cheap else 0.0,
                          "buffer_target": 72 if cheap else 55, "price_ct": 18 if cheap else 24})
        return {"version": 2, "created": self.t.isoformat(), "steps": steps, "reasons": ["Attrappe"]}


SIM = Sim()
CLIENTS: set[web.WebSocketResponse] = set()


def series_of(snaps: list[dict]) -> dict:
    def g(s, *path):
        for p in path:
            s = s[p] if s is not None else None
        return s
    keys = {
        "outdoor": lambda s: s["outdoor"], "buffer_top": lambda s: g(s, "buffer", 0, 0), "buffer_mid": lambda s: g(s, "buffer", 1, 1),
        "buffer_bottom": lambda s: g(s, "buffer", 2, 2), "dhw_top": lambda s: g(s, "dhw", "top"), "dhw_bottom": lambda s: g(s, "dhw", "bottom"),
        "wp_p_el": lambda s: sum(h["p_el"] for h in s["heatpumps"]), "wp_p_th": lambda s: sum(h["p_th"] for h in s["heatpumps"]),
        "wood_p_th": lambda s: g(s, "wood", "p_th"), "pv_kw": lambda s: g(s, "pv", "p"), "house_kw": lambda s: s["house_kw"],
        "grid_kw": lambda s: s["grid_kw"], "battery_soc": lambda s: g(s, "battery", "soc"), "price_ct": lambda s: s["price_ct"],
        **{f"room_{i + 1}": (lambda s, i=i: g(s, "circuits", i, "rooms", 0, "t")) for i in range(3)},
        **{f"flow_{i + 1}": (lambda s, i=i: g(s, "circuits", i, "flow")) for i in range(3)},
    }
    return {"t": [s["sim_time"] for s in snaps], "series": {k: [f(s) for s in snaps] for k, f in keys.items()}}


async def ticker(app: web.Application) -> None:
    last_push = 0.0
    while True:
        await asyncio.sleep(0.05)
        if SIM.running:
            n = max(1, int(SIM.speed * 0.05 / 60)) if SIM.speed else 50
            if SIM.speed and SIM.speed < 1200:
                app["acc"] = app.get("acc", 0.0) + SIM.speed * 0.05 / 60
                n, app["acc"] = int(app["acc"]), app["acc"] - int(app["acc"])
            for _ in range(n):
                SIM.step()
        loop = asyncio.get_running_loop().time()
        if loop - last_push >= 0.5:
            last_push = loop
            data = json.dumps(SIM.snap)
            for ws in list(CLIENTS):
                try:
                    await ws.send_str(data)
                except ConnectionResetError:
                    CLIENTS.discard(ws)


async def compare_job(scenario: str) -> None:
    for p in range(0, 101, 10):
        SIM.compare = {"status": "running", "progress": p / 100, "scenario": scenario}
        await asyncio.sleep(0.5)
    ki = dict(strom_kwh=412.0, kosten_eur=86.1, scop=3.52, wp_starts=19, komfort_raum_kh=0.4, netz_kwh=380.0)
    fb = dict(strom_kwh=468.0, kosten_eur=109.4, scop=3.18, wp_starts=41, komfort_raum_kh=1.1, netz_kwh=455.0)
    SIM.compare = {"status": "done", "scenario": scenario, "ki": ki, "fallback": fb}


async def h_info(_):
    return web.json_response({"scenarios": SCENARIOS, "circuits": CIRCUITS, "sensors": SENSORS, "params": PARAMS,
                              "speeds": [1, 10, 60, 360, 3600, 0], "timezone": "Europe/Berlin", "plant": {"buffers": 3, "heatpumps": 2}})


async def h_state(_):
    return web.json_response(SIM.snap)


async def h_history(req):
    hours = float(req.query.get("hours", 48))
    cut = (SIM.t - timedelta(hours=hours)).isoformat()
    return web.json_response(series_of([s for s in SIM.history if s["sim_time"] >= cut]))


async def h_plan(_):
    return web.json_response(SIM.plan() if SIM.controller == "ki" else {})


async def h_kpi(_):
    return web.json_response(SIM.snap["kpi"])


async def h_control(req):
    body = await req.json()
    action = body.get("action")
    if action == "start":
        SIM.running = True
    elif action in ("pause", "stop"):
        SIM.running = False
    elif action == "reset":
        SIM.reset(SIM.scenario)
        SIM.step()
    elif action == "step":
        for _ in range(15):
            SIM.step()
    if "speed" in body:
        SIM.speed = body["speed"]
    if "controller" in body:
        SIM.controller = body["controller"]
    if "scenario" in body and body["scenario"] != SIM.scenario:
        SIM.reset(body["scenario"])
        SIM.step()
    SIM.snap.update(running=SIM.running, speed=SIM.speed, controller=SIM.controller)
    return web.json_response(SIM.snap)


async def h_event(req):
    ev = await req.json()
    if ev.get("type") == "holz_anheizen":
        SIM.wood_until = SIM.t + timedelta(hours=4)
    elif ev.get("type") == "dusche":
        SIM.shower_until = SIM.t + timedelta(minutes=10)
    elif ev.get("type") == "aussentemperatur":
        SIM.offset = (float(ev.get("offset_k", 0)), SIM.t + timedelta(hours=float(ev.get("dauer_h", 1))))
    elif ev.get("type") not in ("server_aus", "sensorfehler", "fenster_offen"):
        return web.json_response({"error": "unbekannter Eingriff"}, status=400)
    return web.json_response({"ok": True})


async def h_compare_get(_):
    return web.json_response(SIM.compare)


async def h_compare_post(req):
    body = await req.json()
    asyncio.create_task(compare_job(body.get("scenario", SIM.scenario)))
    return web.json_response({"ok": True})


async def h_ws(req):
    ws = web.WebSocketResponse()
    await ws.prepare(req)
    CLIENTS.add(ws)
    async for msg in ws:
        if msg.type == WSMsgType.ERROR:
            break
    CLIENTS.discard(ws)
    return ws


async def h_index(_):
    return web.FileResponse(WEB / "index.html")


def make_app() -> web.Application:
    for _ in range(24 * 60):  # einen Tag Vorlauf, damit der Verlauf nicht leer ist
        SIM.step()
    app = web.Application()
    app.router.add_get("/api/info", h_info)
    app.router.add_get("/api/state", h_state)
    app.router.add_get("/api/history", h_history)
    app.router.add_get("/api/plan", h_plan)
    app.router.add_get("/api/kpi", h_kpi)
    app.router.add_post("/api/control", h_control)
    app.router.add_post("/api/event", h_event)
    app.router.add_get("/api/compare", h_compare_get)
    app.router.add_post("/api/compare", h_compare_post)
    app.router.add_get("/api/ws", h_ws)
    app.router.add_get("/", h_index)
    app.router.add_static("/", WEB)

    async def start_ticker(a):
        a["ticker"] = asyncio.create_task(ticker(a))

    app.on_startup.append(start_ticker)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), port=8090)
