#!/usr/bin/env python3
"""coinctl: the instructor's command line for ClassCoin.

It does what the admin site does, through the admin API on this server.
Run it ON the ClassCoin server (localhost is always allowed). You must be
in the classcoin group to read the admin token.

  coinctl status
  coinctl param list [GROUP] | get NAME | set NAME=VALUE [NAME=VALUE ...]
  coinctl param schedule NAME=VALUE ... --start 13:00 --end 13:15 --note "GOLD RUSH"
  coinctl param schedules | cancel ID
  coinctl pause | resume
  coinctl rig list | add RIG [--class city --city "DCC train control"] | key RIG
  coinctl rig set RIG name=value ... | blackout RIG on|off | remove RIG
  coinctl rig join RIG [--class city --city "..."]   (one line to paste on the Pi, works once)
  coinctl token list | add NAME SCOPE [SCOPE ...] | remove NAME
                                                (limited tokens: read players rigs pause)
  coinctl kick RIG | kick --ip IP
  coinctl ban IP [--reason TEXT] | unban IP | bans
  coinctl player list | add ALIAS FIRST LAST [--address A] | import roster.csv
  coinctl player remove ALIAS | alias OLD NEW | address ALIAS ADDRESS
  coinctl player export                         (CSV with password hashes, for the next server)
  coinctl player password ALIAS | passwords     (passwords = everyone without one)
  coinctl player shield ALIAS MINUTES           (0 = remove the shield)
  coinctl flags rotate                          (every flag file stops working)
  coinctl airdrop TO AMOUNT [--memo TEXT]      (from CENTRAL_BANK, TO = address or alias)
  coinctl snapshot [NAME] | snapshots | restore NAME
  coinctl reset                                (asks you to type RESET)
  coinctl log

Times for --start/--end: 13:00 (today), +15m, +2h, now, or a unix time.
Values: coins as coins (100 or 0.5), lists with commas, true/false.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_SERVER = "http://127.0.0.1:8080"
DEFAULT_TOKEN_FILE = "/opt/classcoin/data/admin_token"


class CtlError(Exception):
    """Something went wrong. The message says what."""


# ---------- Talking to the server ----------

class AdminApi:
    def __init__(self, server: str, token: str) -> None:
        self.server = server.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: dict | None = None):
        data = None
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(f"{self.server}/admin/api/{path}", data=data,
                                         headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                reply = json.loads(response.read())
        except urllib.error.HTTPError as err:
            try:
                reply = json.loads(err.read())
            except ValueError:
                raise CtlError(str(err)) from None
        except urllib.error.URLError as err:
            raise CtlError(f"can't reach {self.server} ({err.reason}). Is classcoind running?") from None
        if not reply.get("ok"):
            raise CtlError(reply.get("error", "refused"))
        return reply.get("result")

    def get(self, path: str):
        return self.call("GET", path)

    def post(self, path: str, body: dict | None = None):
        return self.call("POST", path, body or {})


def read_token(path: str) -> str:
    try:
        return Path(path).read_text().strip()
    except PermissionError:
        raise CtlError(f"can't read {path}. Are you in the classcoin group? "
                       "(sudo usermod -aG classcoin $USER, then log in again)") from None
    except FileNotFoundError:
        raise CtlError(f"no token at {path}. Start classcoind once to make it.") from None


# ---------- Small helpers ----------

def pairs(items: list[str]) -> dict[str, str]:
    """['block_reward=100', 'min_fee=0.02'] -> {'block_reward': '100', ...}"""
    result = {}
    for item in items:
        name, sep, value = item.partition("=")
        if sep == "" or name.strip() == "":
            raise CtlError(f"write changes as name=value, not {item!r}")
        result[name.strip()] = value.strip()
    return result


def parse_time(text: str | None) -> int | None:
    """'13:00' (today), '+15m', '+2h', 'now', or a unix time -> unix time."""
    if text is None:
        return None
    text = text.strip().lower()
    now = int(time.time())
    if text == "now":
        return now
    if text.startswith("+") and text[1:-1].isdigit() and text[-1] in "mh":
        amount = int(text[1:-1])
        return now + amount * (60 if text[-1] == "m" else 3600)
    if text.isdigit() and len(text) >= 9:
        return int(text)
    hour, sep, minute = text.partition(":")
    if sep and hour.isdigit() and minute.isdigit():
        today = time.localtime(now)
        moment = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, int(hour),
                              int(minute), 0, 0, 0, -1))
        return int(moment)
    raise CtlError(f"can't read the time {text!r}: use 13:00, +15m, +2h, now")


def when(unix: int | None) -> str:
    if not unix:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(unix))


def table(rows: list[list], header: list[str]) -> None:
    """Print rows as a plain text table."""
    all_rows = [header] + [[str(value) for value in row] for row in rows]
    widths = [max(len(row[i]) for row in all_rows) for i in range(len(header))]
    for number, row in enumerate(all_rows):
        print("  ".join(row[i].ljust(widths[i]) for i in range(len(header))).rstrip())
        if number == 0:
            print("  ".join("-" * width for width in widths))


# ---------- Commands ----------

def cmd_status(api: AdminApi, args: argparse.Namespace) -> None:
    s = api.get("status")
    print(f"Chain {s['chain_id']}  height {s['height']}  difficulty {s['difficulty']:,.0f}")
    print(f"Mining: {'PAUSED' if s['network_paused'] else 'running'}")
    print(f"Rigs online: {', '.join(s['rigs_online']) or 'none'} ({s['rigs_registered']} registered)")
    print(f"Mempool {s['mempool']} tx  |  players {s['players']}  |  "
          f"supply {s['supply_coins']}  burned {s['burned_coins']}")
    print(f"Scheduled: {s['schedules_waiting']} waiting, {s['schedules_active']} active")
    for account in s["system_accounts"]:
        print(f"  {account['name']:<14} {account['balance_coins']} coins")


def cmd_param(api: AdminApi, args: argparse.Namespace) -> None:
    action = args.action
    if action == "list" or action == "get":
        wanted = args.items[0] if args.items else ""
        rows = []
        for p in api.get("params"):
            if action == "get" and p["name"] != wanted:
                continue
            if action == "list" and wanted and p["group"] != wanted:
                continue
            rows.append([p["group"], p["name"], p["value"], p["description"]])
        if not rows:
            raise CtlError(f"no parameter {wanted!r}")
        table(rows, ["group", "name", "now", "what it does"])
    elif action == "set":
        result = api.post("params", {"changes": pairs(args.items)})
        print(f"Sent governance tx {result['txid']}. It applies after the next block.")
    elif action == "schedule":
        start = parse_time(args.start) or int(time.time())
        body = {"changes": pairs(args.items), "start_at": start, "end_at": parse_time(args.end),
                "note": args.note}
        result = api.post("schedules", body)
        print(f"Scheduled #{result['id']} from {when(start)} to {when(body['end_at'])}.")
    elif action == "schedules":
        rows = []
        for s in api.get("schedules"):
            changes = ", ".join(f"{k}={v}" for k, v in s["changes_shown"].items())
            rows.append([s["id"], s["note"], changes, when(s["start_at"]), when(s["end_at"]),
                         s["status"]])
        table(rows, ["#", "note", "changes", "start", "end", "status"])
    elif action == "cancel":
        api.post(f"schedules/{int(args.items[0])}/cancel")
        print("Cancelled.")
    else:
        raise CtlError("param list | get | set | schedule | schedules | cancel")


def cmd_pause(api: AdminApi, args: argparse.Namespace) -> None:
    paused = args.command == "pause"
    api.post("pause", {"paused": paused})
    print("Mining PAUSED." if paused else "Mining resumed.")


def cmd_rig(api: AdminApi, args: argparse.Namespace) -> None:
    action = args.action
    if action == "list":
        rows = []
        for r in api.get("rigs"):
            workers = "default" if r["workers"] is None else r["workers"]
            rows.append([r["rig_id"], "yes" if r["online"] else "no", r["rig_class"],
                         r["city_system"], workers, "yes" if r["paused"] else "",
                         r["payout_pct"], "yes" if r["blackout"] else ""])
        table(rows, ["rig", "online", "class", "city system", "workers", "paused", "payout%",
                     "blackout"])
    elif action == "add":
        result = api.post("rigs", {"rig_id": args.items[0], "rig_class": args.rig_class,
                                   "city_system": args.city})
        print(f"Rig {args.items[0]} added. Its key (shown ONCE, put it on the Pi):")
        print(result["key"])
    elif action == "key":
        result = api.post(f"rigs/{args.items[0]}/key")
        print(f"New key for {args.items[0]} (the old one stopped working):")
        print(result["key"])
    elif action == "join":
        result = api.post(f"rigs/{args.items[0]}/join", {"rig_class": args.rig_class,
                                                       "city_system": args.city})
        print(f"Run this on the Pi for {args.items[0]} (works once, for 24 hours):")
        print(result["command"])
    elif action == "set":
        api.post(f"rigs/{args.items[0]}", {"fields": pairs(args.items[1:])})
        print("Saved. The miner gets the new settings now.")
    elif action == "blackout":
        api.post(f"rigs/{args.items[0]}", {"fields": {"blackout": args.items[1]}})
        print("Saved.")
    elif action == "remove":
        api.post(f"rigs/{args.items[0]}/remove")
        print("Removed.")
    else:
        raise CtlError("rig list | add | join | key | set | blackout | remove")


def cmd_token(api: AdminApi, args: argparse.Namespace) -> None:
    if args.action == "list":
        table([[t["name"], t["scopes"], when(t["created_at"])] for t in api.get("tokens")],
              ["name", "scopes", "made"])
    elif args.action == "add":
        result = api.post("tokens", {"name": args.items[0], "scopes": args.items[1:]})
        if args.quiet:
            print(result["token"])
            return
        print(f"Token for {args.items[0]} (shown ONCE):")
        print(result["token"])
    elif args.action == "remove":
        api.post(f"tokens/{args.items[0]}/remove")
        print("Removed. It stopped working now.")
    else:
        raise CtlError("token list | add | remove")


def cmd_kick(api: AdminApi, args: argparse.Namespace) -> None:
    result = api.post("kick", {"rig_id": args.rig or "", "ip": args.ip or ""})
    print(f"Disconnected {result['sessions']} session(s).")


def cmd_ban(api: AdminApi, args: argparse.Namespace) -> None:
    if args.command == "bans":
        bans = api.get("bans")
        table([[ip, reason] for ip, reason in bans.items()], ["ip", "reason"])
    elif args.command == "ban":
        result = api.post("ban", {"ip": args.ip, "reason": args.reason})
        print(f"Banned {args.ip}. Dropped {result['sessions']} session(s).")
    else:
        api.post("unban", {"ip": args.ip})
        print(f"Unbanned {args.ip}.")


def cmd_player(api: AdminApi, args: argparse.Namespace) -> None:
    action = args.action
    items = args.items
    if action == "list":
        rows = []
        for p in api.get("players"):
            shield = when(p["shield_until"]) if p["shield_until"] > time.time() else ""
            rows.append([p["alias"], p["first_name"], p["last_name"], p["address"] or "-",
                         p["balance_coins"], shield])
        table(rows, ["alias", "first", "last", "address", "coins", "shield until"])
    elif action == "add":
        api.post("players", {"alias": items[0], "first": items[1], "last": items[2],
                             "address": args.address})
        print(f"Added {items[0]}.")
    elif action == "import":
        text = Path(items[0]).read_text(encoding="utf-8-sig")
        result = api.post("players/import", {"csv": text})
        print(f"Imported: {result['added']} added, {result['updated']} updated.")
    elif action == "export":
        print(api.get("players/export")["csv"], end="")
    elif action == "remove":
        api.post(f"players/{items[0]}/remove")
        print(f"Removed {items[0]}.")
    elif action == "alias":
        api.post(f"players/{items[0]}/alias", {"new": items[1]})
        print(f"{items[0]} is now {items[1]}.")
    elif action == "address":
        api.post(f"players/{items[0]}/address", {"address": items[1]})
        print("Address saved.")
    elif action == "password":
        result = api.post(f"players/{items[0]}/password")
        print(f"New password for {items[0]} (shown once): {result['password']}")
    elif action == "shield":
        minutes = int(items[1])
        result = api.post(f"players/{items[0]}/shield", {"minutes": minutes})
        print(f"{items[0]} is shielded until {when(result['until'])}." if minutes
              else f"{items[0]}'s shield is off.")
    elif action == "passwords":
        result = api.post("passwords")
        if not result:
            print("Every player already has a password.")
        table([[alias, password] for alias, password in sorted(result.items())],
              ["alias", "starting password (shown once)"])
    else:
        raise CtlError("player list | add | import | export | remove | alias | address | password | "
                       "passwords | shield")


def cmd_flags(api: AdminApi, args: argparse.Namespace) -> None:
    if args.action != "rotate":
        raise CtlError("flags rotate")
    api.post("flags/rotate")
    print("Flag secret rotated. Every flag file stopped working; players copy their new token.")


def cmd_airdrop(api: AdminApi, args: argparse.Namespace) -> None:
    result = api.post("airdrop", {"to": args.to, "amount": args.amount, "memo": args.memo})
    print(f"Sent {args.amount} coins from CENTRAL_BANK to {args.to}. tx {result['txid']}")


def cmd_snapshot(api: AdminApi, args: argparse.Namespace) -> None:
    if args.command == "snapshots":
        rows = [[s["name"], when(s["at"]), f"{s['bytes'] // 1024} KB"] for s in api.get("snapshots")]
        table(rows, ["name", "time", "size"])
    elif args.command == "snapshot":
        print(f"Saved snapshot {api.post('snapshot', {'name': args.name or ''})['name']}.")
    else:
        api.post("restore", {"name": args.name})
        print(f"Restored {args.name}. (A snapshot of the moment before was saved too.)")


def cmd_reset(api: AdminApi, args: argparse.Namespace) -> None:
    print("TOTAL RESET: every coin and block is wiped and a new chain starts.")
    print("Rigs, players and the Hall of Fame stay. A snapshot is taken first.")
    word = args.confirm if args.confirm else input("Type RESET to go on: ").strip()
    result = api.post("reset", {"confirm": word})
    print(f"Reset done. New chain id {result['chain_id']}.")


def cmd_log(api: AdminApi, args: argparse.Namespace) -> None:
    rows = [[when(i["at"]), i["who"], i["ip"], i["action"], i["detail"][:70]] for i in api.get("log")]
    table(rows[:50], ["time", "who", "ip", "action", "detail"])


def later(api: AdminApi, args: argparse.Namespace) -> None:
    raise CtlError(f"'{args.command}' comes with the game layer (Phase 6)")


# ---------- Command line ----------

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClassCoin instructor CLI")
    parser.add_argument("--server", default=DEFAULT_SERVER)
    parser.add_argument("--token-file", default=DEFAULT_TOKEN_FILE)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    param = sub.add_parser("param")
    param.add_argument("action")
    param.add_argument("items", nargs="*")
    param.add_argument("--start")
    param.add_argument("--end")
    param.add_argument("--note", default="")
    sub.add_parser("pause")
    sub.add_parser("resume")
    rig = sub.add_parser("rig")
    rig.add_argument("action")
    rig.add_argument("items", nargs="*")
    rig.add_argument("--class", dest="rig_class", default="dedicated")
    rig.add_argument("--city", default="")
    token = sub.add_parser("token")
    token.add_argument("action")
    token.add_argument("items", nargs="*")
    token.add_argument("--quiet", action="store_true", help="print only the token (scripts)")
    kick = sub.add_parser("kick")
    kick.add_argument("rig", nargs="?")
    kick.add_argument("--ip")
    ban = sub.add_parser("ban")
    ban.add_argument("ip")
    ban.add_argument("--reason", default="")
    unban = sub.add_parser("unban")
    unban.add_argument("ip")
    sub.add_parser("bans")
    player = sub.add_parser("player")
    player.add_argument("action")
    player.add_argument("items", nargs="*")
    player.add_argument("--address", default="")
    flags = sub.add_parser("flags")
    flags.add_argument("action")
    airdrop = sub.add_parser("airdrop")
    airdrop.add_argument("to")
    airdrop.add_argument("amount")
    airdrop.add_argument("--memo", default="")
    snap = sub.add_parser("snapshot")
    snap.add_argument("name", nargs="?")
    sub.add_parser("snapshots")
    restore = sub.add_parser("restore")
    restore.add_argument("name")
    reset = sub.add_parser("reset")
    reset.add_argument("--confirm", help="type RESET here to skip the question (scripts)")
    sub.add_parser("log")
    for name in ("event", "achievement", "season-end", "freeze"):
        extra = sub.add_parser(name)
        extra.add_argument("rest", nargs="*")
    return parser.parse_args(argv)


COMMANDS = {
    "status": cmd_status, "param": cmd_param, "pause": cmd_pause, "resume": cmd_pause,
    "rig": cmd_rig, "token": cmd_token, "kick": cmd_kick, "ban": cmd_ban, "unban": cmd_ban, "bans": cmd_ban,
    "player": cmd_player, "flags": cmd_flags, "airdrop": cmd_airdrop, "snapshot": cmd_snapshot,
    "snapshots": cmd_snapshot, "restore": cmd_snapshot, "reset": cmd_reset, "log": cmd_log,
    "event": later, "achievement": later, "season-end": later, "freeze": later,
}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        api = AdminApi(args.server, read_token(args.token_file))
        COMMANDS[args.command](api, args)
    except (CtlError, IndexError) as err:
        message = str(err) if isinstance(err, CtlError) else "missing a value, see coinctl --help"
        print(f"Error: {message}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
