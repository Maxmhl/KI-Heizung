# Schnittstelle des Simulators

Abgestimmt mit der Web-Oberfläche in `sim/web/`. Beispiele mit echten Werten:
`sim/beispiele/{state,history,kpi,telemetry}.json`.

Zeiten sind ISO 8601 mit Zeitzone (Europe/Berlin), Temperaturen in °C, Leistungen in kW,
Energie in kWh, Preise in ct/kWh, Kosten in EUR.

## HTTP-API (Port 8090)

Start: `python -m ki_sim web [--szenario winterwoche] [--port 8090] [--tempo 600]`.
Der Server liefert `sim/web/` unter `/` aus. CORS ist offen.

| Aufruf | Antwort |
| --- | --- |
| `GET /api/info` | `scenarios[{id,name,description,tage,start}]`, `scenario`, `circuits[{id,name}]`, `sensors[{id,name}]` (für `sensorfehler`), `params[{path,name,unit,min,max,step,value}]`, `speeds`, `timezone`, `events`, `plant{buffers, buffer_volume_l, buffer_nodes_per_tank, heatpumps, heatpump_kw, dhw_volume_l, rod_kw, pv_kwp, battery_kwh, wood_kw}` |
| `GET /api/state` | Schnappschuss (siehe unten), sofort aus dem Zwischenspeicher |
| `WS /api/ws` | Schnappschuss als Text-JSON, etwa alle 0,5 s, und einmal direkt nach dem Verbinden |
| `GET /api/history?hours=24` | `{t:[ISO…], series:{name:[…]}}` je 5 Simulationsminuten |
| `GET /api/plan` | ganzer KI-Plan wie `heizung/plan`, oder `{}` |
| `GET /api/kpi` | Kennzahlen seit Start |
| `GET /api/export?hours=48&server=1` | ZIP: `verlauf.csv`, `verlauf.jsonl`, `plaene.jsonl`, `protokoll.jsonl`, `kpi.json`, `anlage.yaml`, `meta.json`, `zustand.json`, `LIESMICH.txt`, optional `server/state.jsonl` |
| `POST /api/control` | siehe unten; Antwort: neuer Schnappschuss; Fehler: 400 mit Text |
| `POST /api/event` | Eingriff, Antwort `{ok, message}`; Fehler: 400 |
| `POST /api/compare` | `{scenario}`: KI- und Fallback-Lauf im Hintergrund; 409, wenn schon einer läuft |
| `GET /api/compare` | `{status: none\|running\|done\|error, progress 0..1, scenario, ki:{kpi}, fallback:{kpi}, differenz:{kennzahl:{ki,fallback,diff,prozent,besser}}, error?}` |

Hinweis zur Geschwindigkeit: Mit Regler `ki` rechnet bei jeder Neuplanung (Standard: jede
Simulationsstunde) der echte Optimierer, etwa 5 bis 10 s. In dieser Zeit warten `control`,
`event`, `history`, `plan` und `kpi`; `state` und der WebSocket antworten sofort.

### POST /api/control

Alle Felder optional, kombinierbar:

```json
{"action": "start|pause|stop|reset|step", "minutes": 15,
 "speed": 600, "scenario": "winterwoche", "controller": "ki|fallback",
 "params": {"waermepumpe.guetegrad": 0.5}, "household": true}
```

* `speed`: Simulationssekunden je echter Sekunde, `0` = so schnell wie möglich.
* `scenario` oder `controller` setzen die Simulation zurück (pausiert).
* `step` rechnet `minutes` Simulationsminuten (Standard 1, höchstens 1440).
* `params`: Anlagenparameter aus `anlage.yaml` per Pfad, Listen mit Index (`haus.heizkreise.0.ua_kw_k`).
* `household`: Haushalt-Agent ein/aus (true/false).
* `observe`: Beobachtermodus ein/aus (true/false): KI-Server lernt und plant, die HA-Regel (Fallback) steuert; `safety.mode` ist dann `beobachten`.
* Im Live-Betrieb sind `speed` und `scenario` gesperrt.

### POST /api/event

| `type` | Felder | Wirkung |
| --- | --- | --- |
| `dusche` | `dauer_min` (8), `l_min` (8), `temp` (40) | zusätzliche Zapfung jetzt |
| `holz_anheizen` | – | Fröling S9: Vorbereitung → Anheizen → Heizen → Ausbrand |
| `sensorfehler` | `sensor` (Entity ohne `sensor.`), `dauer_min` (60), `wert` (null = nicht verfügbar) | Fühler fällt aus oder liefert `wert` |
| `server_aus` | `dauer_min` | KI-Server plant und sendet nicht; HA nutzt den letzten Schritt bis `valid_until`, dann Fallback |
| `aussentemperatur` | `offset_k` (-8), `dauer_h` (24) | Wetter weicht ab, die Prognose weiß nichts davon |
| `fenster_offen` | `circuit` (Index oder `hk1`), `dauer_min` (30), `ua_kw_k` (0,15) | zusätzliche Lüftungsverluste (mehrere Fenster addieren sich) |
| `thermostat` | `circuit`, `soll` (24), `dauer_min` (120) | Raumsollwert vorübergehend ändern |

Dieselben Ereignisse gehen auch zeitgesteuert im Szenario (`ereignisse: [{tag, uhrzeit, typ, …}]`).

### Schnappschuss

