#!/usr/bin/env bash
# Installiert KI-Heizung-Steuerung und Simulator in einem Ubuntu-Container (TrueNAS Instance / LXC).
# Aufruf als root aus dem geklonten Repo:   bash deploy/ubuntu/install.sh
# Mehrfach ausführbar: vorhandene Konfigurationen in /etc/ki-heizung werden nie überschrieben.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
ETC=/etc/ki-heizung
VAR=/var/lib/ki-heizung
VENV="$REPO/venv"
USR=ki-heizung

[ "$(id -u)" -eq 0 ] || { echo "Bitte als root ausführen (sudo bash $0)"; exit 1; }

echo "== Pakete"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip mosquitto tzdata ca-certificates
timedatectl set-timezone Europe/Berlin 2>/dev/null || ln -sf /usr/share/zoneinfo/Europe/Berlin /etc/localtime

echo "== Benutzer und Ordner"
id "$USR" >/dev/null 2>&1 || useradd --system --home "$VAR" --shell /usr/sbin/nologin "$USR"
install -d -o "$USR" -g "$USR" "$VAR" "$VAR/steuerung" "$VAR/sim" "$VAR/sim-aufzeichnung" "$REPO/sim/runs"
install -d -m 750 -g "$USR" "$ETC"

echo "== Python-Umgebung ($VENV)"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -e "$REPO/server" -e "$REPO/sim"

echo "== Eigener Simulations-Broker (nur 127.0.0.1:1884, getrennt vom HA-Broker)"
cat > /etc/mosquitto/conf.d/ki-sim.conf <<CONF
# Nur für den Simulator: lauscht ausschließlich lokal, nicht im Netz.
listener 1884 127.0.0.1
allow_anonymous true
CONF

echo "== Konfigurationen"
if [ ! -f "$ETC/steuerung.yaml" ]; then
  sed "s#^data_dir:.*#data_dir: $VAR/steuerung#" "$REPO/server/config.example.yaml" > "$ETC/steuerung.yaml"
  echo "   neu: $ETC/steuerung.yaml  (MQTT-Zugang zum HA-Broker eintragen!)"
fi
if [ ! -f "$ETC/sim-server.yaml" ]; then
  sed -e "s#^  host: sim-mqtt#  host: 127.0.0.1#" -e "s#^  port: 1883#  port: 1884#" \
      -e "s#^data_dir:.*#data_dir: $VAR/sim#" \
      -e "s#Simulator-App auf TrueNAS#Simulator im Ubuntu-Container#" \
      -e "s#Ablegen als .*#Liegt in $ETC/sim-server.yaml.#" \
      -e "s#Broker ist der eigene Simulations-Broker sim-mqtt#Broker ist der eigene Simulations-Broker 127.0.0.1:1884#" \
      "$REPO/deploy/truenas/sim-server-config.yaml" > "$ETC/sim-server.yaml"
  echo "   neu: $ETC/sim-server.yaml"
fi
if [ ! -f "$ETC/sim.env" ]; then
  cat > "$ETC/sim.env" <<CONF
# Startbefehl des Simulators (nach Änderung: systemctl restart ki-sim)
# Echtzeit gegen den Sim-KI-Server über den eigenen Broker:
SIM_ARGS=live mqtt --host 127.0.0.1 --port 1884
# ohne Internet fürs Wetter:
#SIM_ARGS=live mqtt --host 127.0.0.1 --port 1884 --wetter synthetisch
# Zeitraffer-Szenarien in der Web-Oberfläche (ohne Sim-KI-Server):
#SIM_ARGS=web --host 0.0.0.0 --port 8090
CONF
fi
chgrp "$USR" "$ETC"/*; chmod 640 "$ETC"/*

echo "== systemd-Dienste"
cat > /etc/systemd/system/ki-heizung.service <<UNIT
[Unit]
Description=KI-Heizung Steuerung (echte Anlage, HA-Broker)
After=network-online.target
Wants=network-online.target

[Service]
User=$USR
WorkingDirectory=$VAR/steuerung
Environment=PYTHONUNBUFFERED=1 TZ=Europe/Berlin
ExecStart=$VENV/bin/python -m ki_heizung.service --config $ETC/steuerung.yaml
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/ki-sim-server.service <<UNIT
[Unit]
Description=KI-Heizung KI-Server für den Simulator (Sim-Broker 1884)
After=mosquitto.service
Requires=mosquitto.service

[Service]
User=$USR
WorkingDirectory=$VAR/sim
Environment=PYTHONUNBUFFERED=1 TZ=Europe/Berlin
ExecStart=$VENV/bin/python -m ki_heizung.service --config $ETC/sim-server.yaml
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/ki-sim.service <<UNIT
[Unit]
Description=KI-Heizung Simulator mit Web-Oberfläche (Port 8090)
After=mosquitto.service ki-sim-server.service
Requires=mosquitto.service

[Service]
User=$USR
WorkingDirectory=$REPO/sim
Environment=PYTHONUNBUFFERED=1 TZ=Europe/Berlin
# Dauerhafte Aufzeichnung je Lauf (übersteht Neustarts) und Server-Daten für "Daten exportieren"
Environment=KI_SIM_DATEN=$VAR/sim-aufzeichnung KI_SIM_SERVER_DATEN=$VAR/sim
EnvironmentFile=$ETC/sim.env
ExecStart=$VENV/bin/python -m ki_sim \$SIM_ARGS
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable mosquitto >/dev/null 2>&1 || true
systemctl restart mosquitto

echo
echo "Fertig. Nächste Schritte:"
echo "  nano $ETC/steuerung.yaml                  # HA-Broker, Token, Standort"
echo "  systemctl enable --now ki-heizung         # Steuerung"
echo "  systemctl enable --now ki-sim-server ki-sim   # Simulator, Web: http://<container-ip>:8090"
