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
