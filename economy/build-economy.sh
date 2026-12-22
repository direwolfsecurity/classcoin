#!/usr/bin/env bash
# Build a whole ClassCoin economy on one Proxmox host: one small container per resource.
#
# Run it on the Proxmox host as root, from a copy of the classcoin repo:
#   bash economy/build-economy.sh setup              four questions, writes your settings file
#   bash economy/build-economy.sh                    test mode: shows the plan, changes nothing
#   bash economy/build-economy.sh --go               builds it (or updates it to this code)
#   bash economy/build-economy.sh --go --only water  only this resource
#   bash economy/build-economy.sh join water miner5  one line to run on a Pi (works once)
#   bash economy/build-economy.sh roster class.csv   loads players on EVERY resource, same passwords
#   bash economy/build-economy.sh status             is every resource up?
# Options:
#   --conf FILE    another settings file (default /root/classcoin-economy/economy.conf)
#   --save-zero    Dire Wolf range: save greyctl's "zero" again when done, so a reset keeps the
#                  names. Only when no exercise is running: zero is a copy of the range as it is NOW.
#   --new-tokens   make new ForgeRange tokens (the old ones stop working)
#
# No Proxmox? One Ubuntu 24.04 machine runs ONE resource: use install-server.sh.
# Safe to run again. It never deletes a container, a chain or a player.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
STATE="/root/classcoin-economy"
CONF="$STATE/economy.conf"
GO=0; ONLY=""; SAVE_ZERO=0; NEW_TOKENS=0
COMMAND="build"; ARGS=()

say()  { printf '\n== %s\n' "$*"; }
info() { printf '   %s\n' "$*"; }
ok()   { printf '   ok    %s\n' "$*"; }
die()  { printf '\n   ERROR %s\n' "$*" >&2; exit 1; }
# Never stop without a word: say which command failed, and where.
stopped() {
    local code="$1" line="$2" i=1
    # Inside in_ct or coinctl, the useful line is the one that called it.
    while [[ "${FUNCNAME[$i]:-}" == in_ct || "${FUNCNAME[$i]:-}" == coinctl ]]; do
        line="${BASH_LINENO[$i]}"; i=$((i + 1))
    done
    printf '\n   STOPPED at line %s (code %s): %s\n' "$line" "$code" "$(sed -n "${line}s/^ *//p" "${BASH_SOURCE[0]}")" >&2
    printf '   It is safe to run this again. If it stops here again, send this message along.\n' >&2
}
set -E
trap 'stopped "$?" "$LINENO"' ERR
trap 'printf "\n   STOPPED: interrupted. It is safe to run this again.\n" >&2; exit 130' INT TERM HUP
usage() { sed -n '2,/^set -euo/{/^set -euo/!p}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --go)         GO=1 ;;
        --only)       [[ $# -gt 1 ]] || die "--only needs a resource"; ONLY="$2"; shift ;;
        --conf)       [[ $# -gt 1 ]] || die "--conf needs a file"; CONF="$2"; shift ;;
        --save-zero)  SAVE_ZERO=1 ;;
        --new-tokens) NEW_TOKENS=1 ;;
        -h|--help)    usage; exit 0 ;;
        setup|join|roster|status)
            if [[ "$COMMAND" == build ]]; then COMMAND="$1"; else ARGS+=("$1"); fi ;;
        -*)           die "Unknown option: $1 (try --help)" ;;
        *)            [[ "$COMMAND" != build ]] || die "Unknown command: $1 (try --help)"
                      ARGS+=("$1") ;;
    esac
    shift
done

