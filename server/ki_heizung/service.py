"""KI-Server: MQTT-Anbindung an Home Assistant und Planungsschleife.

Start: ``python -m ki_heizung.service --config config.yaml``
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any

import aiomqtt
import yaml

from .buffer import build_stack
from .dhw import BufferDrawDetector
from .ha_api import fetch_solar_forecast
from .learning import BaseLoadProfile, DhwProfile, Excitation, base_load_from_state
from .optimizer import OptimizerConfig
from .planner import PlannerConfig, PlantSnapshot, current_step, plan
from .rc_model import HouseHeatModel
from .tariff import TimeOfUseTariff
from .weather import fetch_forecast, resample

_LOGGER = logging.getLogger("ki_heizung")


def snapshot_from_state(msg: dict[str, Any], cfg: dict[str, Any]) -> PlantSnapshot | None:
    """Wertet die ``heizung/state``-Nachricht aus dem HA-Paket aus."""
    try:
        now = datetime.fromisoformat(msg["time"])
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Zeitstempel muss eine Zeitzone enthalten")
        zone_name = cfg.get("timezone", "Europe/Berlin")
        now = now.astimezone(ZoneInfo(zone_name))
    except (KeyError, TypeError, ValueError):
        _LOGGER.error("Zustand ohne gültigen Zeitstempel – kein Plan")
        return None
    if now.tzinfo is None or now.utcoffset() is None:
        _LOGGER.error("Zustandszeitstempel ohne Zeitzone – kein Plan")
        return None
    if msg.get("sensoren_ok") is not True:
        _LOGGER.error("Home Assistant meldet ungültige Anlagenfühler – kein Plan")
        return None
    outdoor = _num(msg.get("outdoor"))
    if outdoor is None or not -60 <= outdoor <= 60:
        _LOGGER.error("Außentemperatur fehlt oder ist unplausibel – kein Plan")
        return None
    raw_buffers = msg.get("puffer")
    if not isinstance(raw_buffers, list) or len(raw_buffers) != 3 or any(
        not isinstance(tank, list) or len(tank) != 3 or
        any(_num(value) is None or not -10 <= _num(value) <= 110 for value in tank)
        for tank in raw_buffers
    ):
        _LOGGER.error("Pufferfühler unvollständig/unplausibel – kein Plan")
        return None
    raw_buffers = [[float(value) for value in tank] for tank in raw_buffers]
    planner_cfg = cfg.get("planner", {})
    if planner_cfg.get("dhw_mode", "speicher") in ("speicher", "brauchwasser"):
        raw_dhw = msg.get("ww")
        if not isinstance(raw_dhw, list) or len(raw_dhw) < 2 or any(
            _num(value) is None or not -10 <= _num(value) <= 110 for value in raw_dhw
        ):
            _LOGGER.error("Warmwasserfühler unvollständig/unplausibel – kein Plan")
            return None
        raw_dhw = [float(value) for value in raw_dhw]
    bcfg = cfg["buffer"]
    buf = build_stack(raw_buffers, bcfg.get("volume_per_tank_l", 1000), bcfg.get("topology", "series"))
    if buf is None:
        _LOGGER.warning("Pufferfühler fehlen, kein Plan")
        return None
    dhw = None
    if cfg["planner"].get("dhw_mode", "speicher") in ("speicher", "brauchwasser") and msg.get("ww"):
        dhw = build_stack([raw_dhw], cfg.get("dhw", {}).get("volume_l", 800), "series")
    wp_mode = msg.get("wp_modus")
    if wp_mode not in ("puffer", "warmwasser") or not isinstance(msg.get("wp_laeuft"), bool):
        _LOGGER.error("WP-Ventilmodus oder Verdichterstatus fehlt/ist ungültig – kein Plan")
        return None
    step_min = cfg["optimizer"].get("step_h", 0.25) * 60
    run_minutes = _num(msg.get("wp_laufzeit_min")) or 0.0
    off_minutes = _num(msg.get("wp_stillstand_min")) or 0.0
    if not math.isfinite(step_min) or step_min <= 0 or run_minutes < 0 or off_minutes < 0:
        _LOGGER.error("Ungültige WP-Lauf-/Stillstandszeit oder Optimierungsschrittweite – kein Plan")
        return None
    return PlantSnapshot(
        now=now,
        t_out=outdoor,
        buffer=buf,
        dhw=dhw,
        wp_on=bool(msg.get("wp_laeuft")),
        wp_mode=wp_mode,
        wp_run_steps=int(run_minutes // step_min),
        wp_off_steps=int(off_minutes // step_min) if not msg.get("wp_laeuft") else 0,
        wp_locked_until=_dt(msg.get("wp_gesperrt_bis"), now),
        wood_burning=bool(msg.get("holz_brennt")),
        wood_lock=bool(msg.get("holz_sperre")),
        manual_override_rooms=list(msg.get("manuell_raeume") or []),
        last_legionella=_dt(msg.get("legionellen_letzte"), now),
        pv_forecast=_pv_points(msg.get("pv_prognose"), now),
        battery_soc_pct=(
            _num(msg.get("batterie_soc"))
            if _num(msg.get("batterie_soc")) is not None
            and 0 <= _num(msg.get("batterie_soc")) <= 100
            else None
        ),
    )


def _num(v: Any) -> float | None:
    try:
        number = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _pv_points(v: Any, ref: datetime) -> list[tuple[datetime, float]]:
    """PV-Prognose aus HA: Liste von {"t": ISO-Zeit, "kw": Leistung}.

    Das HA-Paket baut sie aus Solcast (detailedForecast) oder Forecast.Solar (watts).
    """
    out = []
    for p in v or []:
        if not isinstance(p, dict):
            continue
        t, kw = _dt(p.get("t"), ref), _num(p.get("kw"))
        if t is not None and kw is not None:
            out.append((t, kw))
    return out


def _dt(v: Any, ref: datetime) -> datetime | None:
    """ISO-Zeit aus HA lesen; Zeiten ohne Zone (input_datetime) bekommen die Zone von ref."""
    if not v or v in ("unknown", "unavailable", "None"):
        return None
    try:
        t = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return t.replace(tzinfo=ref.tzinfo) if t.tzinfo is None else t


class Service:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.prefix = cfg["mqtt"].get("prefix", "heizung")
        self.tariff = TimeOfUseTariff.from_config(cfg["tariff"])
        self.pcfg = PlannerConfig(**cfg.get("planner", {}))
        ocfg = dict(cfg.get("optimizer", {}))
        if "wood_hours" in ocfg:
            ocfg["wood_hours"] = tuple(ocfg["wood_hours"])
        self.ocfg = OptimizerConfig(**ocfg)
        self.house = HouseHeatModel(**cfg.get("house", {}))
        self.data_dir = Path(cfg.get("data_dir", "data"))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.dhw_profile = DhwProfile.load(self.data_dir / "dhw_profile.json")
        except (ValueError, TypeError, KeyError):
            _LOGGER.exception("Warmwasser-Lernprofil ungültig – starte mit neutralem Profil")
            self.dhw_profile = DhwProfile()
        try:
            self.base_load = BaseLoadProfile.load(
                self.data_dir / "base_load.json", cfg.get("planner", {}).get("base_load_kw", 0.6)
            )
        except (ValueError, TypeError, KeyError):
            _LOGGER.exception("Hauslast-Lernprofil ungültig – starte mit Grundlast-Standardwert")
            self.base_load = BaseLoadProfile(default_kw=cfg.get("planner", {}).get("base_load_kw", 0.6))
        self.ha = cfg.get("homeassistant") or {}
        self.pv_forecast: list = []
        self.pv_at: datetime | None = None
        self.state: dict[str, Any] | None = None
        self.weather: list = []
        self.weather_at: datetime | None = None
        self.last_plan: dict[str, Any] | None = None
        self.dhw_events: list[tuple[datetime, float]] = []
        dd = cfg.get("draw_detector", {})
        self.draw_detector = BufferDrawDetector(
            volume_l=cfg.get("dhw", {}).get("volume_l", 800),
            drop_k_per_min=dd.get("drop_k_per_min", 0.4),
            quiet=timedelta(minutes=dd.get("quiet_min", 4)),
            min_duration=timedelta(minutes=dd.get("min_duration_min", 3)),
        )

    async def run(self) -> None:
        m = self.cfg["mqtt"]
        async with aiomqtt.Client(
            m["host"], port=m.get("port", 1883), username=m.get("username"), password=m.get("password")
        ) as client:
            await client.subscribe(f"{self.prefix}/state")
            await asyncio.gather(self._listen(client), self._loop(client), self._heartbeat(client))

    async def _listen(self, client: aiomqtt.Client) -> None:
        async for msg in client.messages:
            topic = str(msg.topic)
            try:
                payload = json.loads(msg.payload)
            except (ValueError, TypeError):
                continue
            if topic == f"{self.prefix}/state" and isinstance(payload, dict):
                self.state = payload
                self._log_jsonl("state.jsonl", payload)
                self._detect_draw(payload)
                self._learn_base_load(payload)

    def _learn_base_load(self, payload: dict[str, Any]) -> None:
        if payload.get("sensoren_ok") is not True:
            return
        kw = base_load_from_state(payload, self.ocfg.rod_kw)
        if kw is None:
            return
        try:
            timestamp = datetime.fromisoformat(payload["time"])
        except (KeyError, TypeError, ValueError):
            return
        if timestamp.tzinfo is None or timestamp.utcoffset() is None or not math.isfinite(kw) or kw > 100:
            return
        self.base_load.update(timestamp, kw)
        if sum(self.base_load.samples) % 60 == 0:
            self.base_load.save(self.data_dir / "base_load.json")

    async def _refresh_pv(self, now: datetime) -> None:
        """PV-Prognose direkt aus dem HA-Energie-Dashboard (z. B. Victron VRM), stündlich."""
        if not self.ha.get("token") or (self.pv_at and now - self.pv_at < timedelta(hours=1)):
            return
        try:
            points = await fetch_solar_forecast(
                self.ha["url"], self.ha["token"], self.ha.get("solar_forecast_entries")
            )
            self.pv_forecast = [
                (t.replace(tzinfo=now.tzinfo) if t.tzinfo is None else t.astimezone(now.tzinfo), kw)
                for t, kw in points
            ]
            self.pv_at = now
        except Exception:
            _LOGGER.warning("PV-Prognose aus HA nicht abrufbar, nutze letzte", exc_info=True)

    def _detect_draw(self, payload: dict[str, Any]) -> None:
        """Duschen/Zapfungen aus der Abkühlung unten im Warmwasserspeicher erkennen."""
        if payload.get("sensoren_ok") is not True:
            return
        ww = payload.get("ww") or []
        if len(ww) < 2 or ww[0] is None or ww[-1] is None:
            return
        charging = bool(payload.get("heizstab")) or (
            bool(payload.get("wp_laeuft")) and payload.get("wp_modus") == "warmwasser"
        )
        try:
            timestamp = datetime.fromisoformat(payload["time"])
            top, bottom = _num(ww[0]), _num(ww[-1])
        except (KeyError, TypeError, ValueError):
            return
        if (timestamp.tzinfo is None or timestamp.utcoffset() is None or top is None or bottom is None
                or not -10 <= top <= 110 or not -10 <= bottom <= 110):
            return
        ev = self.draw_detector.update(timestamp, top, bottom, charging)
        if ev:
            self.dhw_events.append((ev.start, ev.energy_kwh))
            self._log_jsonl(
                "dhw_events.jsonl",
                {"start": ev.start.isoformat(), "end": ev.end.isoformat(), "kwh": round(ev.energy_kwh, 2),
                 "dusche": ev.shower},
            )

    async def _loop(self, client: aiomqtt.Client) -> None:
        step = timedelta(hours=self.ocfg.step_h)
        while True:
            try:
                await self._plan_once(client)
            except Exception as exc:  # Planungsfehler dürfen den Dienst nicht beenden
                _LOGGER.exception("Planung fehlgeschlagen – bisherigen Fahrplan sicher invalidieren")
                self.last_plan = None
                await self._publish_alert(client, f"Optimierung fehlgeschlagen: {exc}")
                await self._invalidate_current(client)
            if self.state is None:
                # Beim Start: sobald die erste Zustandsmeldung da ist, sofort planen
                await asyncio.sleep(60)
                continue
            # Zwischen den Neuplanungen jede Minute den aktuellen Schritt nachschieben
            for _ in range(int(step.total_seconds() // 60)):
                await self._publish_current(client)
                await asyncio.sleep(60)

    async def _plan_once(self, client: aiomqtt.Client) -> None:
        if self.state is None:
            _LOGGER.info("Noch kein Zustand von HA")
            return
        snap = snapshot_from_state(self.state, self.cfg)
        if snap is None:
            self.last_plan = None
            await self._publish_alert(client, "Ungültige oder fehlende Anlagenmesswerte – kein Fahrplan")
            await self._invalidate_current(client)
            return
        age = (datetime.now().astimezone() - snap.now).total_seconds()
        if age > 180 or age < -30:
            _LOGGER.error("HA-Zustand ist veraltet oder liegt in der Zukunft (Alter %.0f s) – kein neuer Plan", age)
            self.last_plan = None
            await self._publish_alert(client, f"HA-Zustand veraltet oder Zeitabweichung (Alter {age:.0f} s)")
            await self._invalidate_current(client)
            return
        await self._refresh_weather(snap.now)
        await self._refresh_pv(snap.now)
        if self.pv_forecast and not snap.pv_forecast:
            snap.pv_forecast = self.pv_forecast
        self._learn_if_new_week(snap.now)
        dt = timedelta(hours=self.ocfg.step_h)
        n = int(self.pcfg.horizon_h / self.ocfg.step_h)
        t_out, solar = resample(self.weather, snap.now, n, dt)
        full, res = plan(
            snap,
            self.tariff,
            t_out,
            solar,
            self.dhw_profile.forecast_kw(snap.now, n, dt),
            self.house,
            self.pcfg,
            self.ocfg,
            Excitation(**self.cfg.get("excitation", {})),
            self.base_load.forecast_kw(snap.now, n, dt),
        )
        self.last_plan = full
        _LOGGER.info("Plan: %s", " | ".join(full["reasons"]))
        await client.publish(f"{self.prefix}/plan", json.dumps(full), qos=1, retain=False)
        for note in full["notifications"]:
            await client.publish(f"{self.prefix}/notify", json.dumps(note), qos=1)
        await self._publish_current(client)

    def _learn_if_new_week(self, now: datetime) -> None:
        """Selbstverbesserung: zu Wochenbeginn das Duschprofil mit der Vorwoche nachlernen."""
        week = now.isocalendar()[:2]
        if getattr(self, "_week", None) is None:
            self._week = week
            return
        if week != self._week:
            self.dhw_profile.learn_week(self.dhw_events)
            self.dhw_profile.save(self.data_dir / "dhw_profile.json")
            _LOGGER.info("Duschprofil nachgelernt (%d Zapfungen)", len(self.dhw_events))
            self.dhw_events = []
            self._week = week

    async def _publish_current(self, client: aiomqtt.Client) -> None:
        now = datetime.now().astimezone()
        if self.state is None:
            await self._invalidate_current(client)
            return
        snap = snapshot_from_state(self.state, self.cfg)
        age = (now - snap.now).total_seconds() if snap is not None else float("inf")
        if snap is None or age > 180 or age < -30 or not self.last_plan:
            await self._invalidate_current(client)
            return
        step = current_step(self.last_plan, now)
        if step:
            await client.publish(f"{self.prefix}/plan/aktuell", json.dumps(step), qos=1, retain=True)

    async def _publish_alert(self, client: aiomqtt.Client, message: str) -> None:
        await client.publish(
            f"{self.prefix}/alert",
            json.dumps({
                "time": datetime.now().astimezone().isoformat(),
                "level": "error",
                "message": message[:500],
            }),
            qos=1,
            retain=False,
        )

    async def _invalidate_current(self, client: aiomqtt.Client) -> None:
        """Overwrite retained commands so HA immediately falls back on invalid input."""
        now = datetime.now().astimezone()
        payload = {
            "version": 2,
            "valid_until": (now - timedelta(seconds=1)).isoformat(),
            "wp_enable": False,
            "wp_mode": "puffer",
            "heater_rod": False,
            "reason": "Kein gültiger, aktueller Optimierungsplan",
        }
        await client.publish(
            f"{self.prefix}/plan/aktuell", json.dumps(payload), qos=1, retain=True
        )

    async def _heartbeat(self, client: aiomqtt.Client) -> None:
        while True:
            await client.publish(
                f"{self.prefix}/heartbeat",
                json.dumps({"time": datetime.now().astimezone().isoformat(), "model": self.pcfg.model_version}),
            )
            await asyncio.sleep(60)

    async def _refresh_weather(self, now: datetime) -> None:
        if self.weather_at and now - self.weather_at < timedelta(hours=1):
            return
        loc = self.cfg["location"]
        try:
            self.weather = await fetch_forecast(loc["lat"], loc["lon"])
            self.weather_at = now
        except Exception:
            _LOGGER.warning("Wetterabruf fehlgeschlagen, nutze letzte Vorhersage", exc_info=True)

    def _log_jsonl(self, name: str, payload: dict[str, Any]) -> None:
        with (self.data_dir / name).open("a") as f:
            f.write(json.dumps(payload) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = yaml.safe_load(Path(args.config).read_text())
    asyncio.run(Service(cfg).run())


if __name__ == "__main__":
    main()
