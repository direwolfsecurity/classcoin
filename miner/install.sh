#!/usr/bin/env bash
# Install the ClassCoin miner on a Raspberry Pi (Pi 3, 4, 5 or Zero 2 W).
#
# Copy miner.py, install.sh and classcoin-miner.service into one folder
# on the Pi, then run:   sudo bash install.sh
#
# No questions asked if you set these first:
#   sudo POOL=10.0.0.5:3333 RIG_ID=pi03 RIG_KEY=... RIG_CLASS=dedicated bash install.sh
#
# A Pi with a small screen (goodtft LCD-show and others) also shows the mining
# status on it, if screen.py and classcoin-screen.service are in the folder.
# The desktop is turned off for that. You can choose:
#   SCREEN=auto   use a screen if there is one (default; never on a city rig)
#   SCREEN=on     use it on a city rig too
#   SCREEN=off    do not use it, and give the desktop back
# SCREEN_ONLY=1 sets up just the screen, on a Pi that is not a rig yet. It
# shows the Pi's address until somebody runs a join line.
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
NEEDED="miner.py classcoin-miner.service"
if [[ "${SCREEN_ONLY:-}" == 1 ]]; then NEEDED="screen.py classcoin-screen.service"; fi
for f in $NEEDED; do
  if [[ ! -f "$HERE/$f" ]]; then
    echo "Missing $HERE/$f. Put it next to install.sh."; exit 1
  fi
done
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
  echo "This Pi needs Python 3.9 or newer."; exit 1
fi

SCREEN="${SCREEN:-auto}"
if [[ "$SCREEN" != "auto" && "$SCREEN" != "on" && "$SCREEN" != "off" ]]; then
  echo "SCREEN must be auto, on or off."; exit 1
fi

# ---- Small screen (kiosk mode) ----
# What the Pi did before we took the screen, so SCREEN=off can put it back.
BEFORE=/etc/classcoin/before-screen

screen_on() {
  local kind="$1"
  if [[ ! -f "$BEFORE" ]]; then
    { systemctl get-default
      systemctl is-enabled getty@tty1.service 2>/dev/null || true; } > "$BEFORE"
  fi
  install -o root -g root -m 0644 "$HERE/screen.py" "$APP_DIR/screen.py"
  install -o root -g root -m 0644 "$HERE/classcoin-screen.service" /etc/systemd/system/
  printf 'SCREEN_KIND=%s\nPOOL=%s\n' "$kind" "$POOL" > /etc/classcoin/screen.env
  systemctl daemon-reload
  # Start without the desktop from now on. The miner gets that CPU and memory.
  systemctl set-default multi-user.target >/dev/null 2>&1
  systemctl disable getty@tty1.service >/dev/null 2>&1 || true
  systemctl enable classcoin-screen >/dev/null 2>&1
}

find_screen() {
  if [[ -f "$HERE/screen.py" && -f "$HERE/classcoin-screen.service" && "$SCREEN" != "off" ]]; then
    python3 "$HERE/screen.py" --find || true
  fi
}

make_user_and_folders() {
  if ! id classcoin &>/dev/null; then
    useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin classcoin
  fi
  install -d -o root -g root -m 0755 "$APP_DIR"
  # Settings folder: only root can read it (systemd reads it before starting).
  install -d -o root -g root -m 0700 /etc/classcoin
}

screen_off() {
  [[ -f "$BEFORE" ]] || return 0
  systemctl disable --now classcoin-screen >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/classcoin-screen.service /etc/classcoin/screen.env "$APP_DIR/screen.py"
  systemctl daemon-reload
  systemctl set-default "$(sed -n 1p "$BEFORE")" >/dev/null 2>&1
  if [[ "$(sed -n 2p "$BEFORE")" == enabled ]]; then
    systemctl enable getty@tty1.service >/dev/null 2>&1 || true
  fi
  rm -f "$BEFORE"
  echo "The small screen is back to normal. Restart the Pi to see it: sudo reboot"
}

# ---- Only the screen (a Pi that is not a rig yet) ----
if [[ "${SCREEN_ONLY:-}" == 1 ]]; then
  KIND="$(find_screen)"
  if [[ -z "$KIND" ]]; then
    echo "No small screen found on this Pi, so there is nothing to set up yet."
    echo "Install the screen's driver first (for example LCD-show), then run this again."
    exit 1
  fi
  make_user_and_folders
  screen_on "$KIND"
  echo "Done. From now on this Pi starts with the status screen, and the desktop is off."
  echo "To make it a rig, run a join line from the instructor."
  systemctl restart --no-block classcoin-screen
  exit 0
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
make_user_and_folders
# miner.py is owned by root, so the classcoin user cannot change its own code.
install -o root -g root -m 0644 "$HERE/miner.py" "$APP_DIR/miner.py"
install -d -o classcoin -g classcoin -m "$FLAGS_MODE" "$FLAGS_DIR"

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

# ---- Small screen: use it, leave it, or give it back ----
KIND="$(find_screen)"
if [[ "$SCREEN" == "off" ]]; then
  screen_off
elif [[ -z "$KIND" ]]; then
  if [[ "$SCREEN" == "on" ]]; then echo "No small screen found on this Pi."; fi
elif [[ "$RIG_CLASS" == "city" && "$SCREEN" != "on" ]]; then
  # A city Pi may already show something important. Never take its screen.
  echo "This city rig has a screen. We leave it alone. To use it: SCREEN=on"
  KIND=""
else
  screen_on "$KIND"
fi

echo
echo "Installed. Rig $RIG_ID ($RIG_CLASS) mining to $POOL."
echo "Watch it:   journalctl -u classcoin-miner -f"
echo "Stop it:    sudo systemctl stop classcoin-miner"
echo "Flags go in $FLAGS_DIR (file name = player alias, content = flag token)."
if [[ -n "$KIND" ]]; then
  echo "This Pi has a small screen. It now shows the mining status, and the desktop is off."
  echo "Undo that:  run the install again with SCREEN=off"
  # Last step: this closes the desktop, and any terminal window that is open on it.
  systemctl restart --no-block classcoin-screen
fi
