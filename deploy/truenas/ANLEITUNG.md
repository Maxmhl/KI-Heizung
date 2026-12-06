# Steuerung und Simulator in einem Ubuntu-Container auf TrueNAS

Beide laufen zusammen in **einem** Ubuntu-Container (LXC) auf TrueNAS, als normale
systemd-Dienste. Keine TrueNAS-Apps, kein Docker.

| Dienst | was | Broker |
|---|---|---|
| `ki-heizung` | Steuerung der echten Anlage | MQTT-Broker von Home Assistant |
| `mosquitto` | eigener Simulations-Broker, nur `127.0.0.1:1884` | – |
| `ki-sim-server` | KI-Server für den Simulator | Sim-Broker 1884 |
| `ki-sim` | Simulator + Web-Oberfläche `http://<container-ip>:8090` | Sim-Broker 1884 |

Der Simulator spricht **nie** mit dem HA-Broker: sonst würde die echte Anlage die Pläne
aus der Simulation ausführen. Der Sim-Broker lauscht nur im Container selbst.

Ablage im Container:

| Pfad | Inhalt |
|---|---|
| `/opt/ki-heizung` | Repo + Python-Umgebung (`venv`) |
| `/etc/ki-heizung/steuerung.yaml` | Konfiguration der Steuerung |
| `/etc/ki-heizung/sim-server.yaml` | Konfiguration des Sim-KI-Servers (passt schon) |
| `/etc/ki-heizung/sim.env` | Startbefehl des Simulators |
| `/var/lib/ki-heizung/steuerung`, `/var/lib/ki-heizung/sim` | gelernte Daten |
| `/var/lib/ki-heizung/sim-aufzeichnung` | Aufzeichnung des Simulators (für „Daten exportieren“) |
| `/opt/ki-heizung/sim/runs` | Ergebnisse der Simulationsläufe |

## 1. Container auf TrueNAS anlegen

Damit Home Assistant und dein Browser den Container direkt erreichen, bekommt er eine
eigene IP im Heimnetz. Dafür einmalig eine Netzwerkbrücke auf TrueNAS:

1. **Network → Interfaces → Add**: Type **Bridge**, Name `br0`, Bridge Members = deine
   Netzwerkkarte (z. B. `enp3s0`). Die IP von TrueNAS von der Karte auf `br0` umziehen
   (DHCP an `br0` oder dieselbe feste IP), **Test Changes → Save Changes**.
   Achtung: Dabei ist TrueNAS kurz nicht erreichbar; ohne Bestätigen rollt es nach 60 s zurück.
2. **Containers → Configuration → Settings → Default Network → Bridge**: `br0`.
   (Bei „Automatic“ hängt der Container hinter NAT und Port 8090 ist von außen nicht erreichbar.)
3. **Containers → Create New Container**:
   - Name `ki-heizung`, **Autostart** an
   - **Browse Catalog** → `ubuntu` → Version **24.04 (noble)**, Variante *default* → **Select**
   - Pool wählen → **Create**

In TrueNAS 25.04 heißt der Bereich **Instances** statt **Containers**, der Ablauf ist
gleich (dort Typ „Container“ wählen).

4. Container in der Liste anklicken → Karte **Tools** → **Shell**. Alle weiteren Befehle
   laufen in dieser Shell (als root). Die IP des Containers zeigt `hostname -I`.

## 2. Repo holen

Das Repo ist privat. Lege auf GitHub einen Token an: **Settings → Developer settings →
Personal access tokens → Fine-grained tokens → Generate new token**, Repository access
nur `Maxmhl/KI-Heizung`, Permissions **Contents: Read-only**.

```bash
apt update && apt install -y git
git clone -b claude/truenas-container https://github.com/Maxmhl/KI-Heizung.git /opt/ki-heizung
# Benutzername: dein GitHub-Name, Passwort: der Token
git -C /opt/ki-heizung config credential.helper store   # Token für spätere Updates merken
```

Sobald alles in `main` gemergt ist, `-b claude/truenas-container` weglassen
(bzw. später `git -C /opt/ki-heizung checkout main`).

## 3. Installieren

```bash
bash /opt/ki-heizung/deploy/ubuntu/install.sh
```

Das Skript installiert Python, Mosquitto und alle Pakete, legt den Benutzer `ki-heizung`,
die Konfigurationen und die drei Dienste an. Es darf beliebig oft laufen; vorhandene
Dateien in `/etc/ki-heizung` überschreibt es nie. Dauer: wenige Minuten.

