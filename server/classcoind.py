"""classcoind: the ClassCoin server. One process, one event loop.

It runs the node (chain + database + mempool), the stratum pool (3333),
the web site (8080) and, if api_clients.toml exists, the Node API (8332).
All of them share one asyncio event loop, so only one thing touches the
chain at a time.

Run it:
  /opt/classcoin/venv/bin/python /opt/classcoin/server/classcoind.py
Re-read the rig registry, the [node_api] part of config.toml and api_clients.toml,
without a restart (rigs are managed on the admin site or with coinctl):
  sudo systemctl reload classcoind     (sends SIGHUP)
Other config.toml settings (ports, data folder) need a restart.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import ssl
import sys
import tomllib
from pathlib import Path

import uvicorn

import admin as adminmod
import access
import adminweb
import certs
import chain
import db as dbmod
import joinweb
import moduleapi
import nodeapi
import playerweb
import skin as skinmod
import stratum
import tx as txmod
import web
from chain import Block, Chain
from game.economy import Game
from node import Node
from stratum import Session, StratumServer

log = logging.getLogger("classcoind")
HERE = Path(__file__).resolve().parent
KEYS_FILE = "server_keys.json"
KEY_NAMES = ("admin",) + chain.SYSTEM_NAMES
DASHBOARD_PUSH_SECONDS = 5   # live dashboard refresh (rig temps, speeds)
SCHEDULE_TICK_SECONDS = 2    # how often scheduled param changes are checked
# Node API encryption. A server setting in config.toml, changed live with
# `sudo systemctl reload classcoind`. Default "off" ON PURPOSE (MITM lab).
TLS_MODES = ("off", "tls", "mtls")


# ---------- Settings ----------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ClassCoin node and mining pool")
    parser.add_argument("--config", default=str(HERE / "config.toml"),
                        help="boot-time settings file")
    parser.add_argument("--data-dir", help="where chain.db and keys live")
    parser.add_argument("--rigs", help="rigs.toml file")
    parser.add_argument("--stratum-host", help="address to listen on")
    parser.add_argument("--stratum-port", type=int, help="stratum TCP port")
    parser.add_argument("--genesis-difficulty", type=int,
                        help="difficulty for a NEW chain only (1 = easiest)")
    parser.add_argument("--web-host", help="address for the web site")
    parser.add_argument("--web-port", type=int, help="web site port")
    parser.add_argument("--web-https-port", type=int,
                        help="HTTPS copy of the web site (0 = off)")
    parser.add_argument("--api-clients", help="api_clients.toml file (Node API)")
    parser.add_argument("--node-api-host", help="address for the Node API")
    parser.add_argument("--node-api-port", type=int, help="Node API port")
    parser.add_argument("--node-api-tls", choices=TLS_MODES, help="Node API encryption")
    parser.add_argument("--tls-dir", help="folder with ca.crt and node-api.crt/.key")
    parser.add_argument("--admin-allow", help="admin IP allowlist file")
    parser.add_argument("--public-host", default="",
                        help="the name or IP that Pis and students use for this server")
    parser.add_argument("--skin", help="skin file (like server/skins/water.toml)")
    return parser.parse_args(argv)


def load_settings(args: argparse.Namespace) -> dict:
    """Read config.toml, then let command-line options win."""
    with open(args.config, "rb") as f:
        config = tomllib.load(f)
    server = config.get("server", {})
    node_api = config.get("node_api", {})
    settings = {
        "data_dir": Path(args.data_dir or server.get("data_dir", "/opt/classcoin/data")),
        "rigs_file": Path(args.rigs or server.get("rigs_file", str(HERE / "rigs.toml"))),
        "stratum_host": args.stratum_host or server.get("stratum_host", "0.0.0.0"),
        "stratum_port": args.stratum_port or server.get("stratum_port", 3333),
        "genesis_difficulty": args.genesis_difficulty
        or config.get("new_chain", {}).get("genesis_difficulty", 2**24),
        "start_share_difficulty": config.get("stratum", {}).get("start_share_difficulty", 65536),
        "max_line_bytes": config.get("stratum", {}).get("max_line_bytes", 16384),
        "web_host": args.web_host or server.get("web_host", "0.0.0.0"),
        "web_port": args.web_port or server.get("web_port", 8080),
        "downloads_dir": Path(server.get("downloads_dir", "/opt/classcoin/downloads")),
        "web_https_port": (args.web_https_port if args.web_https_port is not None
                           else server.get("web_https_port", 8443)),
        "api_clients_file": Path(args.api_clients or node_api.get(
            "clients_file", str(HERE / "api_clients.toml"))),
        "node_api_host": args.node_api_host or node_api.get("host", "0.0.0.0"),
        "node_api_port": args.node_api_port or node_api.get("port", 8332),
        "node_api_tls": args.node_api_tls or node_api.get("tls", "off"),
    }
    settings["tls_dir"] = Path(args.tls_dir or node_api.get(
        "tls_dir", str(settings["data_dir"] / "tls")))
    admin_settings = config.get("admin", {})
    settings["admin_allow_file"] = Path(args.admin_allow or admin_settings.get(
        "allow_file", str(HERE / "admin_allow.txt")))
    settings["admin_require_https"] = bool(admin_settings.get("require_https", True))
    settings["public_host"] = args.public_host or server.get("public_host", "")
    settings["skin_file"] = Path(args.skin or config.get("skin", {}).get(
        "file", str(skinmod.DEFAULT_SKIN)))
    return settings


# ---------- Server keys ----------

def load_or_make_keys(data_dir: Path) -> dict[str, str]:
    """Load the server's private keys (hex), or make them the first time.

    admin signs parameter changes. MINE_ESCROW, CENTRAL_BANK and BOUNTY_ESCROW
    hold game money. This file is secret: only the classcoin user may read it.
    """
    path = data_dir / KEYS_FILE
    if path.exists():
        with open(path) as f:
            keys = json.load(f)
        for name in KEY_NAMES:
            if name not in keys:
                raise RuntimeError(f"{path} is missing the {name} key")
        return keys
    keys = {}
    for name in KEY_NAMES:
        keys[name] = txmod.private_key_to_hex(txmod.new_private_key())
    data_dir.mkdir(parents=True, exist_ok=True)
    # Create the file so only the owner can read it, BEFORE writing secrets.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(keys, f, indent=2)
    log.info("Made new server keys in %s", path)
    return keys


def address_of(key_hex: str) -> str:
    return txmod.address_from_pubkey(txmod.pubkey_hex(txmod.private_key_from_hex(key_hex)))


# ---------- The chain ----------

def open_chain(database: dbmod.Database, keys: dict[str, str], genesis_difficulty: int) -> Chain:
    """Load the saved chain, or start a new one if there is none."""
    the_chain = dbmod.load_chain(database)
    if the_chain is not None:
        if the_chain.admin_address != address_of(keys["admin"]):
            log.warning("WARNING: server_keys.json does not match this chain's admin.")
        return the_chain
    log.info("No chain found. Started a NEW chain.")
    return dbmod.start_chain(database, adminmod.new_genesis(keys, genesis_difficulty))


def friendly(number: float) -> str:
    """Show a number with commas, like 12,345."""
    if number >= 100:
        return f"{number:,.0f}"
    return f"{number:,.2f}"


def make_block_handler(node: Node, pool: StratumServer):
    """Return the function the pool calls after it adds a block."""

    def on_block(block: Block, how: str, session: Session) -> None:
        node.block_added(block, how)
        the_chain = node.chain   # read it each time: a reset swaps in a new chain
        coinbase = block.txs[0]
        entry = the_chain.get(block.hash_hex())
        height = entry.height if entry else "?"
        paid_to = coinbase.to
        for name, address in the_chain.system_addresses.items():
            if address == coinbase.to:
                paid_to = name
        next_difficulty = chain.difficulty(the_chain.next_bits())
        message = (f"Block {height} found by {session.name()}. "
                   f"{txmod.format_coins(coinbase.amount)} coins went to {paid_to}. "
                   f"Next difficulty {friendly(next_difficulty)}. "
                   f"Rigs online: {', '.join(pool.connected_rigs()) or 'none'}.")
        if how == chain.REORG:
            message += " (This switched the chain to a branch with more work.)"
        if how == chain.SIDE:
            message = f"Side-branch block at height {height} from {session.name()}."
        log.info(message)

    return on_block


# ---------- Run ----------

class EmbeddedServer(uvicorn.Server):
    """uvicorn, running inside OUR event loop.

    Normally uvicorn takes over Ctrl+C and SIGTERM. classcoind handles
    those itself (so everything stops together), so we turn that off.
    """

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def make_http_server(app, tls_options: dict | None = None) -> EmbeddedServer:
    """One quiet uvicorn server for a FastAPI app.

    We load the config here, so a broken TLS file is an error we can catch.
    """
    config = uvicorn.Config(app, log_config=None, log_level="warning", access_log=False,
                            lifespan="off", timeout_graceful_shutdown=2, **(tls_options or {}))
    config.load()
    return EmbeddedServer(config)


def open_listen_socket(host: str, port: int) -> socket.socket:
    """Open the TCP port ourselves.

    If uvicorn opens it and the port is busy, uvicorn exits the WHOLE
    program. Doing it here turns that into a normal error we can log.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.listen(100)
    sock.setblocking(False)
    return sock


