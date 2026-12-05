# Code-Audit – KI-Heizung

Stand: 2026-12-05  
Basis: Repository-Stand vor Audit-Änderungen `d4f1843724cb8a27702bdeb9c5645af3584433cd`

## Umgesetzte Korrekturen

### 1. Wärmepumpen-Umschaltventil und exklusive Betriebsarten
- Der MILP-Optimierer kann pro Zeitschritt nur Puffer **oder** Warmwasser laden.
- Die aktuelle Ventilposition wird aus Home Assistant übernommen.
- Ein Ventilwechsel erzwingt einen vollständigen vorherigen Verdichter-Aus-Schritt (Stillstandszeit kommt aus HA) und bleibt auch während des Umschalt-Schritts aus. Erst im Folgeschritt darf die Wärmepumpe im neuen Modus starten.
- Ein laufender Verdichter bleibt während seiner modellierten Mindestlaufzeit im bisherigen Modus.
- Der Planner übernimmt den Modus direkt aus der binären Optimierung und leitet ihn nicht mehr aus einem Leistungsvergleich ab.

Das bildet die beschriebene Umschaltung über ein Ventil ab. Die Mindeststillstandszeit ist über `wp_min_off_steps` konfigurierbar; der HA-Zustand liefert die bereits verstrichene Stillstandszeit. Der Beispielwert von einem 15-Minuten-Schritt ist konservativ, aber noch anhand der Newntide-Unterlagen zu bestätigen. Die tatsächliche notwendige Ventil-Laufzeit und eine eventuell längere Verdichter-Nachlauf-/Wartezeit müssen ebenfalls anhand der Herstellerunterlagen geprüft werden. Außerdem ist zu prüfen, ob `switch.wp_warmwasser` die echte Ventil-Endposition rückmeldet oder nur den Schaltbefehl. Bei reiner Befehlsrückmeldung ist ein Endlagensensor die sichere Lösung; ein bestätigter Befehl ist kein Nachweis der mechanischen Ventilposition.

### 2. Hochtemperatur-Puffermodell
Die Positivteil-Funktion `max(E - e_low, 0)` ist jetzt exakt linearisiert. Der Solver kann den Hochtemperaturanteil nicht mehr künstlich manipulieren, um den schlechteren COP zu umgehen.

### 3. Solver- und Komfortsicherheit
- Nur Solverstatus „optimal“ wird akzeptiert. Eine bloße Zwischenlösung nach Zeitlimit wird nicht als Fahrplan veröffentlicht.
- Nicht-endliche Solverwerte werden verworfen.
- Komfort-Unterdeckung über `max_comfort_shortfall_kwh` (Standard 0,25 kWh) führt zum Abbruch der Planung.
- Bei Fehlern wird der alte retained MQTT-Befehl aktiv mit einem abgelaufenen/ungültigen Plan überschrieben.
- Der Server sendet einen Alarm auf `heizung/alert`; Home Assistant benachrichtigt den Betreiber.
- Eine vereinfachte Batterie-Nachbildung wird im Plan ausdrücklich gekennzeichnet.

### 4. Eingabe- und Sensorvalidierung
- Zeitreihenlängen, NaN/Inf, negative Prognosewerte, COP-Werte, Energiegrenzen, WP-Leistungsgrenzen, Speicherverluste, Batterieparameter und Holzparameter werden vor dem Solver geprüft.
- Der Server lehnt unvollständige oder unplausible Puffer-/WW-Fühlerwerte ab.
- Außentemperatur, Verdichterstatus, Ventilposition und Zeitstempel müssen valide sein.
- Der Server erstellt keinen neuen Plan aus einem älteren als 180 Sekunden oder deutlich in der Zukunft liegenden HA-Zustand.
- Ein fehlender Batterie-SoC verhindert eine PV-/Batterie-Optimierung, wenn eine Batterie konfiguriert ist.
- Der Server verlangt zusätzlich das von Home Assistant gemeldete Sensor-Gesundheitssignal und trainiert Lernprofile nicht aus fehlerhaften Messzyklen.
- Puffer-Schichttemperaturen und Volumina werden ebenfalls validiert.

### 5. Home-Assistant-Schutzschicht
- Ein neuer Sensor-Gesundheitsstatus überwacht die neun Puffertemperaturen, WW-Temperaturen, Außentemperatur, Ventilzustand und Verdichterstatus.
- Bei ungültigen Messwerten werden WP-Freigabe und Heizstab ausgeschaltet; es wird eine Meldung ausgelöst.
- Ein ungültiger Sensorstatus sperrt auch den KI-Fahrplan.
- HA prüft zusätzlich Schema-Version, Ablaufzeit und erforderliche Planattribute, bevor ein MQTT-Befehl ausgeführt wird.

### 6. Zeit und Sommer-/Winterzeit
- Eine konfigurierbare IANA-Zeitzone (`timezone: Europe/Berlin`) wird im Beispiel ergänzt.
- Zeitstempel werden in diese Zeitzone überführt.
- Planungsschritte, Tarifserien, Wetter-/PV-Interpolation, Lernprofile, Sperrzeiten und aktuelle Schritte verwenden verstrichene Zeit statt einfacher lokaler Wandzeit.
- Holz-Zeitfenster werden pro Schritt mit dem tatsächlichen lokalen Datum/Uhrzeit berechnet.
- Tests decken die übersprungene und die doppelte Stunde der DST-Umstellung ab.