## 4. Steuerung einrichten und starten

```bash
nano /etc/ki-heizung/steuerung.yaml
```

Eintragen:
- `mqtt.host`, `username`, `password`: Broker von Home Assistant (Mosquitto-Add-on: IP von HA, Port 1883)
- `homeassistant.url` und `homeassistant.token`: optional, für die PV-Prognose (HA → Profil → Sicherheit → Langzeit-Token)
- `location.lat`/`lon` (Standort fürs Wetter) und die übrigen Werte prüfen

```bash
systemctl enable --now ki-heizung
journalctl -u ki-heizung -f          # Log ansehen, Strg+C beendet nur die Anzeige
```

Läuft es, steht nach dem ersten Zustand von HA im Log `Plan: Horizont ...`.

## 5. Simulator starten

```bash
systemctl enable --now ki-sim-server ki-sim
```

Web-Oberfläche: `http://<container-ip>:8090`. Der Sim-KI-Server plant nach etwa einer
Minute (`journalctl -u ki-sim-server -f` zeigt `Plan: ...`).

Betriebsart wechseln: `nano /etc/ki-heizung/sim.env`, eine `SIM_ARGS`-Zeile aktiv lassen,
dann `systemctl restart ki-sim`.

| `SIM_ARGS` | Betrieb |
|---|---|
| `live mqtt --host 127.0.0.1 --port 1884` | Echtzeit: Simulator spielt Anlage und HA, der Sim-KI-Server plant wie im echten Betrieb. Wetter live von Open-Meteo, ohne Internet automatisch synthetisch. |
| `live mqtt --host 127.0.0.1 --port 1884 --wetter synthetisch` | wie oben, immer synthetisches Wetter |
| `web --host 0.0.0.0 --port 8090` | Zeitraffer-Szenarien in der Web-Oberfläche; `ki-sim-server` wird dafür nicht gebraucht (`systemctl stop ki-sim-server`) |

Einzelne Läufe von Hand (ohne Dienst):

```bash
cd /opt/ki-heizung/sim
sudo -u ki-heizung /opt/ki-heizung/venv/bin/python -m ki_sim szenarien
sudo -u ki-heizung /opt/ki-heizung/venv/bin/python -m ki_sim lauf winterwoche
sudo -u ki-heizung /opt/ki-heizung/venv/bin/python -m ki_sim vergleich winterwoche
```

Ergebnisse landen in `/opt/ki-heizung/sim/runs`.

Messdaten exportieren: in der Web-Oberfläche **Daten exportieren** (ZIP mit Verlauf,
KI-Plänen, Protokoll, Kennzahlen) oder direkt `http://<container-ip>:8090/api/export`.
Auf der Kommandozeile:

```bash
cd /opt/ki-heizung/sim
sudo -u ki-heizung /opt/ki-heizung/venv/bin/python -m ki_sim export --daten /var/lib/ki-heizung/sim-aufzeichnung \
  --server-daten /var/lib/ki-heizung/sim --aus /opt/ki-heizung/sim/runs/export.zip
```

## 6. Updates

```bash
bash /opt/ki-heizung/deploy/ubuntu/update.sh
```

Holt den neuesten Stand, installiert Pakete nach und startet die laufenden Dienste neu.
Deine Konfigurationen bleiben.

## 7. Nützliche Befehle

```bash
systemctl status ki-heizung ki-sim-server ki-sim mosquitto   # Zustand aller Dienste
journalctl -u ki-heizung -n 100 --no-pager                    # letzte 100 Logzeilen
systemctl restart ki-heizung                                  # nach Änderung der Konfiguration
systemctl stop ki-sim ki-sim-server                           # Simulator aus
systemctl disable --now ki-sim ki-sim-server                  # Simulator dauerhaft aus
hostname -I                                                   # IP des Containers
```

Sicherung: Konfiguration und gelernte Daten liegen in `/etc/ki-heizung` und
`/var/lib/ki-heizung`. Wer sie außerhalb des Containers haben will, legt auf TrueNAS ein
Dataset an und bindet es im Container unter **Filesystem Devices → Add** ein, z. B. als
`/var/lib/ki-heizung` (vor `install.sh`; Rechte für `truenas_container_unpriv_root` setzen).
