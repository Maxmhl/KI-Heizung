"""Wettervorhersage von Open-Meteo (kostenlos, ohne API-Schlüssel)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx

URL = "https://api.open-meteo.com/v1/forecast"


async def fetch_forecast(lat: float, lon: float) -> list[tuple[datetime, float, float]]:
    """Liefert stündlich (Zeit, Außentemperatur °C, Globalstrahlung W/m²) für 3 Tage."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m,shortwave_radiation",
        "forecast_days": 3,
        "timezone": "UTC",
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(URL, params=params)
        r.raise_for_status()
        h = r.json()["hourly"]
    return [
        (datetime.fromisoformat(t).replace(tzinfo=timezone.utc), float(temp), float(rad or 0.0))
        for t, temp, rad in zip(h["time"], h["temperature_2m"], h["shortwave_radiation"])
    ]


def resample(
    hourly: list[tuple[datetime, float, float]], start: datetime, steps: int, step: timedelta
) -> tuple[list[float], list[float]]:
    """Stundenwerte auf das Planraster bringen (letzter bekannter Stundenwert)."""
    if not hourly:
        return [], []
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("Wetter-Resampling benötigt einen zeitzonenbewussten Start")
    start_utc = start.astimezone(timezone.utc)
    hourly_utc = [
        (t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc), temp, rad)
        for t, temp, rad in hourly
    ]
    temps, solar = [], []
    j = 0
    for i in range(steps):
        t = start_utc + i * step
        while j + 1 < len(hourly_utc) and hourly_utc[j + 1][0] <= t:
            j += 1
        temps.append(hourly_utc[j][1])
        solar.append(hourly_utc[j][2])
    return temps, solar
