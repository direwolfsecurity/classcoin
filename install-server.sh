#!/usr/bin/env bash
# Install a ClassCoin resource server on a fresh Ubuntu 24.04 machine.
#
# Building several resources on a Proxmox host? Use economy/build-economy.sh.
# It makes the containers and runs this script in each one.
#
# 1. Get the code onto the new server, any way you like:
#      git clone https://github.com/direwolfsecurity/classcoin.git
#      or copy a tarball made on an existing server:
#        git -C /opt/classcoin archive --prefix=classcoin/ -o classcoin.tar.gz HEAD
#        scp classcoin.tar.gz NEWSERVER:   then   tar xzf classcoin.tar.gz
# 2. Run this from your normal admin user (not root), with sudo:
#      sudo bash classcoin/install-server.sh --skin water
#
# Options (all optional):
#   --skin NAME          electricity | water | corn | oil | research | classcoin
#                        (default classcoin). See server/skins/.
#   --ip IP              an IP for the HTTPS cert (repeat). Default: this
#                        server's IPv4 addresses.
#   --dns NAME           a DNS name for the HTTPS cert (repeat).
#   --ca-dir DIR         use the classroom CA (ca.crt + ca.key) from DIR instead
#                        of making a new one. Do this for every server after the
#                        first, so students import ONE CA, not one per server.
#   --admin-ip IP        a PC or range allowed on /admin (repeat). Default: none
#                        (only the server itself, so coinctl works).
#   --lab-subnet CIDR    who may reach 3333/8080/8443. Default: any.
#   --api-client IP      an IP allowed on the Node API, 8332 (repeat), e.g. the
#                        bank. Default: none (port stays closed).
#   --no-tests           skip the test suite (about 1 minute).
#   --no-wheels          skip downloading the student wallet wheels.
#   --no-start           install everything but do not start classcoind.
#   --public-host NAME   the name or IP that Pis and students use for this server.
#                        Default: the first --dns, else the first --ip.
#   --no-firewall        leave ufw alone. Automatic in a container: ufw is not
#                        reliable there. Filter on the host or the switch.
#   --update-code        copy this folder's code over /opt/classcoin first (when
#                        the code came as a copied folder, not as a git clone).
#
# Safe to run again: it never deletes the chain, keys, certs or your files.
# To change the skin later, run it again with a new --skin.
set -euo pipefail

APP_DIR="/opt/classcoin"
TZ_NAME="America/New_York"
SKIN="classcoin"
CERT_IPS=()
CERT_DNS=()
CA_DIR=""
ADMIN_IPS=()
LAB_SUBNET="any"
API_CLIENTS=()
RUN_TESTS=1
GET_WHEELS=1
START=1
FIREWALL=1
UPDATE_CODE=0
PUBLIC_HOST=""
IN_CONTAINER=0
if systemd-detect-virt --container --quiet; then IN_CONTAINER=1; FIREWALL=0; fi

usage() { sed -n '2,/^set -euo/{/^set -euo/!p}' "$0"; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skin)        SKIN="$2"; shift 2 ;;
    --ip)          CERT_IPS+=("$2"); shift 2 ;;
    --dns)         CERT_DNS+=("$2"); shift 2 ;;
    --ca-dir)      CA_DIR="$2"; shift 2 ;;
    --admin-ip)    ADMIN_IPS+=("$2"); shift 2 ;;
    --lab-subnet)  LAB_SUBNET="$2"; shift 2 ;;
    --api-client)  API_CLIENTS+=("$2"); shift 2 ;;
    --no-tests)    RUN_TESTS=0; shift ;;
    --no-wheels)   GET_WHEELS=0; shift ;;
    --no-start)    START=0; shift ;;
    --public-host) PUBLIC_HOST="$2"; shift 2 ;;
    --no-firewall) FIREWALL=0; shift ;;
    --update-code) UPDATE_CODE=1; shift ;;
    -h|--help)     usage 0 ;;
    *)             echo "Unknown option: $1"; usage 1 ;;
  esac
done

# ---------- Checks ----------

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash $0"; exit 1
fi
OWNER="${SUDO_USER:-}"
if [[ -z "$OWNER" && $IN_CONTAINER -eq 1 ]]; then
  OWNER="root"        # a container is run from its host, there is no other user
elif [[ -z "$OWNER" || "$OWNER" == "root" ]]; then
  echo "Run this from your normal user with sudo, not as root directly."; exit 1
fi
SRC="$(cd "$(dirname "$0")" && pwd)"
if [[ ! -f "$SRC/server/classcoind.py" ]]; then
  echo "Run this script from inside the ClassCoin code folder."; exit 1
fi
if [[ ! -f "$SRC/server/skins/$SKIN.toml" ]]; then
  echo "No skin called '$SKIN'. Choices:"; ls "$SRC/server/skins" | sed 's/\.toml$//; s/^/  /'
  exit 1
fi
if [[ -n "$CA_DIR" ]]; then
  for f in ca.crt ca.key; do
    [[ -f "$CA_DIR/$f" ]] || { echo "Missing $CA_DIR/$f"; exit 1; }
  done
