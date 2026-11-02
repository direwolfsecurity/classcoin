#!/usr/bin/env bash
# Install the ClassCoin miner on a Raspberry Pi (Pi 3, 4, 5 or Zero 2 W).
#
# Copy miner.py, install.sh and classcoin-miner.service into one folder
# on the Pi, then run:   sudo bash install.sh
#
# No questions asked if you set these first:
#   sudo POOL=10.0.0.5:3333 RIG_ID=pi03 RIG_KEY=... RIG_CLASS=dedicated bash install.sh
#
# Safe to run again (for example, to change the key or update miner.py).
set -euo pipefail

APP_DIR="/opt/classcoin"
FLAGS_DIR="$APP_DIR/flags"
# Who may write flag files. 0755 = only the classcoin user (students must
# break in to plant a flag). The instructor decides; see rules_of_engagement.md.
FLAGS_MODE="0755"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash $0"; exit 1
fi
for f in miner.py classcoin-miner.service; do
  if [[ ! -f "$HERE/$f" ]]; then
    echo "Missing $HERE/$f. Put it next to install.sh."; exit 1
  fi
done
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
  echo "This Pi needs Python 3.9 or newer."; exit 1
fi

# ---- Settings ----
if [[ -z "${POOL:-}" ]]; then
  read -r -p "Server address (like 10.0.0.5 or 10.0.0.5:3333): " POOL
fi
[[ "$POOL" == *:* ]] || POOL="$POOL:3333"
if [[ -z "${RIG_ID:-}" ]]; then
  read -r -p "Rig id (like pi03): " RIG_ID
fi
if [[ ! "$RIG_ID" =~ ^[a-z0-9][a-z0-9-]{0,19}$ ]]; then
  echo "Rig id must be a-z, 0-9 and -, at most 20 characters."; exit 1
fi
if [[ -z "${RIG_KEY:-}" ]]; then
  read -r -s -p "Rig key (from the instructor): " RIG_KEY; echo
fi
if [[ ${#RIG_KEY} -lt 16 || "$RIG_KEY" =~ [[:space:]] ]]; then
  echo "Rig key must be at least 16 characters with no spaces."; exit 1
fi
if [[ -z "${RIG_CLASS:-}" ]]; then
  read -r -p "Rig class, dedicated or city [dedicated]: " RIG_CLASS
  RIG_CLASS="${RIG_CLASS:-dedicated}"
fi
if [[ "$RIG_CLASS" != "dedicated" && "$RIG_CLASS" != "city" ]]; then
  echo "Rig class must be dedicated or city."; exit 1
fi

# ---- User and files ----
if ! id classcoin &>/dev/null; then
  useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin classcoin
fi
install -d -o root -g root -m 0755 "$APP_DIR"
# miner.py is owned by root, so the classcoin user cannot change its own code.
install -o root -g root -m 0644 "$HERE/miner.py" "$APP_DIR/miner.py"
install -d -o classcoin -g classcoin -m "$FLAGS_MODE" "$FLAGS_DIR"

# Settings file: only root can read it (systemd reads it before starting).
install -d -o root -g root -m 0700 /etc/classcoin
umask 077
cat > /etc/classcoin/miner.env <<ENV
POOL=$POOL
RIG_ID=$RIG_ID
RIG_CLASS=$RIG_CLASS
CLASSCOIN_RIG_KEY=$RIG_KEY
ENV
umask 022

# ---- Service ----
install -o root -g root -m 0644 "$HERE/classcoin-miner.service" /etc/systemd/system/
DROPIN=/etc/systemd/system/classcoin-miner.service.d
if [[ "$RIG_CLASS" == "city" ]]; then
  install -d -m 0755 "$DROPIN"
  printf '[Service]\n# City rig: never more than one core, no matter what.\nCPUQuota=100%%\n' \
    > "$DROPIN/city.conf"
else
  rm -f "$DROPIN/city.conf"
fi
systemctl daemon-reload
systemctl enable classcoin-miner
systemctl restart classcoin-miner

echo
echo "Installed. Rig $RIG_ID ($RIG_CLASS) mining to $POOL."
echo "Watch it:   journalctl -u classcoin-miner -f"
echo "Stop it:    sudo systemctl stop classcoin-miner"
echo "Flags go in $FLAGS_DIR (file name = player alias, content = flag token)."
