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
| Bewohner | **Haushalt-Agent** (Standard): 2 Erwachsene, 3 Teenager mit zufälligem, reproduzierbarem Alltag: Schule/Arbeit, Homeoffice, krank, Teenager feiern Fr/Sa (lange Dusche vorher, nachts weg, ausschlafen), Sport, Badewanne, Gäste, Wochenendausflug, Stoßlüften, Badfenster nach dem Duschen, vergessenes Kippfenster, Thermostat hochgedreht, spontan Holz anheizen. Alles steht als "Haushalt: …" im Protokoll und Export; Wahrscheinlichkeiten in `anlage.yaml` unter `bewohner.haushalt`. In der Oberfläche abschaltbar (dann fester Wochenplan mit 4 Personen). |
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

## Messdaten exportieren (zur Auswertung)

* **Im Browser:** Knopf "Daten exportieren" oder `http://<host>:8090/api/export` (optional
  `?hours=48`). Ergebnis ist eine ZIP mit `verlauf.csv` (alle 5 Simulationsminuten: Puffer,
  Warmwasser, Räume, WP-Strom/-Wärme/COP, PV, Akku, Netz, Preis, wer schaltet), allen KI-Plänen
  mit Begründungen, Protokoll, Kennzahlen, Anlagenparametern und einer `LIESMICH.txt`. Diese ZIP
  kannst du direkt Claude geben.
* **Dauerhaft aufzeichnen:** `--daten DIR` (oder Umgebungsvariable `KI_SIM_DATEN`) bei `web` und
  `live`. Jeder Lauf bekommt einen eigenen Ordner und übersteht Neustarts; der Export nimmt dann
  den ganzen Verlauf von der Platte. Mit `--server-daten` (`KI_SIM_SERVER_DATEN`) kommt die
  Rohdatei `state.jsonl` des KI-Servers mit in die ZIP.
* **Ohne laufenden Simulator:** `python -m ki_sim export --daten DIR [--stunden 48] --aus export.zip`.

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

## Erste Befunde (Dezember 2026)

Aus den ersten Läufen (`python -m ki_sim vergleich …`). Sie hängen an den Annahmen oben und
sind Hinweise, was an der echten Anlage zu prüfen und im Server zu verbessern ist.

1. **HA-Paket: Template "Plan gültig" war kaputt** (eine `}` fehlte). In echt wäre der KI-Plan
   nie ausgeführt worden, HA wäre immer im Fallback geblieben. Behoben.
2. **Plan "Warmwasser laden" kommt bei der WP oft nicht an.** Die Newntide lädt WW erst, wenn
   ihr Fühler unter Soll − Hysterese liegt. Liegt er z. B. bei 49 °C (Soll 52), bleibt sie im
   Heizbetrieb, aber mit dem WW-Vorlaufsoll des Plans (57, gekappt auf 55 °C) und lädt den
   Puffer unnötig heiß. Schnelltest: rund 8 h je Tag "Plan WW, WP heizt Puffer", nur 48 min
   echtes WW-Laden. Abhilfe: im Plan bei WW-Schritten `dhw_wp_target` über den aktuellen
   Speicherwert + Hysterese setzen (oder die WP-Hysterese per Modbus klein stellen) und den
   Heiz-Vorlauf nicht anheben.
3. **Plan "WP an" startet die WP oft nicht.** Der Heizbetrieb startet erst bei Rücklauf
   < Soll − 5 K; der Plan setzt Vorlauf = Heizkurve + 5 K. Der Optimierer kennt diese
   Hysterese nicht.
4. **Viel mehr Verdichterstarts mit KI** (Schnelltest 33 statt 4, Störungen 118 statt 28 in 3
   Tagen). Folge aus 2 und 3 plus stündlich wechselnden Plänen.
5. **Heizstab läuft mit KI** (1,4 bis 5 kWh in den Läufen), obwohl `legionella_by: wp`. Der
   Optimierer nutzt ihn, wenn die WP laut Plan nicht laden kann.
6. **Sommer im Fallback:** Liegt der Puffer über Bedarf + 8 K, schaltet der Fallback die WP-Freigabe
   aus. Wenn "Unit aus" auch die WW-Funktion sperrt (an der Anlage prüfen), wird kein Warmwasser
   mehr geladen: im Sommer-Szenario 6 kalte Duschen.
