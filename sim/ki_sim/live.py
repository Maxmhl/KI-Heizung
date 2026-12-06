"""Live-Betrieb in Echtzeit über MQTT, mit dem echten KI-Server und optional echtem HA.

Betriebsarten:

* ``mqtt``: Der Simulator spielt Anlage UND Home Assistant (Python-Nachbildung des
  Pakets). Er sendet jede Minute ``heizung/state`` und führt ``heizung/plan/aktuell``
  aus. Dazu läuft der echte Server (``python -m ki_heizung.service``) gegen denselben
  Broker. Testet Server, MQTT-Format, valid_until und Fallback ohne HA.
* ``ha``: Der Simulator spielt nur die Anlage. Er meldet alle Entities des HA-Pakets
  per MQTT-Discovery an ein Test-HA (sensor.puffer1_oben, switch.wp_freigabe, ...) und
  folgt dessen Schaltbefehlen. HA mit dem Paket und der Server laufen echt.

In beiden Fällen gibt es zusätzlich ``heizung/sim/telemetry`` (alle 5 min),
``heizung/sim/kpi`` (retained, stündlich) und ``heizung/sim/status`` (retained), und die
Web-Oberfläche läuft mit (Echtzeit, Szenario fest).
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .config import load_scenario
from .sim import Simulation
from .web import SimRunner, make_app

_LOGGER = logging.getLogger("ki_sim.live")
DEVICE = {"identifiers": ["ki_heizung_sim"], "name": "KI-Heizung Simulator", "manufacturer": "ki-heizung",
          "model": "Anlagensimulator"}

# (Entity-ID, Name, Einheit, device_class, Wert aus Snapshot/Sensoren)
KPI_SENSORS = [
    ("ki_sim_strom_kwh", "Sim Strom WP+Stab", "kWh", "energy", "strom_kwh"),
    ("ki_sim_kosten_eur", "Sim Stromkosten", "EUR", "monetary", "kosten_eur"),
    ("ki_sim_scop", "Sim SCOP", None, None, "scop"),
    ("ki_sim_komfort_raum_kh", "Sim Raum zu kalt", "Kh", None, "komfort_raum_kh"),
    ("ki_sim_komfort_ww_min", "Sim Warmwasser zu kalt", "min", None, "komfort_ww_min"),
    ("ki_sim_wp_starts", "Sim WP-Starts", None, None, "wp_starts"),
    ("ki_sim_netzbezug_kwh", "Sim Netzbezug", "kWh", "energy", "netz_kwh"),
    ("ki_sim_einspeisung_kwh", "Sim Einspeisung", "kWh", "energy", "einspeisung_kwh"),
]


def entity_values(sim: Simulation) -> dict[str, Any]:
    """Alle Entity-Zustände für den Live-Betrieb "ha" (ein JSON auf heizung/sim/entities)."""
    p, r = sim.plant, sim.plant.last
    s = p.sensors()
    hp = r.wp
    v: dict[str, Any] = {k: s.get(k) for k in s}
    v.update({
        "wp_laeuft": "ON" if p.hp.running else "OFF",
        "wp_freigabe": "ON" if p.act.wp_freigabe else "OFF",
        "wp_warmwasser": "ON" if p.act.wp_warmwasser else "OFF",
        "heizstab": "ON" if p.act.heizstab else "OFF",
        "wp_vorlauf_soll": p.act.wp_vorlauf_soll,
        "wp_ww_soll": p.act.wp_ww_soll,
        "froeling_s9_status": p.wood.status,
        "pv_leistung": round(r.pv_kw * 1000, 1),
        "hausverbrauch": round(r.house_kw * 1000, 1),
        "batterie_soc": round(p.battery.soc_pct, 1),
        "wp_verdichterleistung_gesamt": round(hp.p_el_kw, 3) if hp else 0.0,
        "wp_waermeleistung": round(hp.q_th_kw, 2) if hp else 0.0,
        "wp_cop": round(hp.cop, 2) if hp and hp.cop else 0.0,
        "wp_vorlauf": round(hp.t_flow, 1) if hp else None,
        "wp_ruecklauf": round(hp.t_return, 1) if hp else None,
    })
    for i, u in enumerate(p.hp.units, start=1):
        v[f"wp{i}_leistung"] = round(u.p_el_kw, 3)
    for i, (c, pump) in enumerate(zip(p.house.circuits, p.act.pumpen), start=1):
        v[f"heizkreis{i}_pumpe"] = "ON" if pump else "OFF"
        v[f"heizkreis{i}_vorlauf"] = round(c.t_flow, 1)
    k = sim.kpi()
    for eid, *_rest, key in KPI_SENSORS:
        v[eid] = k.get(key)
    return v


def discovery(sim: Simulation, prefix: str, disc_prefix: str = "homeassistant") -> list[tuple[str, dict[str, Any]]]:
    """MQTT-Discovery-Nachrichten mit genau den Entity-IDs des HA-Pakets."""
    st = f"{prefix}/sim/entities"
    out: list[tuple[str, dict[str, Any]]] = []

    def add(component: str, eid: str, name: str, **extra: Any) -> None:
        cfg = {"name": name, "unique_id": f"ki_sim_{eid}", "default_entity_id": f"{component}.{eid}",
               "state_topic": st, "value_template": f"{{{{ value_json.{eid} }}}}", "device": DEVICE,
               "availability_topic": f"{prefix}/sim/online", **extra}
        out.append((f"{disc_prefix}/{component}/ki_sim/{eid}/config", cfg))

    temp = {"unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"}
    for eid in sim.plant.sensors():
        add("sensor", eid, eid.replace("_", " ").capitalize(), **temp)
    for eid, name in (("wp_vorlauf", "WP Vorlauf"), ("wp_ruecklauf", "WP Rücklauf")) + tuple(
            (f"heizkreis{i}_vorlauf", f"Heizkreis {i} Vorlauf") for i in range(1, len(sim.plant.house.circuits) + 1)):
        add("sensor", eid, name, **temp)
    power = {"state_class": "measurement", "device_class": "power"}
    add("sensor", "pv_leistung", "PV-Leistung", unit_of_measurement="W", **power)
    add("sensor", "hausverbrauch", "Hausverbrauch", unit_of_measurement="W", **power)
    add("sensor", "wp_verdichterleistung_gesamt", "WP Stromaufnahme gesamt", unit_of_measurement="kW", **power)
    add("sensor", "wp_waermeleistung", "WP Wärmeleistung", unit_of_measurement="kW", **power)
    for i in range(1, len(sim.plant.hp.units) + 1):
        add("sensor", f"wp{i}_leistung", f"WP {i} Stromaufnahme", unit_of_measurement="kW", **power)
    add("sensor", "wp_cop", "WP COP", state_class="measurement")
    add("sensor", "batterie_soc", "Batterie-SoC", unit_of_measurement="%", device_class="battery", state_class="measurement")
    add("sensor", "froeling_s9_status", "Fröling S9 Status")
    for eid, name, unit, dc, _key in KPI_SENSORS:
        extra: dict[str, Any] = {"state_class": "measurement" if dc != "energy" else "total"}
        if unit:
            extra["unit_of_measurement"] = unit
        if dc:
            extra["device_class"] = dc
        add("sensor", eid, name, **extra)
    add("binary_sensor", "wp_laeuft", "WP läuft", device_class="running")
    switches = [("wp_freigabe", "WP Freigabe"), ("wp_warmwasser", "WP Warmwasser-Freigabe"), ("heizstab", "Heizstab")]
    switches += [(f"heizkreis{i}_pumpe", f"Heizkreis {i} Pumpe") for i in range(1, len(sim.plant.house.circuits) + 1)]
    for eid, name in switches:
        add("switch", eid, name, command_topic=f"{prefix}/sim/set/{eid}", payload_on="ON", payload_off="OFF",
            state_on="ON", state_off="OFF")
    for eid, name, lo, hi in (("wp_vorlauf_soll", "WP Vorlauf Soll", 20, 70), ("wp_ww_soll", "WP Warmwasser Soll", 30, 65)):
        add("number", eid, name, command_topic=f"{prefix}/sim/set/{eid}", min=lo, max=hi, step=0.5,
            unit_of_measurement="°C", mode="box")
    return out


def apply_command(sim: Simulation, eid: str, payload: str) -> None:
    a = sim.plant.act
    on = payload.strip().upper() in ("ON", "1", "TRUE")
    if eid == "wp_freigabe":
        a.wp_freigabe = on
    elif eid == "wp_warmwasser":
        a.wp_warmwasser = on
    elif eid == "heizstab":
        a.heizstab = on
    elif eid.startswith("heizkreis") and eid.endswith("_pumpe"):
        a.pumpen[int(eid[len("heizkreis"):-len("_pumpe")]) - 1] = on
    elif eid == "wp_vorlauf_soll":
        a.wp_vorlauf_soll = float(payload)
    elif eid == "wp_ww_soll":
        a.wp_ww_soll = float(payload)
    else:
        raise ValueError(f"Unbekannte Entity {eid}")


def live(mode: str, mqtt_cfg: dict[str, Any], scenario: str | None = None, port: int = 8090,
         weather: str = "openmeteo_live", data_dir: str | None = None, server_data_dir: str | None = None) -> None:
    if mode not in ("mqtt", "ha"):
        raise ValueError("mode muss 'mqtt' oder 'ha' sein")
    import aiomqtt
    from aiohttp import web

    prefix = mqtt_cfg.get("prefix", "heizung")

    def factory(name: str, controller: str | None) -> Simulation:
        sc = load_scenario(name)
        tz = ZoneInfo(sc.anlage.get("zeitzone", "Europe/Berlin"))
        sc.start = datetime.now(tz).replace(second=0, microsecond=0)
        sc.tage = 3650
        if weather:
            sc.anlage["wetter"]["typ"] = weather
        return Simulation(sc, "ki", with_server=False, ha_logic=(mode == "mqtt"), scenario_id=name)

    runner = SimRunner(scenario or "winterwoche", "ki", speed=1, factory=factory, data_dir=data_dir,
                       server_data_dir=server_data_dir)
    runner.running = True

    async def main() -> None:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, str, bool]] = asyncio.Queue(maxsize=1000)

        def on_step(sim: Simulation) -> None:
            minute = int((sim.now - sim.start).total_seconds() // 60)
            msgs: list[tuple[str, str, bool]] = []
            if mode == "mqtt" and sim._last_state is not None:
                msgs.append((f"{prefix}/state", json.dumps(sim._last_state), False))
            if mode == "ha":
                msgs.append((f"{prefix}/sim/entities", json.dumps(entity_values(sim)), True))
            if minute % 5 == 0:
                msgs.append((f"{prefix}/sim/telemetry", json.dumps(sim.plant.telemetry(sim.ha.modus, sim.tariff.price_at(sim.now))), False))
            if minute % 60 == 0:
                msgs.append((f"{prefix}/sim/kpi", json.dumps(sim.kpi()), True))
            for m in msgs:
                loop.call_soon_threadsafe(queue.put_nowait, m)

        runner.sim.listeners.append(on_step)
        app = make_app(runner)
        web_runner = web.AppRunner(app)
        await web_runner.setup()
        await web.TCPSite(web_runner, "0.0.0.0", port).start()
        _LOGGER.info("Live-Betrieb '%s', Web-Oberfläche auf Port %d", mode, port)

        async with aiomqtt.Client(mqtt_cfg.get("host", "localhost"), port=int(mqtt_cfg.get("port", 1883)),
                                  username=mqtt_cfg.get("username"), password=mqtt_cfg.get("password"),
                                  will=aiomqtt.Will(f"{prefix}/sim/online", "offline", retain=True)) as client:
            await client.publish(f"{prefix}/sim/online", "online", retain=True)
            await client.publish(f"{prefix}/sim/status", json.dumps(
                {"mode": mode, "scenario": runner.scenario_name, "start": runner.sim.start.isoformat(), "speed": 1}), retain=True)
            if mode == "ha":
                for topic, cfg in discovery(runner.sim, prefix):
                    await client.publish(topic, json.dumps(cfg), retain=True)
                await client.subscribe(f"{prefix}/sim/set/+")
            else:
                await client.subscribe(f"{prefix}/plan/aktuell")
                await client.subscribe(f"{prefix}/plan")
            await client.subscribe(f"{prefix}/notify")

            async def publisher() -> None:
                while True:
                    topic, payload, retain = await queue.get()
                    await client.publish(topic, payload, retain=retain)

            async def listener() -> None:
                async for msg in client.messages:
                    topic = str(msg.topic)
                    raw = msg.payload.decode() if isinstance(msg.payload, (bytes, bytearray)) else str(msg.payload)

                    def handle(r: SimRunner, topic: str = topic, raw: str = raw) -> None:
                        sim = r.sim
                        if topic.startswith(f"{prefix}/sim/set/"):
                            apply_command(sim, topic.rsplit("/", 1)[-1], raw)
                        elif topic == f"{prefix}/plan/aktuell":
                            sim.current_step = json.loads(raw)
                        elif topic == f"{prefix}/plan":
                            sim.external_plan = json.loads(raw)
                            sim.record_plan(sim.external_plan)
                        elif topic == f"{prefix}/notify":
                            sim.notify(json.loads(raw))

                    fut = runner.call(handle)
                    fut.add_done_callback(lambda f, t=topic: f.exception() and _LOGGER.warning(
                        "MQTT %s nicht verarbeitet: %s", t, f.exception()))

            await asyncio.gather(publisher(), listener())

    try:
        asyncio.run(main())
    finally:
        runner.stop()


