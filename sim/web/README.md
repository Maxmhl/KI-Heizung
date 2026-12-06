# Web-Oberfläche des Simulators

Steuert den Simulator und zeigt alle Simulationsdaten: Anlagenschema (WPs, Fröling S9,
3 Puffer mit Schichtbild, Warmwasser, Heizkreise mit Räumen und Heizflächen, PV/Akku),
Eingriffe (Holzofen, Dusche, Fühlerausfall, KI-Server weg, Fenster offen,
Außentemperatur), Verläufe mit dem KI-Plan als Vorschau, Kennzahlen, den Vergleich
KI gegen Fallback und ein Protokoll.

Reines HTML/CSS/JS ohne Build-Schritt. Diagramme: [uPlot](https://github.com/leeoniya/uPlot)
1.6.31 (MIT), lokal unter `vendor/`, damit die Seite auch ohne Internet läuft.

## Benutzen

Der Simulator liefert die Seite selbst aus: `http://<rechner>:8090/`.
Läuft die API woanders: `index.html?api=http://<rechner>:8090`.

## Ohne Simulator testen

```bash
pip install aiohttp
python sim/web/dev/mock_server.py   # http://localhost:8090
```

`dev/mock_server.py` ist eine Attrappe der API mit erfundener, grob plausibler Dynamik.
Sie zeigt zugleich die erwarteten JSON-Formate.

## Was die Seite von der API erwartet

Maßgeblich ist `sim/SCHNITTSTELLE.md`. Die Seite verträgt fehlende Felder (zeigt "–").

| Aufruf | Nutzt |
| --- | --- |
| `GET /api/info` | `scenarios[{id,name,description}]`, `circuits[{id,name}]`, `sensors[{id,name}]`, `params[{path,name,unit,min,max,step,value}]`, `speeds`, `timezone` |
| `WS /api/ws`, `GET /api/state` | Snapshot (`sim_time`, `running`, `speed`, `buffer`, `buffer_temps_nodes`, `dhw`, `heatpumps`, `wood`, `circuits`, `pv`, `battery`, `house_kw`, `grid_kw`, `price_ct`, `plan_step`, `safety`, `kpi`, optional `log[{t,text,level}]`). Ohne WebSocket fragt die Seite alle 2 s `/api/state` ab. |
| `GET /api/history?hours=` | `{t:[ISO], series:{…}}` mit den Schlüsseln `outdoor`, `buffer_top` (P1 oben), `buffer_mid` (P2 mitte), `buffer_bottom` (P3 unten), `dhw_top`, `dhw_bottom`, `wp_p_el`, `wp_p_th`, `wood_p_th`, `rod_kw`, `pv_kw`, `house_kw`, `grid_kw`, `battery_soc`, `price_ct`, `cop`, `room_1..3`, `flow_1..3` |
| `GET /api/plan` | ganzer KI-Plan wie `heizung/plan` (`created`, `steps[{start, wp_power_kw, buffer_target, price_ct, …}]`) |
| `GET /api/compare` | `{status: none\|running\|done, progress, scenario, ki:{kpi}, fallback:{kpi}}` |
| `POST /api/control` | `{action}`, `{speed}`, `{scenario}`, `{controller}`, `{params:{pfad:wert}}`; Antwort darf den neuen Snapshot enthalten |
| `POST /api/event` | `holz_anheizen`, `dusche`, `server_aus(dauer_min)`, `sensorfehler(sensor,dauer_min)`, `fenster_offen(circuit,dauer_min)`, `aussentemperatur(offset_k,dauer_h)` |
| `POST /api/compare` | `{scenario}` |