async def start_http(app, host: str, port: int, what: str,
                     tls_options: dict | None = None) -> tuple[EmbeddedServer, asyncio.Task]:
    """Start one web server. Raises OSError (port busy) or ssl.SSLError (bad cert)."""
    server = make_http_server(app, tls_options)
    sock = open_listen_socket(host, port)
    task = asyncio.get_running_loop().create_task(server.serve(sockets=[sock]))
    while not server.started:
        if task.done():
            sock.close()
            raise RuntimeError(f"{what} could not start: {task.exception()}")
        await asyncio.sleep(0.05)
    return server, task


def load_node_api_clients(path: Path) -> list[nodeapi.ApiClient] | None:
    """Read api_clients.toml. None means: keep the Node API off."""
    try:
        clients = nodeapi.load_api_clients(path)
    except (nodeapi.ApiClientError, tomllib.TOMLDecodeError) as err:
        log.error("api_clients.toml has a mistake, Node API stays OFF: %s", err)
        return None
    if clients is None:
        log.info("Node API is off (no %s).", path)
        return None
    if len(clients) == 0:
        log.info("Node API is off (no clients in %s).", path)
        return None
    return clients


def node_api_tls_options(mode: str, folder: Path) -> dict:
    """uvicorn settings for the chosen encryption level.

    off  = plain HTTP. Anyone on the network can read AND change the traffic.
    tls  = encrypted. The server proves who it is with node-api.crt.
    mtls = tls, and the client must ALSO show a cert signed by our CA.
    Raises CertError if a needed file is missing. We never fall back to
    plain HTTP by ourselves: a quiet downgrade is an attack, not a feature.
    """
    if mode not in TLS_MODES:
        raise certs.CertError(f"tls must be one of {', '.join(TLS_MODES)}, not {mode!r}")
    if mode == "off":
        return {}
    cert_file = folder / certs.SERVER_CERT
    key_file = folder / certs.SERVER_KEY
    ca_file = folder / certs.CA_CERT
    needed = [cert_file, key_file]
    if mode == "mtls":
        needed.append(ca_file)
    for path in needed:
        if not path.exists():
            raise certs.CertError(f"{path} is missing (see server/certs.py)")
    options = {"ssl_certfile": str(cert_file), "ssl_keyfile": str(key_file)}
    if mode == "mtls":
        options["ssl_ca_certs"] = str(ca_file)
        options["ssl_cert_reqs"] = ssl.CERT_REQUIRED
    return options


