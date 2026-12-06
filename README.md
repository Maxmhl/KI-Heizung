# KI-Heizung

Selbstlernende Heizungssteuerung für Home Assistant: zwei Newntide R290 (2 × 16 kW,
Master/Slave, Modbus RTU), 3 × 1000-l-Puffer in Reihe, Warmwasserspeicher (2 Fühler, 2-kW-Heizstab)
(Heizstab nur an/aus), 3 Heizkreise und ein Fröling S9 (Holz, nur per Benachrichtigung "Ofen anheizen").
Stromtarif: Octopus Wärmepumpentarif, 02–06 und 12–16 Uhr je 18 ct/kWh, sonst 24 ct.
PV 24,9 kWp mit 30-kWh-Hausbatterie.

Ziel: **so effizient und so günstig wie möglich heizen**. Beides ist gleich gewichtet:
1 kWh Strom kostet im Optimierer 21 Punkte (Energie) plus den Preis in ct.

Architektur und Plan: [Planungsdokument](https://claude.ai/artifact/1M3YcxQZ6GZtU68UyAQvCN)

## Aufbau

| Teil | Wo | Aufgabe |
| --- | --- | --- |
| `homeassistant/packages/ki_heizung.yaml` | Home Assistant | Sicherheitsschicht, Regel-Fallback, Puffer-Kennzahlen, Plan-Empfang mit `valid_until`, Zustand an den Server |
| `server/` | eigener Server (Docker) | Wetter, Octopus-Tarif, Gebäudemodell, MILP-Optimierer (HiGHS), Fahrplan per MQTT |

Grundsatz: **Die KI plant, Home Assistant prüft und schaltet.** Frostschutz, Notkühlung
(Puffer > 88 °C), Übertemperatur, Heizstab-Grenze und Holz-Sperre sind feste
HA-Automationen. Ohne gültigen Plan (`now() >= valid_until`) läuft der Fallback.

## Modelle

* **Gebäude/Räume:** physikalisches 1R1C-Modell, Parameter per SciPy-NNLS aus Daten
  (`server/ki_heizung/rc_model.py`). Extrapoliert physikalisch auch auf starken Frost.
* **Puffer:** Schichtmodell mit Gesamtenergie, Hochtemperatur-Reserve und freier
  Kapazität; Reihen- oder Parallelschaltung (`buffer.py`).
* **Warmwasser:** Duschen werden am Temperaturabfall erkannt; Profil je Wochenstunde,
  wöchentlich nachgelernt (`dhw.py`, `learning.py`). LightGBM folgt, wenn genug Daten da sind.
* **Optimierer:** MILP über 48 h in 15-min-Schritten mit `scipy.optimize.milp` (HiGHS):
  WP an/aus und Leistung, Heizstab, Holz-Abbrand, Strafkosten je Kompressorstart,
  Platz im Puffer für Holz, Legionellen-Hub 60 °C per WP (Heizstab nur Reserve) in der
  besten Zeit. Laden auf hohe Temperatur wird mit dem schlechteren COP bewertet.
  Mit PV-Prognose rechnet er die Strombilanz mit: PV-Überschuss, Hausbatterie und
  Einspeisevergütung (8 ct) als Wert des PV-Stroms. Die Victron-Batterie wird **nicht**
  gesteuert; der Optimierer bildet ihre Eigenregelung nach (entlädt bei Bedarf, lädt jeden
  Überschuss), damit er weiß, wann die WP die Batterie leert.
* **PV-Prognose:** holt der Server mit einem HA-Token direkt aus dem Energie-Dashboard
  (`energy/solar_forecast`, z. B. Victron VRM). **Hausverbrauch** ohne WP und Heizstab wird
  je Wochenstunde gelernt.
* **Entity-IDs** für Hausverbrauch, Batterie-SoC, PV-Leistung und WP-Strom sind Helfer
  (`input_text.ki_heizung_entity_*`) und in der HA-Oberfläche einstellbar.

## Betrieb auf TrueNAS

Steuerung und Simulator laufen zusammen in einem Ubuntu-Container (LXC) auf TrueNAS als
systemd-Dienste; der Simulator hat einen eigenen, nur lokal erreichbaren MQTT-Broker.
Installation mit `deploy/ubuntu/install.sh`, Schritt für Schritt mit allen Befehlen:
[deploy/truenas/ANLEITUNG.md](deploy/truenas/ANLEITUNG.md).

## MQTT-Topics

| Topic | Richtung | Inhalt |
| --- | --- | --- |
| `heizung/state` | HA → Server | Fühler, WP-Zustand, Sperren (`wp_gesperrt_bis`, `holz_sperre`), PV-Prognose, Batterie-SoC, jede Minute |
| `heizung/plan` | Server → HA | ganzer Plan mit Begründungen |
| `heizung/plan/aktuell` | Server → HA | aktueller Schritt mit `valid_until` (retained) |
| `heizung/notify` | Server → HA | "Ofen anheizen" |
| `heizung/heartbeat` | Server → HA | Lebenszeichen |

## Inbetriebnahme

1. Wärmepumpe anbinden: `homeassistant/examples/modbus_waermepumpe.yaml` (Newntide-Register
   aus dem Hersteller-Dokument BP-MODBUS) übernehmen. Vorher HR 6400/6402/6426 auslesen,
   Heizkurve (6426) auf 0 stellen.
2. `homeassistant/packages/ki_heizung.yaml` nach `config/packages/` kopieren,
   Platzhalter-Entities ersetzen (Liste oben in der Datei), HA neu starten.
   "KI-Heizung aktiv" ist aus: HA schaltet noch nichts.
   Werte der WP-Eigenregelung prüfen (Bedienteil/Handbuch) und in den Helfern eintragen:
   Heiz-Hysterese, Stoppabstand, WW-Hysterese, kW je K Spreizung. Damit hält HA die WP im
   Plan-Block am Laufen bzw. stößt das WW-Laden an.
3. Server: `cd server && cp config.example.yaml config.yaml`, anpassen,
   `docker compose up -d`.
4. Tests: `cd server && pip install -e .[dev] && pytest`.

## Phasen

1. Bestandsaufnahme: Entities, Hydraulik, einmalig Volumenströme und Spreizung der
   Heizkreise sowie Aufheizgeschwindigkeit des Puffers durch WP und S9 messen.
2. HA-Paket (dieses Repo) im **Beobachtermodus**: Skript "KI-Heizung: Beobachten starten"
   (Dauer im Helfer "Beobachtermodus Dauer", Standard 4 Wochen). Die KI liest mit, lernt
   Gebäude, Grundlast und Warmwasser und rechnet Pläne; es steuert die Regel (Fallback).
   Am Enddatum schaltet HA auf KI um und schickt eine Nachricht.
3. Daten sammeln, Lernzyklen erlauben, Modelle kalibrieren.
4. KI steuert schrittweise: Warmwasser → Pufferladung (WP + Holz-Nachricht) → zuletzt Einzelräume.
5. Selbstverbesserung: nächtliches Nachtraining, Modellvergleich, Dashboard.
