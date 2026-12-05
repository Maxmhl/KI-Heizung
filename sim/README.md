# Simulator der KI-Heizung

Bildet die ganze Anlage physikalisch nach, damit der KI-Server und die Home-Assistant-Logik
ohne echte Hardware getestet und verbessert werden können: im Zeitraffer, mit Kennzahlen und
im direkten Vergleich mit dem Regel-Fallback. Die Web-Oberfläche (`sim/web/`) steuert ihn
und zeigt alle Daten.

## Schnellstart

```bash
cd sim
pip install -e ../server -e ".[dev]"
python -m ki_sim web --szenario winterwoche        # http://localhost:8090
python -m ki_sim vergleich schnelltest             # KI gegen Fallback, Tabelle + runs/
python -m ki_sim lauf kaeltewelle --steuerung fallback
python -m ki_sim szenarien
pytest
```

## Was simuliert wird

| Teil | Modell |
| --- | --- |
| Wetter | synthetisch (Tagesmittel, Bewölkung, Sonnenstand, Klarhimmel-Strahlung) oder echtes Wetter aus dem Open-Meteo-Archiv, eigene CSV, live. Die KI bekommt eine **fehlerbehaftete Prognose**, nicht die Wahrheit. |
| Haus | 3 Heizkreise, je ein 2R2C-Raummodell (Raumluft + Baumasse), Sonne durch Fenster, Personenwärme. Absichtlich etwas andere Werte als `server/config.example.yaml`. |
| Heizkreise | Pumpe, Mischer mit eigener Heizkurve (höchstens Puffer oben), Heizfläche mit Kennlinie Q ~ ΔT^n (Fußboden n = 1,1, Heizkörper n = 1,3), Rücklauf aus dem Temperaturverlauf, Thermostat offen oder als P-Regler. |
| Puffer | 3 × 1000 l in Reihe als 18-Knoten-Schichtspeicher, Auftrieb nur innerhalb eines Behälters, Verluste an den Keller. Fühler oben/mitte/unten wie in HA. |
| Warmwasser | 800 l, 8 Knoten, WP-Wendel unten, 2-kW-Heizstab mit eigenem Thermostat, Zapfungen mit Kaltwasser unten. |
| Wärmepumpen | Newntide-Kaskade mit **eigener Regelung wie die Hardware**: Warmwasser-Vorrang mit Hysterese über den eigenen WW-Fühler, Heizbetrieb auf den Rücklauf aus dem Puffer, Inverter-Modulation, Slave bei Leistungsgrenze, Wiederanlaufsperre, Mindestlaufzeit. COP aus Carnot × Gütegrad, Teillast und Abtauung. |
| Fröling S9 | Vorbereitung, Anheizen, Heizen, Ausbrand, Rücklaufanhebung; drosselt bei vollem Puffer. Ein simulierter Mensch reagiert auf "Ofen anheizen" (Wahrscheinlichkeit, Verzögerung, nur wenn jemand da ist). |
| Bewohner | 4 Personen mit Arbeitszeiten, Duschen (Zeit, Dauer, Zufall), Küche, Badewanne am Sonntag. |
| Strom | PV 24,9 kWp, Grundlast mit Kochen und Geräten, Victron-Akku 30 kWh mit Eigenregelung (nicht steuerbar), Netz, Octopus-Tarif, Einspeisung 8 ct. |
| Home Assistant | `ki_sim/ha_logic.py` bildet das Paket nach: Notkühlung, Sensorfehler, Übertemperatur, Heizstab-Schutz, Holz-Sperre, Frostschutz, Legionellen-Merker, Plan oder Fallback, `heizung/state`. |
| KI-Server | der **echte** Code aus `server/` (`snapshot_from_state`, `plan`, `current_step`, Duscherkennung, Lernprofile) mit Simulationszeit. |

## Betriebsarten

* **Zeitraffer** (`web`, `lauf`, `vergleich`): alles in einem Prozess, KI und HA-Logik in Python.
  Fallback rechnet mehrere Tage je Sekunde; mit KI bremst der Optimierer (5 bis 10 s je Plan).
  Darum plant der Server im Zeitraffer stündlich mit 24 h Horizont (`server:` in `anlage.yaml`;
  echt: alle 15 min, 48 h).
* **Live `mqtt`**: Simulator spielt Anlage und HA in Echtzeit und spricht per MQTT mit dem echten
  Server-Prozess. Testet Nachrichtenformat, `valid_until`, Neustarts und Ausfälle.
  `docker compose up` in `sim/` startet Broker, Server und Simulator.
* **Live `ha`**: Simulator ist nur die Anlage und meldet alle Entities des Pakets per
  MQTT-Discovery an ein Test-HA. Dort laufen das echte Paket und der Server.

## Szenarien

`sim/szenarien/*.yaml` überschreiben `ki_sim/anlage.yaml` und können zeitgesteuerte Ereignisse
enthalten. Vorhanden: `schnelltest`, `winterwoche`, `kaeltewelle`, `uebergang`, `sommer`,
`stoerungen`, `echtes_wetter_jan2024`.

## Schnittstelle

Siehe [SCHNITTSTELLE.md](SCHNITTSTELLE.md) (HTTP/WebSocket für die Oberfläche, MQTT, Kennzahlen).

## Annahmen, die an der echten Anlage zu prüfen sind

* Schaltet "Unit aus" (Coils 0/1) auch die WW-Funktion der Newntide ab? Simuliert: ja
  (`waermepumpe.ww_braucht_freigabe`).
* WW-Hysterese der WP 5 K, eigener WW-Fühler in Speichermitte; Heiz-Hysterese 5 K auf den Rücklauf.
* Kennlinien der Heizflächen, Mischer-Heizkurven und Hausdaten sind Schätzungen; sobald Messdaten
  da sind, in `anlage.yaml` eintragen.