def web_https_options(settings: dict) -> dict | None:
    """TLS files for the HTTPS web site, or None (HTTPS stays off).

    Browsers only allow wallet crypto on HTTPS pages, so the browser
    wallet needs this. It uses the same server cert as the Node API.
    """
    if not settings["web_https_port"]:
        return None
    try:
        return node_api_tls_options("tls", settings["tls_dir"])
    except certs.CertError as err:
        log.info("Web HTTPS is off: %s. The browser wallet needs it.", err)
        return None


TLS_DESCRIPTIONS = {
    "off": "with NO encryption (tls = off). Anyone on the network can read and change it",
    "tls": "with TLS. Clients should check the server cert against ca.crt",
    "mtls": "with mutual TLS. Clients need a cert signed by our CA",
}


class NodeApiService:
    """The Node API listener (port 8332). SIGHUP restarts it with fresh settings."""

    def __init__(self, node: Node) -> None:
        self.node = node
        self.server: EmbeddedServer | None = None
        self.task: asyncio.Task | None = None
        self.mode = "off"
        self.busy = False

    @property
    def running(self) -> bool:
        return self.server is not None

    async def start(self, settings: dict) -> None:
        """Start if api_clients.toml has clients. Any problem = stay off and say why."""
        clients = load_node_api_clients(settings["api_clients_file"])
        if clients is None:
            return
        mode = settings["node_api_tls"]
        try:
            options = node_api_tls_options(mode, settings["tls_dir"])
            app = nodeapi.make_node_api_app(self.node, clients)
            self.server, self.task = await start_http(
                app, settings["node_api_host"], settings["node_api_port"], "Node API", options)
        except (certs.CertError, OSError, ssl.SSLError, RuntimeError) as err:
            log.error("Node API stays OFF: %s", err)
            return
        self.mode = mode
        log.info("Node API listening on %s:%d %s.", settings["node_api_host"],
                 settings["node_api_port"], TLS_DESCRIPTIONS[mode])
        log.info("Node API clients: %s.", ", ".join(c.name for c in clients))

    async def stop(self) -> None:
        if self.server is None or self.task is None:
            return
        self.server.should_exit = True
        await self.task
        self.server = None
        self.task = None

    async def reload(self, args: argparse.Namespace) -> None:
        """Read config.toml and api_clients.toml again, then restart the listener."""
        if self.busy:
            return
        self.busy = True
        try:
            try:
                settings = load_settings(args)
            except (OSError, tomllib.TOMLDecodeError) as err:
                log.error("config.toml has a mistake, Node API not changed: %s", err)
                return
            await self.stop()
            await self.start(settings)
        finally:
            self.busy = False


