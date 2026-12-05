# Code-Audit – KI-Heizung

Stand: 2026-12-05  
Geprüfter Basis-Commit: `d4f1843724cb8a27702bdeb9c5645af3584433cd`

## Änderungen in diesem Branch

### 1. WP-Modus exklusiv gemacht (behoben)
Der MILP-Optimierer konnte bisher gleichzeitig positive Wärmeleistungen für Puffer und Warmwasser planen. Der Planner gibt später aber nur einen einzigen hydraulischen Modus aus. Dadurch konnte ein Teil der berechneten Wärmeleistung einem Verbraucher zugeordnet werden, den die Wärmepumpe in diesem Schritt tatsächlich nicht bedient.

Der Optimierer hat jetzt eine binäre Modusvariable je Zeitschritt. Die Pufferleistung ist nur im Puffermodus und die WW-Leistung nur im WW-Modus zulässig. Die Gesamtleistung und Mindestleistung der WP bleiben gekoppelt. Zwei Regressionstests decken das ab.

**Annahme, die vor Inbetriebnahme bestätigt werden muss:** Die reale Hydraulik/WP-Regelung kann pro 15-Minuten-Schritt tatsächlich nur einen dieser beiden Modi bedienen. Falls beide Speicher gleichzeitig geladen werden können, muss das Modell stattdessen die reale Umschaltung und Leistungsaufteilung abbilden.

### 2. Hochtemperatur-Anteil im Puffermodell korrigiert (behoben)
Bisher war `hiE` nur nach unten durch `E - e_low` begrenzt. Da der Solver `hiE` beliebig groß wählen durfte, konnte er den Zuwachs `inc` klein bzw. null halten und damit den COP-Nachteil der Hochtemperatur-Ladung umgehen.

Die Positivteil-Funktion `max(E - e_low, 0)` wird jetzt mit einer Binärvariable exakt linearisiert. Damit kann der Optimierer den Hochtemperatur-Anteil nicht mehr künstlich manipulieren.

## Weitere Audit-Feststellungen – noch offen

### Hoch – Sicherheits- und Anlagenvalidierung
- Die KI darf keine Schutzfunktion ersetzen. Frostschutz, Übertemperatur, Druck-/Durchfluss-/Verdichter-Schutz, Heizstab-Begrenzung und sichere Rückfallebene müssen unabhängig in der Anlagenregelung bleiben.
- MQTT-Nachrichten sollten neben `valid_until` auch Schema-/Versionsprüfung, Plausibilitätsgrenzen und eine eindeutige Anlagen-/Quellenkennung erhalten. Veraltete oder fehlerhafte Zustände dürfen nicht zu Stellbefehlen führen.
- Fehlende/unplausible Fühlerwerte müssen als eigener Fehlerzustand behandelt werden. Ein pauschaler Zahlen-Fallback wie `float(0)` kann einen Sensorfehler als reale Temperatur von 0 °C tarnen.
- Vor aktiver Regelung sind alle HA-Entitäten, Stellbefehle und Modbus-Register anhand der konkreten Wärmepumpen-Dokumentation und der realen Hydraulik zu verifizieren.

### Hoch – Solverstatus und Komfortverletzung
- `milp` liefert auch bei Zeitlimit unter Umständen eine zulässige Zwischenlösung. Der Code akzeptiert grundsätzlich jedes `res.x != None`; es fehlt eine explizite Policy für `res.success`, Status, MIP-Gap und maximale Komfortverletzung.
- `comfort_shortfall_kwh` wird berechnet, aber die Service-/HA-Schicht muss diesen Wert sichtbar alarmieren und darf einen Plan mit erheblicher Unterdeckung nicht unkritisch ausführen.
- Empfehlung: Plan nur veröffentlichen, wenn Lösung zulässig, Status akzeptiert, Variablen endlich/plausibel und Komfortverletzung unter konfigurierter Grenze. Sonst Fallback beibehalten und Alarm publizieren.