fi
. /etc/os-release
if [[ "${VERSION_ID:-}" != "24.04" ]]; then
  echo "Warning: built for Ubuntu 24.04, this is ${PRETTY_NAME:-unknown}. Continuing."
fi

step() { echo; echo "==> $*"; }
as_owner() { sudo -u "$OWNER" "$@"; }
as_daemon() { (cd / && sudo -u classcoin "$@"); }   # cd /: it can't read your home
OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"

# ---------- Packages and time ----------

step "Packages"
EXTRA=()
[[ $IN_CONTAINER -eq 1 ]] || EXTRA=(ufw jq tcpdump)
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get -y install \
  python3 python3-venv python3-dev git sqlite3 curl ca-certificates tzdata "${EXTRA[@]}"

step "Time (block timestamps depend on the server clock)"
if [[ $IN_CONTAINER -eq 1 ]]; then
  # A container uses its host's clock. Only the host can set it.
  ln -sf "/usr/share/zoneinfo/$TZ_NAME" /etc/localtime
  echo "    container: the host keeps the time. It is now $(date)"
else
  timedatectl set-timezone "$TZ_NAME"
  timedatectl set-ntp true
fi

# ---------- User and code ----------

step "Service user 'classcoin' (runs the daemon, cannot log in)"
if ! id classcoin &>/dev/null; then
  useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin classcoin
fi
usermod -aG classcoin "$OWNER"

step "Code in $APP_DIR"
if [[ "$SRC" == "$APP_DIR" ]]; then
  echo "    already running from $APP_DIR"
elif [[ -f "$APP_DIR/server/classcoind.py" && $UPDATE_CODE -eq 0 ]]; then
  echo "    $APP_DIR already has code: left alone (update it with git pull there)"
elif [[ -d "$SRC/.git" && $UPDATE_CODE -eq 0 ]]; then
  mkdir -p "$APP_DIR"
  chown "$OWNER" "$APP_DIR"
  as_owner git clone --quiet "$SRC" "$APP_DIR"
  ORIGIN="$(as_owner git -C "$SRC" remote get-url origin 2>/dev/null || true)"
  if [[ -n "$ORIGIN" ]]; then
    as_owner git -C "$APP_DIR" remote set-url origin "$ORIGIN"
  fi
  echo "    cloned from $SRC"
else
  mkdir -p "$APP_DIR"
  # Copy the code only: never someone else's chain, venv or secrets.
  tar -C "$SRC" --exclude=./.git --exclude=./venv --exclude=./data --exclude=./downloads \
      --exclude='__pycache__' --exclude=./server/admin_allow.txt \
      --exclude=./server/rigs.toml --exclude=./server/api_clients.toml \
      --exclude=./server/secrets.toml --exclude=./server/roster.csv \
      --exclude='*.env' --exclude='*.key' --exclude='*.pem' \
      -cf - . | tar -C "$APP_DIR" -xf -
  echo "    copied from $SRC"
fi
mkdir -p "$APP_DIR/data" "$APP_DIR/downloads"
# Everything but data/ belongs to you (group classcoin). data/ is the daemon's.
find "$APP_DIR" -path "$APP_DIR/data" -prune -o -exec chown "$OWNER":classcoin {} +
chmod 2775 "$APP_DIR"            # setgid: new files keep group classcoin
# data/ holds the chain, server keys, admin token and TLS keys.
chown classcoin:classcoin "$APP_DIR/data"
chmod 2770 "$APP_DIR/data"

# ---------- Python ----------

step "Python venv + pinned libraries"
if [[ ! -x "$APP_DIR/venv/bin/python" ]]; then
  as_owner python3 -m venv "$APP_DIR/venv"
fi
as_owner "$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
as_owner "$APP_DIR/venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

if [[ $RUN_TESTS -eq 1 ]]; then
  step "Tests (about 1 minute)"
  (cd "$APP_DIR" && as_owner "$APP_DIR/venv/bin/pytest" -q -p no:cacheprovider) \
    || { echo "Tests FAILED. Fix them before using this server."; exit 1; }
fi

if [[ $GET_WHEELS -eq 1 ]]; then
  step "Wallet wheels for student PCs (needs internet)"
  as_owner bash "$APP_DIR/wallet/fetch_wheels.sh" \
    || echo "    could not download them: run wallet/fetch_wheels.sh later while online"
fi

# ---------- Local files (never in git) ----------

step "Admin allowlist (server/admin_allow.txt)"
ALLOW="$APP_DIR/server/admin_allow.txt"
if [[ ! -f "$ALLOW" ]]; then
  {
    echo "# Who may use /admin and coinctl. One IP or range per line."
    echo "# Re-read whenever it changes. The server itself is always allowed."
    for ip in "${ADMIN_IPS[@]}"; do echo "$ip"; done
  } > "$ALLOW"
  chown "$OWNER":classcoin "$ALLOW"
  chmod 664 "$ALLOW"
  echo "    made it (${#ADMIN_IPS[@]} entries)"
else
  for ip in "${ADMIN_IPS[@]}"; do
    grep -qxF "$ip" "$ALLOW" || echo "$ip" >> "$ALLOW"
  done
  echo "    kept the existing file"
