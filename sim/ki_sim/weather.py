"""Wetter: Außentemperatur und Globalstrahlung ("Wahrheit") und eine fehlerbehaftete Prognose.

Quellen:
* ``synthetisch``: Tagesmittel und Bewölkung je Tag, Tagesgang, Zufallsrauschen,
  Sonnenstand und Klarhimmel-Strahlung für den Standort.
* ``csv``: eigene Zeitreihe (Spalten time,temp,ghi; stündlich, ISO-Zeit).
* ``openmeteo_archiv``: echtes historisches Wetter für den Standort (wird zwischengespeichert).
* ``openmeteo_live``: aktuelle Vorhersage (für den Live-Betrieb mit dem echten Server).
"""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import logging

import numpy as np

from .config import SIM_DIR

CACHE_DIR = SIM_DIR / "cache"
_LOGGER = logging.getLogger("ki_sim.weather")


def sun_elevation_deg(t: datetime, lat: float, lon: float) -> float:
    """Sonnenhöhe (Näherung nach NOAA, genau auf ~0,5°)."""
    u = t.astimezone(timezone.utc)
    doy = u.timetuple().tm_yday
    hour = u.hour + u.minute / 60 + u.second / 3600
    g = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    solar_min = hour * 60 + eqt + 4 * lon
    ha = math.radians(solar_min / 4 - 180)
    la = math.radians(lat)
    s = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return math.degrees(math.asin(max(-1.0, min(1.0, s))))


def clear_sky_ghi(elev_deg: float) -> float:
    """Haurwitz-Modell, W/m²."""
    if elev_deg <= 0:
        return 0.0
    s = math.sin(math.radians(elev_deg))
    return 1098.0 * s * math.exp(-0.057 / s)


@dataclass
class HourlySeries:
    times: list[datetime]  # UTC, stündlich, aufsteigend
    temp: np.ndarray
    ghi: np.ndarray

    def __post_init__(self) -> None:
        self._x = np.array([t.timestamp() for t in self.times])

    def at(self, t: datetime) -> tuple[float, float]:
        x = t.timestamp()
        return float(np.interp(x, self._x, self.temp)), float(max(0.0, np.interp(x, self._x, self.ghi)))