```text
sim_time, start, end, scenario, controller ("ki"|"fallback"), running, speed
outdoor, solar_wm2, price_ct, persons_home, house_kw, base_kw, grid_kw (+Bezug/-Einspeisung)
buffer: [[oben, mitte, unten] × 3]            (Fühler wie in HA)
buffer_temps_nodes: [18 Knoten, oben → unten]  (Schichtbild, 6 je Puffer)
dhw: {top, bottom, nodes[8], rod, rod_kw, draw_kw, shower, t_delivered, wp_setpoint}
heatpumps: [{id, unit: master|slave, on, mode: aus|puffer|warmwasser, p_el, p_th, flow, ret, cop, starts}]
heatpump: {mode, p_el, p_th, cop, flow_setpoint, enable, dhw_enable}   (Summe, HA-Stellgrößen)
wood: {status: Aus|Vorbereitung|Anheizen|Heizen|Ausbrand, p_th, burns, planned}
circuits: [{id, name, pump, flow, ret, mixer (Mischer-Soll °C), p_th, m_kg_s,
            rooms: [{id, name, t, t_mass, target, valve 0..1, thermostat, window_open,
                     radiators: [{id, type: fussboden|heizkoerper, p_th, p_nenn}]}]}]
pv: {p}, battery: {soc, p (+laden)}
observe: bool (Beobachtermodus)
household: {enabled, persons[{name, role, home, activity}], today[Notizen], windows_open[Heizkreise]}
plan_step: gültiger Schritt aus heizung/plan/aktuell oder null
safety: {mode: ki|fallback|notkuehlung|extern, plan_valid, locks{holz, uebertemperatur, sensoren_ok, ich_heize_an},
         server_online, faults[]}
kpi: {…}  (wie /api/kpi)
log: [{t, text, level: info|warn|error}]  (letzte 30)
```

### Verlauf (`/api/history`)

`outdoor, solar_wm2, buffer_top (P1 oben), buffer_mid (P2 mitte), buffer_bottom (P3 unten),
p1o … p3u, dhw_top, dhw_bottom, wp_p_el, wp_p_th, cop, wp_mode, wp_units, wp_flow_set, rod_kw,
wood_p_th, heating_kw, dhw_draw_kw, pv_kw, house_kw, battery_soc, battery_kw, grid_kw, price_ct,
mode, room_1..3, flow_1..3` (Vorlauf `null`, wenn die Pumpe steht).

### Kennzahlen

`tage, strom_kwh (WP+Stab), wp_strom_kwh, waerme_kwh (WP), waerme_ww_kwh, scop, heizstab_kwh,
holz_kwh, heizkreise_kwh, zapfung_kwh, netz_kwh, einspeisung_kwh, pv_kwh, pv_eigen_kwh, haus_kwh,
kosten_eur (Bezug × Preis − Einspeisung × 8 ct), strom_heizung_eur (anteilig), holz_eur, gesamt_eur,
wp_starts, komfort_raum_kh (Kelvinstunden unter Soll − 0,5 K), ueberheizung_kh (über Soll + 2 K,
nur in der Heizzeit), komfort_ww_min (Minuten mit Zapftemperatur < 39 °C), kalte_duschen
(< 38 °C), legionellen_huebe, puffer_max_c, ki_anteil, controller, szenario, holz_abbraende`,
mit KI zusätzlich `planungen, rechenzeit_s_mittel, planfehler, ofen_nachrichten, erkannte_zapfungen`.

## MQTT (Live-Betrieb)

`python -m ki_sim live mqtt|ha --host <broker>`. Präfix `heizung` wie der Server.

| Topic | Richtung | Inhalt |
| --- | --- | --- |
| `heizung/state` | Sim → Server | nur Modus `mqtt`: wie das HA-Paket, jede Minute |
| `heizung/plan`, `heizung/plan/aktuell`, `heizung/notify` | Server → Sim | Modus `mqtt`: Sim führt aus; beide Modi: Mensch reagiert auf `ofen_anheizen` |
| `heizung/sim/entities` | Sim → HA | Modus `ha`: alle Entity-Zustände als ein JSON (retained) |
| `heizung/sim/set/<entity>` | HA → Sim | Modus `ha`: Schaltbefehle (`ON`/`OFF` oder Zahl) |
| `homeassistant/<domain>/ki_sim/<entity>/config` | Sim → HA | Modus `ha`: MQTT-Discovery mit `default_entity_id` = IDs des Pakets |
| `heizung/sim/telemetry` | Sim → | alle 5 min, Format `beispiele/telemetry.json` |
| `heizung/sim/kpi` | Sim → | stündlich, retained |
| `heizung/sim/status`, `heizung/sim/online` | Sim → | retained |

Entities im Modus `ha`: `sensor.puffer{1..3}_{oben,mitte,unten}`, `sensor.warmwasser_oben/_unten`,
`sensor.aussentemperatur`, `sensor.raum_hk{1..3}_temperatur`, `switch.wp_freigabe`,
`switch.wp_warmwasser`, `number.wp_vorlauf_soll`, `number.wp_ww_soll`, `binary_sensor.wp_laeuft`,
`switch.heizstab`, `switch.heizkreis{1..3}_pumpe`, `sensor.froeling_s9_status`, `sensor.pv_leistung` (W),
`sensor.hausverbrauch` (W), `sensor.batterie_soc`, `sensor.wp_verdichterleistung_gesamt`,
`sensor.wp{1,2}_leistung`, `sensor.wp_waermeleistung`, `sensor.wp_cop`, `sensor.wp_vorlauf`,
`sensor.wp_ruecklauf`, `sensor.heizkreis{1..3}_vorlauf`, `sensor.ki_sim_*` (Kennzahlen).
