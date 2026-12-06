# KI-Heizung auf TrueNAS SCALE

Zwei Apps, beide als "Custom App" per YAML:

| App | Inhalt | Zugriff |
| --- | --- | --- |
| `ki-heizung` | KI-Server, spricht mit dem MQTT-Broker von Home Assistant | keine Ports |
| `ki-heizung-sim` | eigener Broker, eigener KI-Server, Simulator mit Web-Oberfläche | `http://<truenas-ip>:8090` |

Die Simulator-App hat absichtlich einen eigenen Broker. Hinge sie am Broker von Home Assistant,
würde die echte Anlage die Pläne aus der Simulation ausführen.

Voraussetzungen: TrueNAS SCALE 24.10 oder neuer (Apps laufen dort mit Docker), unter
**Apps** ist ein Pool für Apps gewählt. Überall unten steht `tank` für deinen Pool: ersetze es.

---

## 1. Images bauen (einmalig und nach jedem Update)

Die Images baut GitHub und legt sie privat in deiner Container-Registry ab
(`ghcr.io/maxmhl/ki-heizung-server` und `ghcr.io/maxmhl/ki-heizung-sim`).

Das passiert automatisch bei jedem Push auf `main` und, bis alles gemergt ist, auf
`claude/truenas-container`. Kontrolle: GitHub -> Repository **KI-Heizung** -> **Actions** ->
**Container-Images**, beide Jobs müssen grün sein (rund 3 Minuten). Sobald der Workflow in
`main` liegt, kannst du ihn dort auch per **Run workflow** von Hand starten.

Diese Läufe setzen den Tag `latest`. Den ziehen die Apps.

## 2. Zugang von TrueNAS zur Registry

Die Images sind privat. TrueNAS braucht dafür einen Lese-Token.

1. GitHub -> Profilbild -> **Settings** -> **Developer settings** -> **Personal access tokens**
   -> **Tokens (classic)** -> **Generate new token (classic)**.
   Haken nur bei **read:packages**, Ablaufdatum nach Wunsch. Token kopieren.
2. TrueNAS -> **System** -> **Shell** (oder per SSH als root), dann:

```bash
docker login ghcr.io -u Maxmhl
# Passwort: den Token einfügen
docker pull ghcr.io/maxmhl/ki-heizung-server:latest
docker pull ghcr.io/maxmhl/ki-heizung-sim:latest
```

Zusätzlich die Registry in der Oberfläche eintragen, damit TrueNAS beim Installieren und
Aktualisieren selbst ziehen kann: **Apps** -> **Configuration** -> **Manage Container Image
Registries** -> **Add**: URI `https://ghcr.io`, Benutzer `Maxmhl`, Passwort = Token.
(Je nach TrueNAS-Version heißt der Menüpunkt leicht anders.)

## 3. Ordner und Konfiguration anlegen

In der TrueNAS-Shell:

```bash
POOL=tank   # <- deinen Pool eintragen

# Steuerung
mkdir -p /mnt/$POOL/apps/ki-heizung/data
docker run --rm --entrypoint cat ghcr.io/maxmhl/ki-heizung-server:latest /app/config.example.yaml \
  > /mnt/$POOL/apps/ki-heizung/config.yaml

# Simulator
mkdir -p /mnt/$POOL/apps/ki-heizung-sim/runs
docker run --rm --entrypoint cat ghcr.io/maxmhl/ki-heizung-sim:latest /app/sim-server-config.example.yaml \
  > /mnt/$POOL/apps/ki-heizung-sim/server-config.yaml
```

Dann die Steuerungs-Konfiguration anpassen:

```bash
nano /mnt/$POOL/apps/ki-heizung/config.yaml
```

Mindestens diese Stellen:

| Abschnitt | Was eintragen |
| --- | --- |
| `mqtt.host`, `username`, `password` | IP von Home Assistant und ein HA-Benutzer für den Mosquitto-Broker |
| `homeassistant.url`, `token` | `http://<ha-ip>:8123` und ein Langzeit-Token (HA -> Profil -> Sicherheit), für die PV-Prognose |
| `location.lat`, `lon` | dein Standort für die Wettervorhersage |

Speichern mit `Strg+O`, `Enter`, beenden mit `Strg+X`. Die Simulator-Konfiguration passt so,
wie sie ist.

## 4. Steuerung installieren

TrueNAS -> **Apps** -> **Discover Apps** -> Menü (⋮) oben rechts -> **Install via YAML**.
Name: `ki-heizung`. Diesen Inhalt einfügen (`tank` ersetzen) und **Save**:

```yaml
services:
  ki-heizung:
    image: ghcr.io/maxmhl/ki-heizung-server:latest
    container_name: ki-heizung
    restart: unless-stopped
    environment:
      TZ: Europe/Berlin
    volumes:
      - /mnt/tank/apps/ki-heizung/config.yaml:/app/config.yaml:ro
      - /mnt/tank/apps/ki-heizung/data:/app/data
```