fi

step "TLS certificates (HTTPS site on 8443 + Node API)"
TLS="$APP_DIR/data/tls"
CERTS=("$APP_DIR/venv/bin/python" "$APP_DIR/server/certs.py" --dir "$TLS")
as_daemon mkdir -p "$TLS"
if [[ -n "$CA_DIR" && ! -f "$TLS/ca.key" ]]; then
  install -o classcoin -g classcoin -m 644 "$CA_DIR/ca.crt" "$TLS/ca.crt"
  install -o classcoin -g classcoin -m 600 "$CA_DIR/ca.key" "$TLS/ca.key"
  echo "    using the classroom CA from $CA_DIR"
elif [[ ! -f "$TLS/ca.key" ]]; then
  as_daemon "${CERTS[@]}" ca
fi
if [[ ! -f "$TLS/node-api.crt" ]]; then
  if [[ ${#CERT_IPS[@]} -eq 0 ]]; then
    read -r -a CERT_IPS <<< "$(hostname -I)"
  fi
  NAMES=()
  for ip in "${CERT_IPS[@]}"; do
    [[ "$ip" == *:* ]] || NAMES+=(--ip "$ip")      # IPv4 only from hostname -I
  done
  for name in "${CERT_DNS[@]}"; do NAMES+=(--dns "$name"); done
  as_daemon "${CERTS[@]}" server "${NAMES[@]}"
else
  echo "    server cert already there (delete data/tls/node-api.* to make a new one)"
fi
# Students import ca.crt. Give the instructor a readable copy.
install -o "$OWNER" -g classcoin -m 644 "$TLS/ca.crt" "$OWNER_HOME/classcoin-ca.crt"

# ---------- systemd ----------

step "systemd service (skin: $SKIN)"
install -m 644 "$APP_DIR/systemd/classcoind.service" /etc/systemd/system/classcoind.service
mkdir -p /etc/systemd/system/classcoind.service.d
if [[ -z "$PUBLIC_HOST" ]]; then
  PUBLIC_HOST="${CERT_DNS[0]:-${CERT_IPS[0]:-$(hostname -I | awk '{print $1}')}}"
fi
if [[ ! "$PUBLIC_HOST" =~ ^[A-Za-z0-9.-]+$ ]]; then
  echo "Strange --public-host: $PUBLIC_HOST"; exit 1
fi
# The skin is picked here, so server/config.toml stays the same as in git.
cat > /etc/systemd/system/classcoind.service.d/local.conf <<EOF
# Written by install-server.sh. Settings for THIS server only.
[Service]
ExecStart=
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/server/classcoind.py --config $APP_DIR/server/config.toml --skin $APP_DIR/server/skins/$SKIN.toml --public-host $PUBLIC_HOST
EOF
systemctl daemon-reload
systemctl enable classcoind

# ---------- Firewall ----------

step "Firewall: SSH, 3333 (miners), 8080 + 8443 (web), 8332 (listed clients only)"
if [[ $FIREWALL -eq 0 ]]; then
  echo "    ufw not used here. Filter on the host or the switch if you need to."
else
ufw allow OpenSSH
for port in 3333 8080 8443; do
  if [[ "$LAB_SUBNET" == "any" ]]; then
    ufw allow "$port/tcp"
  else
    ufw allow from "$LAB_SUBNET" to any port "$port" proto tcp
  fi
done
for ip in "${API_CLIENTS[@]}"; do
  ufw allow from "$ip" to any port 8332 proto tcp
done
ufw --force enable
fi

# ---------- Start ----------

if [[ $START -eq 1 ]]; then
  step "Starting classcoind"
  systemctl restart classcoind
  for _ in $(seq 1 30); do
    [[ -f "$APP_DIR/data/admin_token" ]] && break
    sleep 1
  done
  if systemctl is-active --quiet classcoind; then
    echo "    running"
  else
    echo "    classcoind did not start. Look at: journalctl -u classcoind -n 50"; exit 1
  fi
fi

IP="$(hostname -I | awk '{print $1}')"
cat <<EOF

Done. This server is the "$SKIN" resource.

  Dashboard:  http://$IP:8080/
  Wallet:     https://$IP:8443/wallet
  Admin:      https://$IP:8443/admin   (token: $APP_DIR/data/admin_token)
  Pi install: http://$IP:8080/install.sh

Next steps:
  1. Log out and back in, so your user is in the 'classcoin' group
     (needed to read the admin token and run coinctl).
  2. Students import the classroom CA: ~/classcoin-ca.crt
     For the NEXT resource server, copy data/tls/ca.crt and ca.key to it
     (scp, then delete the copy) and use --ca-dir, so there is only one CA.
  3. Check it:  $APP_DIR/venv/bin/python $APP_DIR/coinctl.py status
  4. Add players: coinctl.py player import roster.csv   (first,last,alias)
     Add a rig:   coinctl.py rig join miner1   (prints one line to run on the Pi)
  5. Node API (bank): copy server/api_clients.example.toml to
     server/api_clients.toml, fill it in, then: sudo systemctl reload classcoind
EOF