7. **Heizstab-Schutz prüft den Puffer**, der Stab sitzt aber im WW-Speicher (schützt nur über das
   Stab-Thermostat). **Notkühlung** setzt alle Thermostate auf 26 °C und nichts setzt sie zurück.

8. **Sommer mit KI: Legionellen-Hub fehlt, Puffer wird mit PV auf 55 °C geladen.** Der Hub war
   fällig, wurde in 4 Tagen aber nie erreicht (Folge von Befund 2). Dafür lädt die KI 47 kWh
   PV-Strom in den Puffer, den im Sommer niemand braucht (PV zählt nur mit 8 ct).

Ergebnisse (Stromrechnung KI gegen Fallback): Schnelltest −6,6 %, Störungen −1,7 %, Kältewelle
−7,1 % bei gleichem Komfort; Sommer +1,97 € (mehr Eigenverbrauch, weniger Einspeisung), dafür keine
kalten Duschen.
Die Vergleichstabellen stehen nach jedem Lauf in `runs/<lauf>/vergleich.md`.

## Stand nach den Korrekturen (6. Dezember 2026, mit Haushalt-Agent)

Behoben in Server und HA-Paket (Befunde 2 bis 5 und 8):

* **WW-Hysterese:** HA hebt den WW-Soll einmal je Plan-Block kurz über oben + WW-Hysterese,
  bis die WP lädt, dann gilt der Plan-Soll. Lädt sie nach 10 min nicht (Fühler warm), gilt der
  Block als erledigt und die WP heizt nicht ungeplant den Puffer. Der Heiz-Soll bleibt in
  WW-Schritten auf Heizkurven-Niveau.
* **Takten:** Im Heiz-Block setzt HA den Vorlauf-Soll über Puffer unten + Hysterese (Anlauf)
  bzw. + geplante Leistung / kW je K (Lauf), damit die WP läuft, statt sich selbst abzuschalten.
  Startkosten 100 Punkte.
* **Kälte:** Der Optimierer kennt die sinkende Leistung der Kaskade (Datenblatt prüfen) und hält
  oben im Puffer 1000 l auf Heizkurven-Vorlauf (Heizkörperkreis).
* **Legionellen:** Ladedauer nach tatsächlichem Bedarf, feste Frist (24 h nach Fälligkeit),
  WP-Soll 62 °C. Zählfehler in den Kennzahlen behoben (ein Hub knapp über 60 °C zählte nie).
* **Heizstab** nur noch Reserve (Zusatzkosten je kWh) und nur, solange oben das Ziel fehlt.
* **Sommer:** Pufferwärme am Horizontende ist nur so viel wert wie der erwartete Heizbedarf.

`python -m ki_sim vergleich <szenario>` (KI gegen Fallback, Haushalt-Agent an):

| Szenario | Stromrechnung KI / Fallback | WP-Starts | Heizstab kWh | Raum zu kalt Kh | Legionellen |
| --- | --- | --- | --- | --- | --- |
| Schnelltest (1 Tag) | 14,15 / 18,56 € | 6 / 5 | 0 | 0,65 / 0,65 | – |
| Winterwoche | 130,60 / 142,06 € (−8 %) | 87 / 45 | 4,6 | 0,48 / 0,37 | 1 / 0 |
| Sommer (4 Tage) | −39,22 / −40,45 € | 24 / 2 | 0,5 | 0 / 0 | 1 / 0 |
| Kältewelle (3 Tage) | 56,22 / 80,37 € | 62 / 54 | 8,4 | 8,4 / 3,5 | 0 / 0 |

Vorher (gleiche Läufe): Winterwoche 171 Starts und 12,8 kWh Heizstab, Kältewelle 41,8 Kh zu
kalt, nie ein Legionellen-Hub, Schnelltest 12 h je Tag "Plan WW, WP heizt Puffer".

Noch offen: Bei kurzen Läufen hinterlässt die KI den Speicher leerer als der Fallback (am Ende
der Winterwoche etwa 30 kWh Wärme), das schönt die Kosten um einige Prozent. In der Kältewelle
ist es mit KI etwas kälter als mit Fallback. Der Fallback lässt im Sommer das Warmwasser kalt
werden (Befund 6, abhängig davon, ob "Unit aus" WW sperrt). Mit nur zwei WW-Fühlern kann der
Server einen stark geschichteten Speicher (oben heiß, unten kalt) nicht von "halb leer"
unterscheiden; der WW-Fühler der WP per Modbus würde helfen.
