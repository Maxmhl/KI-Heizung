"""Wettervorhersage von Open-Meteo (kostenlos, ohne API-Schlüssel)."""
from __future__ import annotations

from datetime import datetime, timedelta

import httpx

URL = "https://api.open-meteo.com/v1/forecast"


async def fetch_forecast(lat: float, lon: float) -> list[tuple[datetime, float, float]]:
    """Liefert stündlich (Zeit, Außentemperatur °C, Globalstrahlung W/m²) für 3 Tage."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m,shortwave_radiation",
        "forecast_days": 3,
        "timezone": "auto",
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(URL, params=params)
        r.raise_for_status()
        h = r.json()["hourly"]
    return [
        (datetime.fromisoformat(t), float(temp), float(rad or 0.0))
        for t, temp, rad in zip(h["time"], h["temperature_2m"], h["shortwave_radiation"])
    ]


def resample(
    hourly: list[tuple[datetime, float, float]], start: datetime, steps: int, step: timedelta
) -> tuple[list[float], list[float]]:
    """Stundenwerte auf das Planraster bringen (letzter bekannter Stundenwert)."""
    if not hourly:
        return [], []
    start_naive = start.replace(tzinfo=None)
    temps, solar = [], []
    j = 0
    for i in range(steps):
        t = start_naive + i * step
        while j + 1 < len(hourly) and hourly[j + 1][0] <= t:
            j += 1
        temps.append(hourly[j][1])
        solar.append(hourly[j][2])
    return temps, solar