async def push_dashboard_forever(node: Node) -> None:
    """Every few seconds, send fresh dashboard numbers to live browsers."""
    while True:
        await asyncio.sleep(DASHBOARD_PUSH_SECONDS)
        try:
            node.publish_dashboard()
        except Exception:
            log.exception("dashboard push failed (will try again)")


async def run(settings: dict, args: argparse.Namespace) -> None:
    database = dbmod.Database(settings["data_dir"] / "chain.db")
    keys = load_or_make_keys(settings["data_dir"])
    the_chain = open_chain(database, keys, settings["genesis_difficulty"])
    try:
        skin = skinmod.load_skin(settings["skin_file"])
    except skinmod.SkinError as err:
        log.error("Skin problem, using the ClassCoin look: %s", err)
        skin = skinmod.Skin()
    log.info("Skin: %s (%s, counted in %s).", skin.resource, skin.symbol, skin.unit)
    node = Node(the_chain, database, skin.resource, skin)
    pool = StratumServer(the_chain, database, {}, settings["start_share_difficulty"],
                         settings["max_line_bytes"])
    node.pool = pool

    def mempool_txs() -> list:
        return node.mempool.txs()   # always the CURRENT mempool (a reset makes a new one)

    pool.tx_source = mempool_txs
    pool.on_block = make_block_handler(node, pool)
    admin = adminmod.Admin(node, keys, settings["data_dir"], settings["genesis_difficulty"])
    try:
        admin.import_rigs_file(settings["rigs_file"])
    except stratum.RigFileError as err:
        log.error("rigs.toml has a mistake, not imported: %s", err)
    admin.load_rigs_into_pool()
    admin.restore_pause_setting()
    game = Game(node, keys)
    node.game = game
    pool.on_flags = game.on_flags
    rigs = pool.rigs

    https_options = web_https_options(settings)
    https_port = settings["web_https_port"] if https_options else None
    web_app = web.make_web_app(node, https_port, settings["tls_dir"] / certs.CA_CERT,
                               settings["downloads_dir"] / "wheels")
    token = adminweb.load_or_make_token(settings["data_dir"] / "admin_token")
    auth = adminweb.AdminAuth(token, adminweb.AllowList(settings["admin_allow_file"]),
                              settings["admin_require_https"])
    adminweb.install(web_app, admin, auth)
    playerweb.install(web_app, game)
    web_app.state.http_port = settings["web_port"]
    web_app.state.public_host = settings["public_host"]
    joinweb.install(web_app, access.JoinCodes(database, admin))
    moduleapi.install(web_app, access.ApiTokens(database, admin))
    web_servers = []
    web_servers.append(await start_http(web_app, settings["web_host"],
                                        settings["web_port"], "Web site"))
    log.info("Web site listening on %s:%d (plain HTTP).", settings["web_host"],
             settings["web_port"])
    if https_options:
        web_servers.append(await start_http(web_app, settings["web_host"], https_port,
                                            "Web site (HTTPS)", https_options))
        log.info("Web site also on HTTPS %s:%d. The browser wallet works there.",
                 settings["web_host"], https_port)
    node_api = NodeApiService(node)
    await node_api.start(settings)

    await pool.start(settings["stratum_host"], settings["stratum_port"])
    log.info("%s node ready. Chain %s, height %d, difficulty %s.",
             skin.resource, the_chain.chain_id, the_chain.height,
             friendly(chain.difficulty(the_chain.next_bits())))
    log.info("Stratum listening on %s:%d. Rigs registered: %s.",
             settings["stratum_host"], pool.port(), ", ".join(sorted(rigs)) or "none")
    pusher = asyncio.get_running_loop().create_task(push_dashboard_forever(node))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.add_signal_handler(signal.SIGINT, stop.set)

    ticker = loop.create_task(tick_schedules_forever(admin))

    def on_sighup() -> None:
        """`systemctl reload`: re-read the rig registry, config.toml [node_api], api_clients.toml."""
        admin.load_rigs_into_pool()
        loop.create_task(node_api.reload(args))

    loop.add_signal_handler(signal.SIGHUP, on_sighup)
    await stop.wait()
    log.info("Stopping.")
    pusher.cancel()
    ticker.cancel()
    node.feed.close_all()          # end live dashboard streams before the web servers stop
    await asyncio.sleep(0.2)
    for web_server, web_task in web_servers:
        web_server.should_exit = True
    await node_api.stop()
    for web_server, web_task in web_servers:
        await web_task
    await pool.stop()
    database.close()


async def tick_schedules_forever(admin: adminmod.Admin) -> None:
    """Start and end scheduled param changes on time."""
    while True:
        await asyncio.sleep(SCHEDULE_TICK_SECONDS)
        try:
            admin.tick()
        except Exception:
            log.exception("schedule tick failed (will try again)")


def main() -> None:
    logging.basicConfig(stream=sys.stdout, level=logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    args = parse_args()
    settings = load_settings(args)
    asyncio.run(run(settings, args))


if __name__ == "__main__":
    main()