is_ip()  { [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; }
skins()  { find "$REPO/server/skins" -name '*.toml' -printf '%f\n' | sed 's/\.toml$//' | sort | tr '\n' ' '; }
ct_exists() { [[ -f "/etc/pve/lxc/$1.conf" ]]; }
# The ID of the container that has this address, if any.
ct_with_ip() { { grep -lF "ip=$1/" /etc/pve/lxc/*.conf 2>/dev/null || true; } | head -n1 | sed 's#.*/##; s#\.conf$##'; }
id_taken() { compgen -G "/etc/pve/nodes/*/lxc/$1.conf" >/dev/null || compgen -G "/etc/pve/nodes/*/qemu-server/$1.conf" >/dev/null; }

# ---------------------------------------------------------------------------
# setup: the four questions
# ---------------------------------------------------------------------------
ask() {  # $1 question, $2 default. The answer lands in ANSWER.
    read -r -p "   $1 [$2]: " ANSWER || die "No answer."
    ANSWER="${ANSWER:-$2}"
}
none_is_empty() { if [[ "$1" != none ]]; then echo "$1"; fi; }

setup() {
    say "Question 1 of 4: where does it run?"
    if ! command -v pct >/dev/null; then
        info "This is not a Proxmox host, so it can run ONE resource. Run this instead:"
        info "  sudo bash $REPO/install-server.sh --skin classcoin"
        exit 0
    fi
    info "This is a Proxmox host: every resource gets its own small container."
    if [[ -f "$CONF" ]]; then
        ask "$CONF exists. Write a new one? The old one is kept as .old" "no"
        [[ "$ANSWER" == y* ]] || exit 0
        cp -p "$CONF" "$CONF.old"
    fi

    say "Question 2 of 4: which resources?"
    info "Skins: $(skins)"
    ask "Resources, with spaces between them" "classcoin electricity"
    local names skin
    read -r -a names <<< "$ANSWER"
    for skin in "${names[@]}"; do
        [[ -f "$REPO/server/skins/$skin.toml" ]] || die "No skin called '$skin'."
    done

    say "Question 3 of 4: the network and names"
    local registrar control bridge vlan gateway dns first domain pip admins storage
    registrar="$(ct_with_ip 172.16.11.11)"        # root-a and greyctl on the Dire Wolf range
    control="$(ct_with_ip 172.16.12.40)"
    if [[ -n "$registrar" ]]; then
        info "Found the Dire Wolf range on this host. Its settings are the defaults."
        bridge="vmbr1"; vlan="110"; gateway="172.16.11.254"; dns="172.16.11.10"
        first="172.16.11.100"; domain="lab"; pip="http://mirror.lab/pip.conf"
        admins="172.16.12.0/24 10.10.9.0/24"
    else
        bridge="vmbr0"; vlan="none"; dns="1.1.1.1"; domain="none"; pip=""; admins="none"
        gateway="$(ip -4 route show default | awk '{print $3; exit}')"
        gateway="${gateway:-10.0.0.1}"; first="${gateway%.*}.100"
    fi
    ask "Bridge" "$bridge"; bridge="$ANSWER"
    ask "VLAN tag, or none" "$vlan"; vlan="$(none_is_empty "$ANSWER")"
    ask "Gateway" "$gateway"; gateway="$ANSWER"
    is_ip "$gateway" || die "'$gateway' is not an address."
    ask "DNS server" "$dns"; dns="$ANSWER"
    is_ip "$dns" || die "'$dns' is not an address."
    ask "Domain for names (like lab), or none to use IP addresses" "$domain"
    domain="$(none_is_empty "$ANSWER")"
    ask "Storage for the containers" "local-lvm"; storage="$ANSWER"
    local lines=() id=130 last="${first##*.}" address
    for skin in "${names[@]}"; do
        while id_taken "$id"; do id=$((id + 1)); done
        ask "Address for $skin" "${first%.*}.$last"; address="$ANSWER"
        is_ip "$address" || die "'$address' is not an address."
        lines+=("    \"$skin  $id  $address\"")
        id=$((id + 1)); last=$((${address##*.} + 1))
    done
    ask "Who may open the admin site (IPs or ranges, or none)" "$admins"
    admins="$(none_is_empty "$ANSWER")"
    [[ "$admins" =~ ^[0-9./\ ]*$ ]] || die "Only IPs or ranges, with spaces between them."

    say "Question 4 of 4: on its own, or with ForgeRange?"
    info "On its own is fine. You can change this later in the settings file."
    local forgerange="no" guess="no"
    [[ -z "$registrar" ]] || guess="yes"
    ask "Connect it to ForgeRange?" "$guess"
    [[ "$ANSWER" != y* ]] || forgerange="yes"

    install -d -m 700 "$(dirname "$CONF")"
    {
        echo "# Made by build-economy.sh setup. What each line means: economy/economy.example.conf"
        echo "RESOURCES=("; printf '%s\n' "${lines[@]}"; echo ")"
        printf 'CORES=1\nMEMORY=512\nDISK=8\nSTORAGE=%q\nTEMPLATE_STORE="local"\n' "$storage"
        printf 'BRIDGE=%q\nVLAN=%q\nPREFIX=24\nGATEWAY=%q\nDNS=%q\n' "$bridge" "$vlan" "$gateway" "$dns"
        printf 'DOMAIN=%q\nREGISTRAR_CT=%q\nCONTROL_CT=%q\nPIP_CONF_URL=%q\n' \
            "$domain" "$registrar" "$control" "$pip"
        printf 'ADMIN_IPS=(%s)\nFORGERANGE=%q\n' "$admins" "$forgerange"
    } > "$CONF"
    say "Saved $CONF"
    info "Look at the plan:  bash $HERE/build-economy.sh"
    info "Build it:          bash $HERE/build-economy.sh --go"
}

# ---------------------------------------------------------------------------
# Read and check the settings
# ---------------------------------------------------------------------------
declare -A ID IP
NAMES=()
HOME_NAME=""
load_conf() {
    [[ $EUID -eq 0 ]] || die "Run as root on the Proxmox host."
    command -v pct >/dev/null || die "No 'pct' here. Run this on the Proxmox host. (One Ubuntu machine: install-server.sh)"
    [[ -f "$CONF" ]] || die "No settings yet. Run:  bash $HERE/build-economy.sh setup"
    RESOURCES=(); ADMIN_IPS=()
    CORES=1; MEMORY=512; DISK=8; STORAGE="local-lvm"; TEMPLATE_STORE="local"
    BRIDGE="vmbr0"; VLAN=""; PREFIX=24; GATEWAY=""; DNS=""
    DOMAIN=""; REGISTRAR_CT=""; CONTROL_CT=""; PIP_CONF_URL=""; FORGERANGE="no"
    # shellcheck source=/dev/null
    source "$CONF"
    is_ip "$GATEWAY" || die "GATEWAY is not an address in $CONF."
    is_ip "$DNS" || die "DNS is not an address in $CONF."
    local line skin id ip extra seen=" "
    for line in "${RESOURCES[@]}"; do
        read -r skin id ip extra <<< "$line"
        [[ -n "${ip:-}" && -z "${extra:-}" ]] || die "This RESOURCES line needs: skin ID address. It says: $line"
        [[ "$skin" =~ ^[a-z][a-z0-9-]*$ && -f "$REPO/server/skins/$skin.toml" ]] || die "No skin called '$skin'. Skins: $(skins)"
        [[ "$id" =~ ^[0-9]+$ ]] || die "'$id' is not a container ID ($skin)."
        is_ip "$ip" || die "'$ip' is not an address ($skin)."
        [[ -z "${ID[$skin]:-}" ]] || die "'$skin' is listed twice."
        [[ "$seen" != *" $id "* && "$seen" != *" $ip "* ]] || die "$skin uses an ID or address that another line has."
        seen+="$id $ip "
        ID[$skin]="$id"; IP[$skin]="$ip"; NAMES+=("$skin")
    done
    (( ${#NAMES[@]} )) || die "RESOURCES is empty in $CONF."
    HOME_NAME="${NAMES[0]}"
    [[ -z "$ONLY" || -n "${ID[$ONLY]:-}" ]] || die "--only: '$ONLY' is not in $CONF."
}
wanted() { [[ -z "$ONLY" || "$ONLY" == "$1" ]]; }
host_name() { if [[ -n "$DOMAIN" ]]; then echo "$1.$DOMAIN"; else echo "${IP[$1]}"; fi; }

# Run something inside a container. No input, so it can't eat the lines of a loop.
# Its output goes through 'cat' so that no terminal is involved: with one, Proxmox can hang up on
# the command before it is done (code 129).
in_ct() {
    local id="$1" rc=0; shift
    { { pct exec "$id" -- env PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
        HOME=/root LANG=C.UTF-8 DEBIAN_FRONTEND=noninteractive "$@" < /dev/null 2>&1 >&4 4>&- \
        | cat >&2 4>&-; } 4>&1 | cat; } || rc=$?
    return "$rc"
}
coinctl() { local name="$1"; shift; in_ct "${ID[$name]}" /opt/classcoin/venv/bin/python /opt/classcoin/coinctl.py "$@"; }
installed() { ct_exists "${ID[$1]}" && in_ct "${ID[$1]}" test -f /opt/classcoin/data/admin_token 2>/dev/null; }
wait_until_up() {
    for _ in $(seq 1 30); do
        if coinctl "$1" status >/dev/null 2>&1; then return 0; fi
        sleep 1
    done
    die "$1 is not answering. Look at: pct exec ${ID[$1]} -- journalctl -u classcoind -n 50"
}
need_installed() { installed "$1" || die "$1 is not built yet. Run: bash $HERE/build-economy.sh --go"; }

# Secrets on their way between containers wait here: root only, always deleted.
WORK=""
make_work() { WORK="$(mktemp -d /root/.classcoin-economy.XXXXXX)"; chmod 700 "$WORK"; }
clean_up() { if [[ -n "$WORK" ]]; then rm -rf "${WORK:?}"; fi; }
trap clean_up EXIT

# ---------------------------------------------------------------------------
# The build
# ---------------------------------------------------------------------------
plan() {
    if (( GO )); then say "Building"; else say "The plan (TEST MODE: nothing changes. Add --go to build)"; fi
    [[ -d "/sys/class/net/$BRIDGE" ]] || die "This host has no bridge called $BRIDGE."
    pvesm status --storage "$STORAGE" >/dev/null 2>&1 || die "No storage called '$STORAGE'. 'pvesm status' lists them."
    local name id have what
    for name in "${NAMES[@]}"; do
        wanted "$name" || continue
        id="${ID[$name]}"
        if ct_exists "$id"; then
            have="$(pct config "$id" | sed -n 's/^net0:.*,ip=\([0-9.]*\)\/.*/\1/p')"
            [[ "$have" == "${IP[$name]}" ]] || die "Container $id has address '${have:-none}', not ${IP[$name]}. Is it something else? Fix $CONF."
            what="exists: update its code, keep its chain and players"
        else
            if id_taken "$id"; then die "ID $id is taken. Pick a free one for $name in $CONF."; fi
            have="$(ct_with_ip "${IP[$name]}")"
            [[ -z "$have" ]] || die "Container $have already has ${IP[$name]}."
            if ping -c1 -W1 "${IP[$name]}" >/dev/null 2>&1; then
                die "Something already answers at ${IP[$name]}. Shut it down first, or pick another address for $name."
            fi
            what="new container ($CORES core, $MEMORY MB, $DISK GB)"
        fi
        printf '   %-12s %-5s %-15s %-18s %s\n' "$name" "$id" "${IP[$name]}" "$(host_name "$name")" "$what"
    done
    info "Players and the classroom CA start on: $HOME_NAME"
    info "ForgeRange: $FORGERANGE"
}

TEMPLATE=""
find_template() {
    TEMPLATE="$(pveam list "$TEMPLATE_STORE" | awk '{print $1}' | grep '/ubuntu-24\.04-standard_' | sort -V | tail -n1 || true)"
    [[ -z "$TEMPLATE" ]] || return 0
    pveam update >/dev/null || true
    local newest
    newest="$(pveam available --section system | awk '{print $2}' | grep '^ubuntu-24\.04-standard_' | sort -V | tail -n1 || true)"
    [[ -n "$newest" ]] || die "No ubuntu-24.04-standard template on '$TEMPLATE_STORE', and none to download."
    pveam download "$TEMPLATE_STORE" "$newest"
    TEMPLATE="$TEMPLATE_STORE:vztmpl/$newest"
}

make_container() {
    local name="$1" id="${ID[$1]}"
    if ! ct_exists "$id"; then
        [[ -n "$TEMPLATE" ]] || find_template
        pct create "$id" "$TEMPLATE" --hostname "$name" --unprivileged 1 --features nesting=1 \
            --onboot 1 --cores "$CORES" --memory "$MEMORY" --swap 512 --rootfs "$STORAGE:$DISK" \
            --net0 "name=eth0,bridge=$BRIDGE${VLAN:+,tag=$VLAN},ip=${IP[$name]}/$PREFIX,gw=$GATEWAY" \
            --nameserver "$DNS" >/dev/null
        ok "made container $id"
    fi
    if [[ "$(pct status "$id")" != *running* ]]; then pct start "$id"; fi
    for _ in $(seq 1 60); do
        if [[ "$(in_ct "$id" ip -4 -o addr show 2>/dev/null)" == *" ${IP[$name]}/"* ]]; then return 0; fi
        sleep 1
    done
    die "Container $id did not come up with ${IP[$name]}."
}

# One classroom CA for the whole economy, so students import one certificate.
give_ca() {
    local id="$1" file
    in_ct "$id" install -d -m 700 /root/ca
    for file in ca.crt ca.key; do
        pct pull "${ID[$HOME_NAME]}" "/opt/classcoin/data/tls/$file" "$WORK/$file" --perms 0600
        pct push "$id" "$WORK/$file" "/root/ca/$file" --perms 0600
        rm -f "${WORK:?}/${file:?}"
    done
}

install_resource() {
    local name="$1" id="${ID[$1]}" new=1 ip
    if installed "$name"; then new=0; fi
    local log="$STATE/install-$name.log" rc=0
    { in_ct "$id" apt-get update -q && in_ct "$id" apt-get install -y -q sudo curl ca-certificates iputils-arping iproute2; } > "$log" 2>&1 \
        || die "$name could not install packages. Check its DNS ($DNS) and gateway ($GATEWAY). Log: $log"
    in_ct "$id" arping -D -q -c 3 -I eth0 "${IP[$name]}" \
        || die "Another machine uses ${IP[$name]}. Shut it down, then run this again."
    if [[ -n "$PIP_CONF_URL" ]]; then
        in_ct "$id" curl -fsS -o /etc/pip.conf "$PIP_CONF_URL" || die "Could not get $PIP_CONF_URL"
    fi
    pct push "$id" "$WORK/code.tar" /root/classcoin-code.tar --perms 0600
    in_ct "$id" rm -rf /root/classcoin-src
    in_ct "$id" mkdir /root/classcoin-src
    in_ct "$id" tar -C /root/classcoin-src --no-same-owner -xf /root/classcoin-code.tar
    in_ct "$id" rm -f /root/classcoin-code.tar
    local options=(--skin "$name" --ip "${IP[$name]}" --public-host "$(host_name "$name")" --no-tests --update-code)
    [[ -z "$DOMAIN" ]] || options+=(--dns "$name.$DOMAIN")
    for ip in "${ADMIN_IPS[@]}"; do options+=(--admin-ip "$ip"); done
    if [[ "$name" != "$HOME_NAME" ]]; then
        options+=(--no-wheels)
        if (( new )); then give_ca "$id"; options+=(--ca-dir /root/ca); fi
    fi
    info "installing $name (a few minutes, log: $log)"
    in_ct "$id" bash /root/classcoin-src/install-server.sh "${options[@]}" >> "$log" 2>&1 || rc=$?
    in_ct "$id" rm -rf /root/ca
    (( rc == 0 )) || { tail -n 15 "$log" >&2; die "The install failed in $name. The whole log: $log"; }
    wait_until_up "$name"
    ok "$name is up"
}

register_name() {
    [[ -n "$REGISTRAR_CT" && -n "$DOMAIN" ]] || return 0
    local name="$1"
    # del first: add-a refuses a name that is there already.
    in_ct "$REGISTRAR_CT" sudo -u www-data php /opt/registrar/cli.php del "$name.$DOMAIN" >/dev/null 2>&1 || true
    in_ct "$REGISTRAR_CT" sudo -u www-data php /opt/registrar/cli.php add-a "$name.$DOMAIN" "${IP[$name]}" >/dev/null \
        || die "The registrar (container $REGISTRAR_CT) did not take $name.$DOMAIN."
    # The registrar only keeps a list. This command puts the list into DNS.
    in_ct "$REGISTRAR_CT" /usr/local/sbin/registrar-apply >/dev/null \
        || die "The registrar took $name.$DOMAIN but could not publish it. Run: pct exec $REGISTRAR_CT -- /usr/local/sbin/registrar-apply"
    ok "$name.$DOMAIN is ${IP[$name]}"
}

# The range's DNS resolver remembers old answers for up to an hour. Make it ask again.
forget_old_names() {
    [[ -n "$REGISTRAR_CT" && -n "$DOMAIN" ]] || return 0
    local resolver
    resolver="$(ct_with_ip "$DNS")"
    if [[ -n "$resolver" ]] && in_ct "$resolver" /usr/sbin/unbound-control flush_zone "$DOMAIN" >/dev/null 2>&1; then
        ok "the resolver ($DNS) forgot its old answers"
    else
        info "The resolver ($DNS) may give an old address for up to an hour."
    fi
}

# Copy the player list from the home server to the others: same names, passwords and addresses.
# A password or address that a player already has on a server is never replaced.
copy_players() {
    local name answer
    ( umask 077; coinctl "$HOME_NAME" player export > "$WORK/players.csv" )
    if (( $(wc -l < "$WORK/players.csv") < 2 )); then info "No players yet."; return 0; fi
    for name in "${NAMES[@]}"; do
        if [[ "$name" == "$HOME_NAME" ]] || ! installed "$name"; then continue; fi
        pct push "${ID[$name]}" "$WORK/players.csv" /root/players.csv --perms 0600
        answer="$(coinctl "$name" player import /root/players.csv)" || die "$name did not take the player list: $answer"
        in_ct "${ID[$name]}" rm -f /root/players.csv
        ok "$name has the same players"
    done
}

# forgerange.json: every resource's address and limited token, and the CA. ForgeRange needs only this.
write_forgerange_file() {
    local name saved="$STATE/tokens" items="" out="$STATE/forgerange.json" ca
    install -d -m 700 "$saved"
    for name in "${NAMES[@]}"; do
        installed "$name" || continue
        if [[ ! -s "$saved/$name" ]] || (( NEW_TOKENS )); then
            coinctl "$name" token remove forgerange >/dev/null 2>&1 || true
            ( umask 077; coinctl "$name" token add forgerange read players rigs --quiet > "$saved/$name" )
        fi
        items+="${items:+, }{\"name\": \"$name\", \"url\": \"https://${IP[$name]}:8443\", \"public_url\": \"https://$(host_name "$name"):8443\", \"token\": \"$(cat "$saved/$name")\"}"
    done
    ca="$(in_ct "${ID[$HOME_NAME]}" cat /opt/classcoin/data/tls/ca.crt | awk '{printf "%s\\n", $0}')"
    ( umask 077; printf '{"kind": "classcoin-economy", "version": 1, "ca": "%s", "resources": [%s]}\n' "$ca" "$items" > "$out" )
    ok "wrote $out"
    info "It holds tokens. Keep it private."
}

save_zero() {
    say "greyctl"
    if (( SAVE_ZERO )); then
        in_ct "$CONTROL_CT" greyctl snapshot save zero --replace --note "with the economy names"
        ok "saved zero"
    else
        info "A reset to zero forgets new names until zero is saved again. When no exercise is running,"
        info "run on control:  greyctl snapshot save zero --replace --note \"with the economy names\""
    fi
}

build() {
    load_conf
    plan
    (( GO )) || return 0
    install -d -m 700 "$STATE"
    make_work
    tar -C "$REPO" --exclude=./.git --exclude=./venv --exclude=./data --exclude=./downloads \
        --exclude='__pycache__' --exclude='*.key' --exclude='*.pem' --exclude='*.env' \
        --exclude=./server/admin_allow.txt --exclude=./server/rigs.toml --exclude=./server/roster.csv \
        --exclude=./server/api_clients.toml --exclude=./server/secrets.toml -cf "$WORK/code.tar" .
    local name
    if [[ -n "$ONLY" && "$ONLY" != "$HOME_NAME" ]]; then need_installed "$HOME_NAME"; fi
    for name in "${NAMES[@]}"; do
        wanted "$name" || continue
        say "$name"
        make_container "$name"
        install_resource "$name"
        register_name "$name"
    done
    forget_old_names
    say "Players"
    copy_players
    if [[ "$FORGERANGE" == yes ]]; then say "ForgeRange"; write_forgerange_file; fi
    if [[ -n "$CONTROL_CT" ]]; then save_zero; fi
    status || die "Not everything answers yet. Run this again, or look inside with pct enter."
    say "Next"
    info "Add a Pi:       bash $HERE/build-economy.sh join $HOME_NAME miner1"
    info "Fresh Pi with a small screen, on that Pi:  curl -fsS http://$(host_name "$HOME_NAME"):8080/pi | sudo bash"
    if [[ "$FORGERANGE" == yes ]]; then
        info "Add players:    give $STATE/forgerange.json to ForgeRange (Range > Economy servers)"
    else
        info "Add players:    bash $HERE/build-economy.sh roster class.csv      (first,last,alias)"
    fi
}

status() {
    say "Is it up?"
    local name bad=0
    for name in "${NAMES[@]}"; do
        # Asked from the home server, over the network, like a student's PC would.
        if installed "$name" && in_ct "${ID[$HOME_NAME]}" curl -fsS -m 5 -o /dev/null "http://${IP[$name]}:8080/api/info"; then
            ok "$name   http://$(host_name "$name"):8080/"
        else
            printf '   DOWN  %s (container %s)\n' "$name" "${ID[$name]}"; bad=1
        fi
    done
    logins
    return "$bad"
}

# The containers have no password. The Proxmox host is the way in.
logins() {
    say "How to get in (from this Proxmox host, no password needed)"
    local name
    for name in "${NAMES[@]}"; do
        info "$name"
        info "   shell:        pct enter ${ID[$name]}"
        info "   admin site:   https://${IP[$name]}:8443/admin"
        info "   admin token:  pct exec ${ID[$name]} -- cat /opt/classcoin/data/admin_token"
    done
}

join() {
    [[ ${#ARGS[@]} -eq 2 ]] || die "Say which resource and a rig name:  join water miner5"
    load_conf
    [[ -n "${ID[${ARGS[0]}]:-}" ]] || die "'${ARGS[0]}' is not in $CONF."
    need_installed "${ARGS[0]}"
    coinctl "${ARGS[0]}" rig join "${ARGS[1]}"
}

roster() {
    [[ ${#ARGS[@]} -eq 1 && -f "${ARGS[0]}" ]] || die "Give a CSV file with the header first,last,alias"
    load_conf
    need_installed "$HOME_NAME"
    make_work
    pct push "${ID[$HOME_NAME]}" "${ARGS[0]}" /root/roster.csv --perms 0600
    local rc=0
    say "Players"
    coinctl "$HOME_NAME" player import /root/roster.csv || rc=$?
    in_ct "${ID[$HOME_NAME]}" rm -f /root/roster.csv
    (( rc == 0 )) || die "Fix the CSV and run this again."
    coinctl "$HOME_NAME" player passwords
    copy_players
}

case "$COMMAND" in
    build)  build ;;
    setup)  setup ;;
    join)   join ;;
    roster) roster ;;
    status) load_conf; status || exit 1 ;;
esac