### Hoch – Holzmodell
- Ein bereits laufender Holzabbrand wird nur als Sperre für einen neuen Start modelliert. Die noch zu erwartende Restwärme eines laufenden Abbrands fehlt im Anfangszustand.
- Ein Abbrand nahe dem Horizontende wird energetisch abgeschnitten, obwohl der volle Brennstoff-/Komfortpreis angesetzt wird. Besser: Abbrand vollständig über den Horizont hinaus modellieren oder Startzeitpunkte sperren, die nicht vollständig im Horizont liegen.
- Abbranddauer und Wärmeleistung sind stark vereinfacht; Messdaten zu realer Kesselleistung, Pufferladung und Ausbrand sollten das Modell kalibrieren.

### Mittel – Eingabevalidierung und Zeit
- Vor dem Solver sollten alle Zeitreihen exakt auf Länge N, endlich und mit physikalisch sinnvollen Wertebereichen geprüft werden (COP > 1, Leistung/Preise/SOC nicht negativ, Wirkungsgrade 0..1, positive Schrittweite).
- `horizon_h / step_h` muss ganzzahlig sein. Sonst wird stillschweigend abgeschnitten.
- Zeitstempel müssen einheitliche Zeitzonen haben. Lokale Sommer-/Winterzeit, doppelte bzw. fehlende Stunden und naive Zeitstempel sollten explizit getestet werden.
- `start_hour` für das Holzfenster berücksichtigt keine Datums-/DST-Semantik; das ist für Tagesgrenzen und Zeitumstellungen relevant.

### Mittel – Physikalische Modellgüte
- Das 1R1C-Modell nutzt eine einfache Vorwärtsdifferenz und NNLS. Es fehlen robuste Filterung von Ausreißern, Mindestdatenqualität, Parametergrenzen/Plausibilitätsprüfung und Validierung auf einem getrennten Zeitraum.
- Das Haus-UA-Modell und COP-Carnot-Schätzer sind Startmodelle, keine belastbaren Anlagenkennfelder. COP muss gegen gemessene elektrische und thermische Energie über Außen-/Vorlauf-Temperatur kalibriert werden.
- Das Puffermodell aggregiert die Speicherenergie. Schichtung, reale Fühlerpositionen, Durchmischung und hydraulische Reihenfolge sollten durch Messversuche verifiziert werden.

### Mittel – Batterie/PV
- Die Batterie-Eigenregelung wird nur für einen begrenzten Zeitraum exakt nachgebildet; danach ist die Optimierung eine Näherung. Die vereinfachte Ersatzrechnung kann optimistischer sein als die reale Victron-Regelung.
- Die Zuordnung von Netzstrom zu Heizstrom in `pv_used_kwh` ist ausdrücklich vereinfacht und sollte nicht als geeichte Messgröße verwendet werden.
- PV-/Hauslast-Prognosefehler und Batterie-Leistungsgrenzen müssen in Sensitivitätstests berücksichtigt werden.

### Mittel – Warmwasser/Lernen
- Die Zapferkennung leitet Energie aus zwei Temperaturfühlern ab; das ist nur eine Näherung und kann bei Schichtverschiebung/Ladebetrieb Zapfungen falsch bewerten.
- Legionellen-Hub ist eine Planungsannahme, kein hygienischer Nachweis. Die tatsächliche Temperatur am maßgeblichen Speicherpunkt und die geltenden Anforderungen müssen unabhängig überwacht und dokumentiert werden.
- Lernprofile sollten nur aus plausiblen, vollständig erfassten Messzyklen aktualisiert werden; Sensor-Ausfälle und manuelle Eingriffe müssen Trainingsdaten markieren.

## Verifikation / Grenzen dieses Audits
- Der Code wurde statisch anhand des oben genannten Commits gelesen.
- Die Änderungen wurden in einem separaten Branch vorgenommen.
- Die Tests wurden hier nicht ausgeführt; es wurde weder eine echte Wärmepumpe noch die Home-Assistant-/MQTT-Anlage angesprochen.
- Das Audit ist keine elektrische, hydraulische, hygienische oder sicherheitstechnische Anlagenabnahme.