class Weather:
    def __init__(self, cfg: dict[str, Any], lat: float, lon: float, start: datetime, days: float) -> None:
        self.cfg = cfg
        self.lat, self.lon = lat, lon
        self.start = start
        typ = cfg.get("typ", "synthetisch")
        t0 = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=24)
        hours = int(math.ceil((days + 4) * 24)) + 24
        if typ == "synthetisch":
            self.series = self._synthetic(t0, hours)
        elif typ == "csv":
            self.series = _from_csv(Path(cfg["datei"]))
        elif typ in ("openmeteo_archiv", "openmeteo_live"):
            try:
                self.series = (_openmeteo_archive(lat, lon, t0, hours) if typ == "openmeteo_archiv"
                               else _openmeteo_live(lat, lon))
            except Exception as exc:  # noqa: BLE001 - ohne Internet nicht abstürzen
                _LOGGER.warning("Open-Meteo nicht erreichbar (%s) – synthetisches Wetter", exc)
                self.series = self._synthetic(t0, hours)
        else:
            raise ValueError(f"Unbekannte Wetterquelle: {typ}")
        self.err_k = float(cfg.get("prognose_fehler_k", 0.6))
        self.err_solar = float(cfg.get("prognose_fehler_solar", 0.25))
        self.seed = int(cfg.get("seed", 1))

    # ------------------------------------------------------------------ Wahrheit
    def at(self, t: datetime) -> tuple[float, float]:
        """(Außentemperatur °C, Globalstrahlung W/m²) zum Zeitpunkt t."""
        if self.cfg.get("typ") == "openmeteo_live" and (self.series.times[-1] - t).total_seconds() < 2 * 86400:
            try:  # Live-Betrieb: Vorhersage regelmäßig erneuern
                self.series = _openmeteo_live(self.lat, self.lon)
            except Exception:  # noqa: BLE001 - mit alter Vorhersage weiterrechnen
                pass
        return self.series.at(t)

    def _synthetic(self, t0: datetime, hours: int) -> HourlySeries:
        rng = np.random.default_rng(int(self.cfg.get("seed", 1)))
        means = list(self.cfg.get("tagesmittel") or [3.0])
        clouds = list(self.cfg.get("bewoelkung") or [0.6])
        amp = float(self.cfg.get("amplitude", 4.0))
        local0 = self.start.replace(hour=0, minute=0, second=0, microsecond=0)
        times, temps, ghis = [], [], []
        noise_t, noise_c = 0.0, 0.0
        for h in range(hours):
            t = t0 + timedelta(hours=h)
            day_f = (t - local0.astimezone(timezone.utc)).total_seconds() / 86400 - 0.5
            i0 = math.floor(day_f)
            w = day_f - i0
            m = (1 - w) * means[i0 % len(means)] + w * means[(i0 + 1) % len(means)]
            day_idx = math.floor(day_f + 0.5)
            cloud = clouds[day_idx % len(clouds)]
            noise_c = 0.8 * noise_c + rng.normal(0, 0.12)
            c = min(1.0, max(0.0, cloud + noise_c))
            local_h = t.astimezone(self.start.tzinfo).hour
            diurnal = amp * (1 - 0.5 * c) * math.cos(2 * math.pi * (local_h - 15) / 24)
            noise_t = 0.85 * noise_t + rng.normal(0, 0.35)
            elev = sun_elevation_deg(t + timedelta(minutes=30), self.lat, self.lon)
            ghi = clear_sky_ghi(elev) * (1 - 0.75 * c ** 3.4)
            times.append(t)
            temps.append(m + diurnal + noise_t)
            ghis.append(ghi)
        return HourlySeries(times, np.array(temps), np.array(ghis))

    # ------------------------------------------------------------------ Prognose
    def forecast(self, issued: datetime, hours: int = 72) -> list[tuple[datetime, float, float]]:
        """Stündliche Prognose wie ``ki_heizung.weather.fetch_forecast``: (UTC-Zeit, °C, W/m²).

        Fehler wachsen mit der Vorlaufzeit; je Ausgabestunde reproduzierbar (Seed).
        """
        base = issued.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        rng = np.random.default_rng([self.seed, int(base.timestamp() // 3600)])
        out = []
        bias_t = 0.0
        bias_s = 0.0
        for h in range(hours):
            t = base + timedelta(hours=h)
            temp, ghi = self.at(t)
            bias_t = 0.9 * bias_t + rng.normal(0, self.err_k * 0.35)
            bias_s = 0.9 * bias_s + rng.normal(0, self.err_solar * 0.35)
            grow = min(1.0, h / 24) + 0.2
            out.append((t, temp + bias_t * grow, max(0.0, ghi * (1 + bias_s * grow))))
        return out


def pv_kw_from_ghi(ghi: float, temp: float, strom: dict[str, Any]) -> float:
    kwp = float(strom.get("pv_kwp", 24.9))
    pr = float(strom.get("pv_performance", 0.85))
    gain = float(strom.get("pv_neigungsgewinn", 1.15))
    cell = temp + ghi * 0.03
    derate = 1 - 0.004 * max(0.0, cell - 25)
    return max(0.0, kwp * ghi / 1000 * pr * gain * derate)


# ---------------------------------------------------------------------- Quellen
def _from_csv(path: Path) -> HourlySeries:
    times, temps, ghis = [], [], []
    with path.open() as f:
        for row in csv.DictReader(f):
            t = datetime.fromisoformat(row["time"])
            times.append(t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc))
            temps.append(float(row["temp"]))
            ghis.append(float(row.get("ghi") or 0.0))
    if len(times) < 2:
        raise ValueError(f"Wetterdatei {path} enthält zu wenige Zeilen")
    return HourlySeries(times, np.array(temps), np.array(ghis))


def _openmeteo_archive(lat: float, lon: float, t0: datetime, hours: int) -> HourlySeries:
    t1 = t0 + timedelta(hours=hours)
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"archiv_{lat:.2f}_{lon:.2f}_{t0:%Y%m%d}_{t1:%Y%m%d}.json"
    if cache.exists():
        h = json.loads(cache.read_text())
    else:
        import httpx

        r = httpx.get(
            "https://archive-api.open-meteo.com/v1/archive",
            params={"latitude": lat, "longitude": lon, "start_date": f"{t0:%Y-%m-%d}",
                    "end_date": f"{t1:%Y-%m-%d}", "hourly": "temperature_2m,shortwave_radiation",
                    "timezone": "UTC"},
            timeout=30,
        )
        r.raise_for_status()
        h = r.json()["hourly"]
        cache.write_text(json.dumps(h))
    return _hourly(h)


def _openmeteo_live(lat: float, lon: float) -> HourlySeries:
    import httpx

    r = httpx.get(
        "https://api.open-meteo.com/v1/forecast",
        params={"latitude": lat, "longitude": lon, "hourly": "temperature_2m,shortwave_radiation",
                "past_days": 2, "forecast_days": 4, "timezone": "UTC"},
        timeout=30,
    )
    r.raise_for_status()
    return _hourly(r.json()["hourly"])


def _hourly(h: dict[str, Any]) -> HourlySeries:
    rows = [
        (datetime.fromisoformat(t).replace(tzinfo=timezone.utc), float(temp), float(rad or 0.0))
        for t, temp, rad in zip(h["time"], h["temperature_2m"], h["shortwave_radiation"])
        if temp is not None
    ]
    return HourlySeries([r[0] for r in rows], np.array([r[1] for r in rows]), np.array([r[2] for r in rows]))
