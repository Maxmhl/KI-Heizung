import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from ki_sim.web import SimRunner, make_app


def test_api_roundtrip():
    async def run():
        runner = SimRunner("schnelltest", "fallback", speed=0)
        async with TestClient(TestServer(make_app(runner))) as c:
            info = await (await c.get("/api/info")).json()
            assert {"scenarios", "circuits", "sensors", "params", "speeds", "timezone"} <= set(info)
            r = await c.post("/api/control", json={"action": "start"})
            assert r.status == 200
            t0 = time.monotonic()
            while runner.sim.now < runner.sim.start.replace(hour=2) and time.monotonic() - t0 < 20:
                await asyncio.sleep(0.1)
            st = await (await c.get("/api/state")).json()
            assert st["running"] and len(st["buffer"]) == 3 and st["circuits"][0]["rooms"]
            h = await (await c.get("/api/history?hours=1")).json()
            assert "buffer_top" in h["series"] and len(h["t"]) == len(h["series"]["outdoor"])
            assert (await c.post("/api/event", json={"type": "dusche"})).status == 200
            assert (await c.post("/api/event", json={"type": "gibtsnicht"})).status == 400
            r = await c.post("/api/control", json={"params": {"waermepumpe.guetegrad": 0.5}})
            assert r.status == 200 and runner.sim.anlage["waermepumpe"]["guetegrad"] == 0.5
            r = await c.post("/api/control", json={"action": "reset", "controller": "fallback"})
            assert (await r.json())["running"] is False
        runner.stop()

    asyncio.run(run())


def test_export_zip_and_recording(tmp_path):
    import io
    import zipfile

    from ki_sim.export import export_dir, latest_run

    async def run():
        runner = SimRunner("schnelltest", "fallback", speed=0, data_dir=tmp_path)
        async with TestClient(TestServer(make_app(runner))) as c:
            await c.post("/api/control", json={"action": "step", "minutes": 180})
            r = await c.get("/api/export?hours=2")
            assert r.status == 200 and r.headers["Content-Type"] == "application/zip"
            z = zipfile.ZipFile(io.BytesIO(await r.read()))
            names = set(z.namelist())
            assert {"verlauf.csv", "verlauf.jsonl", "plaene.jsonl", "kpi.json", "anlage.yaml", "LIESMICH.txt"} <= names
            rows = z.read("verlauf.csv").decode().splitlines()
            assert rows[0].startswith("t,") and 20 <= len(rows) <= 26  # 2 h à 5 min + Kopf
        runner.stop()

    asyncio.run(run())
    run_dir = latest_run(tmp_path)
    z = zipfile.ZipFile(io.BytesIO(export_dir(run_dir)))
    assert len(z.read("verlauf.jsonl").decode().splitlines()) >= 36


def test_ki_plans_are_exported():
    from datetime import timedelta

    from ki_sim.config import load_scenario
    from ki_sim.export import export_sim
    from ki_sim.sim import Simulation
    import io
    import zipfile

    sim = Simulation(load_scenario("schnelltest", tage=0.1), "ki")
    sim.anlage["server"]["horizont_h"] = 6
    sim.run(until=sim.start + timedelta(minutes=10))
    z = zipfile.ZipFile(io.BytesIO(export_sim(sim)))
    assert z.read("plaene.jsonl").decode().count("\n") >= 1


def test_household_toggle_via_api():
    async def run():
        runner = SimRunner("schnelltest", "fallback", speed=0)
        async with TestClient(TestServer(make_app(runner))) as c:
            info = await (await c.get("/api/info")).json()
            assert len(info["household"]["persons"]) == 5
            snap = await (await c.post("/api/control", json={"household": False})).json()
            assert snap["household"]["enabled"] is False
            snap = await (await c.post("/api/control", json={"household": True, "action": "step", "minutes": 420})).json()
            assert snap["household"]["enabled"] and len(snap["household"]["persons"]) == 5
            assert any(e["text"].startswith("Haushalt:") for e in snap["log"])
            assert (await c.post("/api/control", json={"household": "ja"})).status == 400
        runner.stop()

    asyncio.run(run())


def test_observer_toggle_via_api():
    async def run():
        runner = SimRunner("schnelltest", "ki", speed=0)
        async with TestClient(TestServer(make_app(runner))) as c:
            snap = await (await c.post("/api/control", json={"observe": True, "action": "step", "minutes": 3})).json()
            assert snap["observe"] is True and snap["safety"]["mode"] == "beobachten"
            assert any("Beobachtermodus an" in e["text"] for e in snap["log"])
            snap = await (await c.post("/api/control", json={"observe": False})).json()
            assert snap["observe"] is False
            assert (await c.post("/api/control", json={"observe": 1})).status == 400
        runner.stop()

    asyncio.run(run())