Prüfen (Shell):

```bash
docker logs -f ki-heizung
```

Erwartet: `Noch kein Zustand von HA`, bis das HA-Paket läuft. Danach alle 15 Minuten
`Plan: ...`. In HA bleibt der Schattenmodus an, bis du der KI das Steuern erlaubst.

## 5. Simulator installieren

Wieder **Install via YAML**, Name: `ki-heizung-sim`, Inhalt (`tank` ersetzen):

```yaml
services:
  sim-mqtt:
    image: eclipse-mosquitto:2
    container_name: ki-sim-mqtt
    restart: unless-stopped
    command: ["mosquitto", "-c", "/mosquitto-no-auth.conf"]

  sim-server:
    image: ghcr.io/maxmhl/ki-heizung-server:latest
    container_name: ki-sim-server
    restart: unless-stopped
    environment:
      TZ: Europe/Berlin
    volumes:
      - /mnt/tank/apps/ki-heizung-sim/server-config.yaml:/app/config.yaml:ro
    depends_on: [sim-mqtt]

  sim:
    image: ghcr.io/maxmhl/ki-heizung-sim:latest
    container_name: ki-sim
    restart: unless-stopped
    environment:
      TZ: Europe/Berlin
    command: ["live", "mqtt", "--host", "sim-mqtt"]
    ports:
      - "8090:8090"
    volumes:
      - /mnt/tank/apps/ki-heizung-sim/runs:/app/sim/runs
    depends_on: [sim-mqtt, sim-server]
```

Dann im Browser: `http://<truenas-ip>:8090`.

Zwei Betriebsarten des Simulators, umschaltbar über die Zeile `command`:

| `command` | Was passiert |
| --- | --- |
| `["live", "mqtt", "--host", "sim-mqtt"]` | Echtzeit: Simulator spielt Anlage und HA, der KI-Server im selben App-Stack plant wie im echten Betrieb. Holt das Live-Wetter von Open-Meteo; ist es nicht erreichbar, nimmt er mit Warnung synthetisches Wetter. |
| `["live", "mqtt", "--host", "sim-mqtt", "--wetter", "synthetisch"]` | wie oben, aber ohne Internetzugriff fürs Wetter |
| `["web"]` | schnelle Szenario-Läufe (Winterwoche, Kältewelle …) im Zeitraffer, Auswahl in der Oberfläche |

Ändern: **Apps** -> `ki-heizung-sim` -> **Edit** -> YAML anpassen -> **Save**.

## 6. Aktualisieren

1. Neuen Stand auf `main` pushen (oder den Workflow **Container-Images** von Hand starten) und
   warten, bis er grün ist.
2. In TrueNAS:

```bash
docker pull ghcr.io/maxmhl/ki-heizung-server:latest
docker pull ghcr.io/maxmhl/ki-heizung-sim:latest
```

3. **Apps** -> App auswählen -> **Restart** (oder **Edit** -> **Save**), damit sie mit dem neuen
   Image startet.

## 7. Nützliche Befehle

```bash
docker ps --filter name=ki-                    # laufen alle Container?
docker logs --tail 100 ki-heizung              # Logs der Steuerung
docker logs --tail 100 ki-sim-server           # Logs des KI-Servers im Simulator
docker logs --tail 100 ki-sim                  # Logs des Simulators
docker exec ki-sim-mqtt mosquitto_sub -t 'heizung/#' -v   # MQTT im Simulator mitlesen (Strg+C beendet)
ls /mnt/tank/apps/ki-heizung/data              # gelernte Profile und Protokolle der Steuerung
```

## Ohne GitHub-Registry (Alternative)

Wenn du die Images lieber direkt auf TrueNAS baust, in der Shell:

```bash
POOL=tank
cd /mnt/$POOL/apps
# git läuft hier als Container, weil TrueNAS kein eigenes git mitbringen muss.
# TOKEN = GitHub-Token mit Leserecht auf das Repository (Scope "repo")
TOKEN=ghp_...
docker run --rm -v "$PWD":/git alpine/git clone -b claude/truenas-container \
  https://Maxmhl:$TOKEN@github.com/Maxmhl/KI-Heizung.git ki-heizung-src
cd ki-heizung-src
docker build -t ghcr.io/maxmhl/ki-heizung-server:latest server
docker build -t ghcr.io/maxmhl/ki-heizung-sim:latest -f sim/Dockerfile .
```

Danach weiter mit Schritt 3. Updates: im Ordner `ki-heizung-src`
`docker run --rm -v "$PWD":/git alpine/git pull`, dann die beiden `docker build` erneut und
die Apps neu starten.
