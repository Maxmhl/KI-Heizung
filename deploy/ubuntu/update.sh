#!/usr/bin/env bash
# Holt den neuesten Stand, installiert neu und startet laufende Dienste neu.
# Aufruf als root:   bash /opt/ki-heizung/deploy/ubuntu/update.sh
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
git -C "$REPO" pull --ff-only
bash "$REPO/deploy/ubuntu/install.sh"
for s in ki-heizung ki-sim-server ki-sim; do
  systemctl is-active --quiet "$s" && systemctl restart "$s" && echo "neu gestartet: $s"
done
true