### 7. Holzabbrand und Zapferkennung
- Ein neuer Holzabbrand darf nicht mehr gestartet werden, wenn seine modellierte Dauer nicht vollständig in den Planungshorizont passt.
- Die Zapferkennung wird nach einer Telemetrielücke von mehr als zehn Minuten oder bei rückwärts laufenden Zeitstempeln zurückgesetzt. So wird eine Messlücke nicht als große Warmwasserzapfung fehlinterpretiert.
- Persistierte Warmwasser- und Hauslast-Lernprofile werden auf Länge, endliche Werte und plausible Grenzen geprüft. Bei beschädigten Profilen startet der Dienst mit neutralen Standardprofilen.

### 8. Physikalische Modell- und Tarifvalidierung
- RC-Modell-Fits prüfen Zeitreihenlängen, endliche Messwerte, Schrittweite und Mindest-Anregung.
- COP-Eingaben werden validiert.
- Tarifpreise und Zeitfenster werden geprüft; die Tarifreihe behandelt DST mit real verstrichener Zeit.

## Noch offen – bewusst nicht ohne Anlagendaten umgesetzt

### Hoch – Restwärme des laufenden Holzabbrands
Das aktuelle HA-Paket meldet nur, ob der Fröling-Ofen brennt. Es meldet keine belastbare Restwärme oder verbleibende Abbranddauer. Eine feste Restwärme zu erfinden wäre gefährlich und könnte die Wärmepumpe zu lange sperren oder den Puffer überladen. Dafür braucht es einen realen Messwert oder ein kalibriertes Abbrandmodell aus Kessel-/Pufferdaten.

### Hoch – unabhängige Hardware-Schutzfunktionen
Die Software ist keine Sicherheitssteuerung. Übertemperatur-, Druck-, Durchfluss-, Frost-, Verdichter- und Heizstab-Schutz müssen in der Wärmepumpe bzw. unabhängiger Hardware erhalten bleiben. Das YAML-Paket ersetzt keine Thermostate, Sicherheitsventile oder Hersteller-Schutzketten.

### Hoch – Ventil- und Verdichterzeiten
Der Code erzwingt einen ausgeschalteten Verdichter während des Ventilwechsels und berücksichtigt die konfigurierte Mindestlaufzeit. Die genaue mechanische Ventil-Laufzeit, Mindeststillstandszeit und herstellerseitige Umschaltsequenz sind nicht bekannt. Diese Zeiten dürfen erst nach Abgleich mit der Newntide-Dokumentation festgelegt werden.

### Mittel – Batterie/PV-Modell
Die Victron-Eigenregelung wird nur näherungsweise abgebildet. Lade-/Entladeleistung, Netzbezug, SoC-Grenzen und Wirkungsgrade müssen mit realen Messwerten validiert werden. `pv_used_kwh` bleibt eine vereinfachte Zuordnung, keine geeichte Messgröße.

### Mittel – Gebäude- und COP-Modell
Die RC-/UA- und Carnot-COP-Modelle sind Startmodelle. Es fehlen echte Kalibrierung, unabhängiger Validierungszeitraum, robuste Ausreißerbehandlung und ein gemessenes Wärmepumpenkennfeld. Die neuen Eingabeprüfungen verhindern schlechte Daten, ersetzen aber keine Modellvalidierung.

### Mittel – Speicherhydraulik und Schichtung
Das Puffermodell ist weiterhin eine aggregierte Schichtnäherung. Reihenfolge, Durchmischung, Fühlerpositionen und reale Wärmeübertragung müssen über Messversuche verifiziert werden.

### Mittel – Warmwasser und Hygiene
Die Zapferkennung aus zwei Fühlern bleibt eine Näherung. Der geplante Legionellenhub ist kein hygienischer Nachweis. Die maßgebliche Temperatur muss am geeigneten Speicherpunkt unabhängig gemessen und die Hygieneanforderung separat erfüllt werden.

### Mittel – Lernprofile
Lernprofile sollten zusätzlich über längere Zeiträume auf Ausreißer, manuelle Eingriffe und Sensorqualität geprüft werden. Die hier umgesetzte Zapferkennungs-Resetlogik reduziert einen Fehlerfall, ist aber keine vollständige Datenqualitäts-Pipeline.

## Tests und Inbetriebnahme

Neue Regressionstests decken ab:
- exklusive Wärmeabnahme und Ventilwechsel nur bei ausgeschaltetem Verdichter,
- Solver-Eingabevalidierung,
- vollständige Holzabbranddauer innerhalb des Horizonts,
- ungültige Sensorwerte und Ventilzustände,
- Sommer-/Winterzeit einschließlich doppelter Stunde,
- RC-, Puffer-, Tarif- und Zapferkennungsvalidierung.

**Wichtig:** Die Tests wurden in dieser Umgebung nicht ausgeführt. Es gab keinen Zugriff auf eine laufende Home-Assistant-Instanz, MQTT, die Newntide-Wärmepumpen, den Fröling-Kessel oder die reale Hydraulik. Vor dem Merge müssen `pytest`, YAML-Konfigurationsprüfung und ein Schattenbetrieb mit echten Messdaten erfolgreich sein.

Dieser Bericht ist keine elektrische, hydraulische, hygienische oder sicherheitstechnische Anlagenabnahme.
