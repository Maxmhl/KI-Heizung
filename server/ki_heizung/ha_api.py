"""Direkter Zugriff auf Home Assistant (WebSocket-API).

Wird für die PV-Prognose genutzt: ``energy/solar_forecast`` liefert die Stundenwerte jeder
Integration, die im Energie-Dashboard als Prognose eingetragen ist (Victron VRM,
Forecast.Solar, Solcast u. a.). So muss im HA-Paket kein Attribut-Format gepflegt werden.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import websockets


async def fetch_solar_forecast(
    url: str, token: str, entries: list[str] | None = None, timeout_s: float = 15.0
) -> list[tuple[datetime, float]]:
    """PV-Prognose als (Stundenmitte, kW), über alle (oder die genannten) Einträge summiert."""
    ws_url = url.rstrip("/").replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
    async with websockets.connect(ws_url, open_timeout=timeout_s, max_size=8 * 1024 * 1024) as ws:
        await _expect(ws, "auth_required")
        await ws.send(json.dumps({"type": "auth", "access_token": token}))
        await _expect(ws, "auth_ok")
        await ws.send(json.dumps({"id": 1, "type": "energy/solar_forecast"}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1:
                break
    if not msg.get("success"):
        raise RuntimeError(f"energy/solar_forecast fehlgeschlagen: {msg.get('error')}")
    return parse_solar_forecast(msg.get("result") or {}, entries)


def parse_solar_forecast(
    result: dict[str, Any], entries: list[str] | None = None
) -> list[tuple[datetime, float]]:
    """``{entry_id: {"wh_hours": {ISO-Stundenbeginn: Wh}}}`` -> (Stundenmitte, kW)."""
    total: dict[datetime, float] = {}
    for entry_id, data in result.items():
        if entries and entry_id not in entries:
            continue
        for ts, wh in ((data or {}).get("wh_hours") or {}).items():
            t = datetime.fromisoformat(ts) + timedelta(minutes=30)
            total[t] = total.get(t, 0.0) + float(wh) / 1000.0  # Wh in einer Stunde = mittlere kW / 1000
    return sorted(total.items())


async def _expect(ws: Any, kind: str) -> None:
    msg = json.loads(await ws.recv())
    if msg.get("type") != kind:
        raise RuntimeError(f"HA-WebSocket: erwartet {kind}, bekommen {msg.get('type')}")
