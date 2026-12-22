# ClassCoin — Classroom Blockchain + Mining Game

(Working name. The name and look come from a SKIN file picked in
`server/config.toml`; see "Skins: one server per resource".)

A from-scratch, fully controllable proof-of-work blockchain plus a
Clash-of-Clans-style economy game for a 12th-grade Computer Networking &
Security classroom. ~17-19 students, a smaller number of
Raspberry Pi 4 mining rigs that students fight over. The instructor must be
able to change almost anything live and wipe everything back to zero coins
at any time.

## Skins: one server per resource

The mining process stands in for ANY resource. The same software runs as
ClassCoin, Electricity, Water, Corn, Crude Oil or Research Credits: one
Ubuntu server per resource, each branded by a skin
(`server/skins/*.toml`, chosen with `[skin] file` in config.toml or
`--skin`). A skin sets words (resource, unit, symbol, produce/producing,
rig(s), flag(s), collector, vault, emblem, tagline) and colors only.

- **A skin NEVER changes the protocol.** Signing prefixes, header, address
  format and the Node API are identical everywhere. Every server is its
  own chain with its own chain_id, so nothing signed for one resource can
  be replayed on another.
- **One key, one address, every resource** (instructor decision): a
  student's address is the same on all servers, with separate balances.
- Student-facing text must use the skin words (templates get `skin`, JS
  reads `document.body.dataset`, colors come from `/skin.css`). JSON
  field names (`amount_coins`, ...) are API and stay as they are.
  `tests/test_skin.py` renders the student pages as Water and fails if the
  word "coin" shows. Instructor pages (admin, coinctl) may say "coins".
- `/api/info` and the Node API `/v1/info` report `resource`, `symbol`,
  `unit`, so wallets and Rosenbank can label each chain.
- Economics differ through live params (reward, halving, caps, events).
  Later, NOT built yet: spoilage (balances that decay: a chain rule) and
  recipes across resources (a separate service, like the bank).

## Two parts, one repo

This one repo (`/opt/classcoin`) holds both halves of the system:

- **The server** (Ubuntu 24.04 VM): everything under `server/`, plus
  `wallet/`, `coinctl.py`, `systemd/classcoind.service` and `tests/`.
  Set up by `server-setup.sh`. Full Python 3.12 venv, allowed deps only.
- **The Pi miner**: `miner/miner.py` and `miner/install.sh`, plus
  `systemd/classcoin-miner.service`. The server hosts these files; Pis
  download them. Much stricter rules (see Hard constraints 1 and 2).

Before editing a file, check which side it runs on and follow that side's
rules. Code shared by both sides does not exist: the miner copies the few
things it needs (header layout, hashing) using stdlib only.

## Secrets never go in git

The repo is pushed to GitHub. These stay gitignored and must never be
committed: `data/` (chain DB, `server_keys.json`), `server/rigs.toml`,
`server/api_clients.toml`, `server/secrets.toml`, any `*.env`, any private
key. Only `*.example.*` versions are committed, with fake values.

## Hard constraints (do not violate)

1. **The Pi is a miner only.** `miner/miner.py` is ONE file, standard
   library ONLY. No pip, no compiling, no venv on the Pi. It must run on
   **Python 3.9+** (Cyber City Pis may still be on Bullseye), on both 32-bit
   (armhf) and 64-bit OS, on Pi 3, Pi 4, Pi 5 and Zero 2 W. That means: no
   `match`, no `X | Y` unions outside annotations, and
   `from __future__ import annotations` at the top. If something can't be
   done with stdlib, it belongs on the server.
2. **Mining must never break a Cyber City Pi's real job.** Many rigs also run
   train control, kiosks, displays and other city systems. The miner is
   always lowest priority, throttles on heat, and can be limited or paused
   per rig from the admin site.
3. **The server is the node and the game.** Ubuntu 24.04 VM on Proxmox,
   Python 3.12 in a venv at `/opt/classcoin/venv`. Dependencies allowed:
   fastapi, uvicorn, jinja2, cryptography, paho-mqtt, pytest, and httpx
   (tests only, for FastAPI's TestClient; never imported by server code).
   Nothing else without asking. The Pi miner uses none of these (see 1).
4. **Air-gapped friendly.** No internet access assumed at runtime. No CDNs in
   web pages. The server hosts the miner and install script itself.
5. **Readable by students.** Students read below grade level and some are ESL
   (Spanish, Russian/Ukrainian). Code comments are short, plain-English
   sentences. Short functions, type hints, no clever one-liners, no
   metaprogramming. Prefer explicit over compact.
6. **Total reset.** `coinctl reset` wipes all chain AND game data and creates
   a new genesis block with a new chain ID. Old miners reconnect and keep
   working; old blocks/shares/transactions/flags become invalid. A Hall of
   Fame table survives resets.
7. **Coins are not grades.** Nothing in the code converts coins, items or
   leaderboard rank into grades. There is no cash-out to real money and no
   gambling mechanics (no loot boxes, no random-reward purchases, no betting).
   Real classroom rewards (prizes, range services) are sold for RosenBucks
   in the Rosenbank store at fixed prices, not in the ClassCoin shop.
8. **Chain = money, game = everything else.** Coin balances live only on the
   chain. Collectors, vault levels, flags, shields, items, achievements and
   bounties live in game tables. Any coin movement the game causes is a real
   on-chain transaction. Never store a coin balance in a game table.

## Architecture

One daemon on the server, `classcoind`, runs in a single asyncio event loop:

- **Node**: chain rules, block validation, mempool, balances (SQLite, WAL mode)
- **Stratum-lite server**: TCP port 3333, line-delimited JSON-RPC
- **Game engine**: rigs, flags, payout splits, collectors, vaults, shop
- **Web**: FastAPI on port 8080 — projector dashboard, explorer, player pages,
  wallet, admin site, and file hosting for the Pi miner
- **MQTT publisher** (optional): events to the Cyber City Mosquitto broker

One process = one SQLite writer = no locking headaches. `coinctl` (CLI) talks
to the admin API on localhost.

```
classcoin/
  CLAUDE.md
  README.md
  server/
    classcoind.py      # entry point; starts node + stratum + game + web
    config.toml        # boot-time settings only (ports, paths, secrets)
    params.py          # live parameters: defaults, validation, change log
    chain.py           # Block, header, hashing, merkle, difficulty, validation
    tx.py              # transactions, signatures, addresses
    state.py           # balances + account nonces, rebuilt from blocks
    mempool.py         # signed txs waiting for a block
    db.py              # SQLite schema + queries
    node.py            # Node: ties chain, db, mempool, index, pool, live feed
    explorer.py        # tx/address index (follows reorgs) + JSON views
    stratum.py         # stratum-lite server, jobs, shares, vardiff, rig.flags
    game/
      store.py         # game tables (player_state, rig_flags, game_events)
      players.py       # passwords, flag tokens, wallet links, signed game requests
      rigs.py          # flag changes and payout split math (pure functions)
      economy.py       # Game: judge flags, pay rig blocks, collectors, collect
      shop.py          # in-game shop (game items only), purchases
      combat.py        # shields, raid caps, takeover events
      bounties.py      # instructor + player bounties
      achievements.py  # skill badges
      events.py        # scheduled events (gold rush, etc.)
    skin.py            # skins: words + colors (never the protocol)
    skins/             # classcoin, electricity, water, corn, oil, research
    web.py             # FastAPI routes (port 8080, HTTPS copy on 8443)
    nodeapi.py         # Node API (port 8332)
    certs.py           # classroom CA + server/client certs (no internet)
    admin.py           # admin actions (params, schedules, rigs, players, reset...)
    adminweb.py        # /admin site + /admin/api (allowlist, HTTPS, token)
    playerweb.py       # /login, /player/{alias}, link wallet, /api/game/collect
    mqtt.py            # optional event publisher
    templates/  static/
  miner/
    miner.py           # stdlib-only Pi miner
    screen.py          # stdlib-only status screen for a Pi with a small LCD
    install.sh         # served at http://SERVER:8080/install.sh
  wallet/
    wallet.py          # CLI wallet; `py wallet.py install` gets cryptography
    fetch_wheels.sh    # run once while online: wheels served at /wheels/
  coinctl.py           # instructor CLI
  systemd/             # classcoind, classcoin-miner, classcoin-screen services
  docs/
    protocol.md        # stratum-lite vs real Stratum differences
    node_api.md        # Node API + message signing, for other services
    rules_of_engagement.md
    labs/              # student lab handouts
  tests/
```

## Live parameters

Everything adjustable at runtime lives in `params.py` with a default, a type,
a min/max, and a one-line plain-English description (shown on the admin
page). Rules:

- Changes apply to the NEXT block or the next game tick. Never retroactive.
- Every change is a **governance transaction** signed by the admin key and
  recorded on-chain, so future P2P nodes (Phase 8) all agree on the rules.
- Every change is logged as an event and announced on the projector
  dashboard (e.g. "GOLD RUSH: block reward 2x for 15 minutes").
- The admin site can schedule changes ("2x reward from 13:00 to 13:15") and
  they revert automatically.

**Live:** target block time, difficulty override, block reward, halving
interval, min fee, share difficulty target, job refresh interval,
all lab toggles, all game numbers (payout split mode, hold-time cap,
collector caps, vault levels and prices, shop prices, shield length, raid
cap, baseline income, bounty limits, allow_personal_miners).

**Server settings, NOT chain params:** pausing the whole network. A
governance tx can't un-pause a chain that isn't making blocks, so pause
lives in the daemon (admin site / `coinctl pause`), stops sending jobs, and
is never recorded on-chain. Per-rig pauses are also server settings.

**Reset-only** (fixed for the life of a chain): header format, units, hash
function, address format, genesis.

## Chain rules

- **Units**: integers only. 1 coin = 100,000,000 base units. Never floats.
- **Header**: 80 bytes, big-endian, fixed layout (deliberately mirrors Bitcoin
  so the concepts transfer; we skip Bitcoin's byte-reversal quirks and say so
  in comments):
  `version u32 | prev_hash 32B | merkle_root 32B | timestamp u32 | bits u32 | nonce u32`
- **Block hash**: `sha256(sha256(header))`. Valid if `int(hash) <= target`.
- **bits**: Bitcoin compact target encoding. Provide `bits_to_target()` and
  `target_to_bits()` with tests. Dashboard shows "difficulty" =
  `max_target / target` as a friendly number.
- **Merkle root**: Bitcoin-style pairwise double-SHA256 over txids,
  duplicating the last one when the count is odd.
- **Difficulty retarget**: EVERY block, based on the last 20 block times,
  aiming at the live `target_block_seconds` (default 60). Clamp change to 4x
  per block. Small networks swing hard (class starts, class leaves, the
  weekend), so per-block is required. Admin can override.
- **Reward**: live `block_reward` (default 50 coins) + fees. Optional halving.
- **Fork choice**: most cumulative work wins, NOT longest chain. Single node
  for now, but write the code so P2P is additive, not a rewrite.
- **Timestamps**: reject blocks more than 2 minutes in the future or not
  later than the median of the last 11 blocks.

## Accounts and transactions

- **Account model** (balances + per-account nonce), not UTXO. The nonce
  prevents replay attacks (teachable).
- **Keys**: Ed25519 via `cryptography`. Address =
  `"cc" + sha256(pubkey).hexdigest()[:40]`.
- **Aliases**: each player has an alias (e.g. `jsmith`) tied to their
  address. Anywhere that accepts an address also accepts an alias.
- **Tx types**: `transfer`, `coinbase`, `governance` (admin-signed param
  change), `burn` (coins destroyed, used by coin sinks).
- **Tx fields**: `type, from_pubkey, to, amount, fee, nonce, memo, signature`;
  txid = sha256 of the canonical serialization (sorted-key compact JSON,
  without the signature). `memo` max 64 chars (used for shop purchases,
  bounty claims, and player-to-player deals).
- **Special server addresses** (keys held by the server, listed on the
  dashboard so the money flow is transparent):
  `MINE_ESCROW` (receives rig coinbase rewards), `CENTRAL_BANK` (the
  treasury: receives unclaimed coins and non-burned shop purchases),
  `BOUNTY_ESCROW` (holds posted bounties). The `CENTRAL_BANK` key belongs to
  the instructor; it is how the instructor funds the optional Rosenbank
  exchange (separate service, see "Node API").

### Unclaimed coins go to CENTRAL_BANK
Every case is a real, logged on-chain transfer, shown on the dashboard:
- A rig block with no valid flag holders.
- Collector production above `collector_cap`.
- Collector balances of players who haven't collected in
  `unclaimed_after_days` (live param, default 7). Swept once a day.
- All collector balances at `season-end`, before the Hall of Fame is written.
- Unclaimed block fees stay burned (chain rule from Phase 1), not swept.

## Stratum-lite protocol (TCP 3333)

Line-delimited JSON-RPC, intentionally plaintext and shaped like real
Stratum v1 so Wireshark captures look familiar. Document every difference
from real Stratum in `docs/protocol.md`.

- `mining.subscribe` → returns session id + extranonce
- `mining.authorize [ "<rig_id>.<worker>", "<rig_key>" ]` — rigs are
  registered by the instructor; each gets a rig key at install time.
  If live param `allow_personal_miners` is true, a player alias is also
  accepted and that player gets the whole reward (off by default, because
  it bypasses the rig game).
- `mining.set_difficulty [share_difficulty]` (server → miner)
- `mining.notify [job_id, header_prefix_hex, share_target_hex, clean_jobs]`
  where `header_prefix_hex` is the first 76 bytes of the header (everything
  except the nonce). Per-connection template; for rigs the coinbase pays
  `MINE_ESCROW` with the rig id in the coinbase data.
- `mining.submit [worker, job_id, nonce_hex]` → accepted / rejected + reason
- `rig.flags [ [ {"name": "jsmith", "token": "..."} , ... ] ]` — sent by the
  miner every 30 s with the contents of the rig's flag directory (see Game).
- New job every 30 s and immediately on every new block (`clean_jobs=true`).
- **Vardiff**: per-session share target aiming for ~1 share every 10 s.

## Pi miner (`miner/miner.py`)

- Stdlib only: `socket, json, hashlib, hmac, struct, multiprocessing, time,
  argparse, os`.
- One worker process per core (4), each scanning its own slice of the 32-bit
  nonce space.
- SHA-256 midstate trick: hash the first 64 header bytes once, then
  `.copy()` and update with the last 16 bytes per nonce. Comment it as a
  lesson: "real miners optimize like this."
- Reads `/opt/classcoin/flags/` every 30 s and sends `rig.flags`. Each file
  is named after a player alias and contains that player's flag token. The
  miner does not judge flags; the server does.
- Auto-reconnect with backoff. Drop work instantly on `clean_jobs`.
- Usage: `python3 miner.py --pool SERVER:3333 --rig pi03 --key RIGKEY`
- Plain-English status line every 5 s:
  `Speed: 812 kH/s | Shares: 14 ok, 0 bad | Blocks: 1 | Flags: jsmith, akoval`
- **Being a good guest on city Pis:**
  - Worker count defaults to all cores on `dedicated` rigs and 1 on `city`
    rigs. The server can change it live (see `rig.config`).
  - Thermal throttle: read `/sys/class/thermal/thermal_zone0/temp`. At or
    above `temp_pause_c` (default 75) pause all workers; resume below
    `temp_resume_c` (default 68). Never let a rig hit the Pi's own 80 C
    throttle.
  - Pause instantly when the server says so (no restart needed).
- `rig.status` (miner → server, every 30 s, can ride with `rig.flags`):
  `{model, os_bits, python, cores, workers, temp_c, paused_reason, khs}`.
  Model comes from `/proc/device-tree/model`.
- `rig.config` (server → miner, any time): `{workers, paused,
  temp_pause_c, temp_resume_c}`. The miner applies it without restarting.
- `install.sh`: copies miner.py to `/opt/classcoin`, creates the
  `classcoin` system user and `/opt/classcoin/flags/` owned by it, asks for
  rig id, rig key and rig class (`dedicated` or `city`), installs + enables
  `classcoin-miner.service`. The miner never runs as root.
- `classcoin-miner.service` runs as user `classcoin` with `Nice=19`,
  `CPUSchedulingPolicy=idle` (only uses CPU nothing else wants),
  `IOSchedulingClass=idle`, `MemoryMax=128M`, `Restart=always`. City rigs
  also get `CPUQuota=100%` (one core's worth) as a hard ceiling on top of
  the worker count.
- **Small screens** (`miner/screen.py`, optional, its own service): same
  rules as the miner (one file, stdlib only, Python 3.9+). No desktop, no
  browser: it draws into `/dev/fbN`. `miner.py --status-file` writes the
  numbers (never the key) to `/run/classcoin-miner/status.json`; the skin
  words and colors come from the server's `/api/skin`. `install.sh` turns it
  on when it finds an LCD, and turns the desktop off. `SCREEN=off` undoes
  that. A `city` rig's screen is never taken without `SCREEN=on`.
  `/pi` is a script that sets up only the screen on a Pi that is not a rig
  yet (address + "NOT SET UP YET"). `problem()` picks the message.

## Game layer

### Starting numbers (Season 1: 4 dedicated rigs, ~18 players)
These are the `params.py` defaults. All are live and will be tuned in class.

| Param | Default | Why |
|---|---|---|
| `target_block_seconds` | 60 | ~3,000 coins/hour across the network |
| `block_reward` | 50 | |
| `max_flags_per_rig` | 4 | 16 slots for ~18 players: not everyone fits, so people fight |
| `split_mode` | `time_weighted` | |
| `hold_cap_minutes` | 120 | Long holders earn most, newcomers still earn |
| `baseline_income_per_block` | 0.5 | ~30 coins/hour each, even with no flags |
| `collector_cap` | 500 | ~3 hours of average income; must collect a few times a day |
| Vault levels (capacity / upgrade cost, burned) | L1 1,000 / free, L2 2,500 / 600, L3 6,000 / 1,800, L4 15,000 / 5,000 | |
| `shield_minutes` | 120 | |
| `new_player_shield_days` | 3 | |
| `raid_cap_percent` | 20 | |
| `temp_pause_c` / `temp_resume_c` | 75 / 68 | |

Adding rigs does NOT add coins: block time is fixed, so difficulty rises
and network output stays ~3,000 coins/hour. Each rig's share shrinks, and
slow city rigs (1 throttled core) will rarely win a block. That is what the
per-rig payout multiplier is for: a multiplier above 1.0 pays the extra out
of `CENTRAL_BANK` as a real transfer. If `CENTRAL_BANK` can't cover it, the bonus is skipped
and the admin page shows a warning. Watch supply vs burned on the dashboard
and adjust rewards or prices if it gets out of balance.

### Players
Individual players only. No built-in clans. Students may form alliances,
crews or gangs on their own; the game supports that socially through
transfers, memos, bounties, and cosmetic crew tags (below), but no game
mechanic shares ownership between players.

Each player has: alias, address, flag token, collector, vault level,
shield-until time, achievements, and optional crew tag.

- **Roster**: the instructor imports `server/roster.csv` (gitignored, real
  names = student data) with columns `first,last,alias`. The instructor
  assigns every alias. **Only aliases ever appear on public pages and the
  projector**; real names show only on admin pages.
- **Player login uses passwords** (instructor's choice: more to attack and
  teach). Hash with stdlib `hashlib.scrypt` (argon2 is not an allowed
  ClassCoin dependency). Password weaknesses (no lockout, weak rules) can
  be lab toggles, defaults decided when Phase 6 is built.
- **Flag folder permissions on the rigs are DEFERRED** to the very end of
  Phase 6 (instructor decision). `install.sh` keeps `0755` until then.

**Flag token** = `HMAC-SHA256(server_flag_secret, alias)` hex, shown on the
player's own page. A flag file is only valid if its token matches its name.
This stops planting flags for fake names. Rotating the secret (admin button)
invalidates every flag at once.

### Rigs and King of the Hill
- **Rig classes:**
  - `dedicated` — the 4 starting mining Pis. Full speed, all cores.
  - `city` — any Cyber City Pi added later (train control, kiosks, Cyber
    Cube, etc.). Throttled, and each has a `city_system` label shown on the
    dashboard ("pi-train: DCC train control").
- **Per-rig settings** (admin site, live, pushed with `rig.config`):
  workers, paused, temp limits, max flags, payout multiplier (so a slow city
  rig can still be worth fighting over; paid from `CENTRAL_BANK`), blackout, and a mining schedule
  (e.g. pause pi-train during demo days).
- The rig map on the dashboard shows each rig's model, temperature, speed,
  paused reason, and flag holders.
- A rig is a registered Pi. Every block a rig finds pays `MINE_ESCROW`; the
  game then splits that reward among the rig's valid flag holders and adds
  each share to their **collector**.
- **Hold time is tracked server-side.** First time the server sees a valid
  flag on a rig = start time. If a report comes in without that flag, its
  timer resets to zero. File mtimes are ignored (students can fake them with
  `touch -d`).
- Max flags counted per rig: live param (default 4).
- **Split modes** (live param):
  - `time_weighted` (default): weight = minutes held, capped at
    `hold_cap_minutes` (default 120)
  - `ranked`: oldest to newest get 50 / 30 / 20 (configurable list)
  - `king`: oldest flag takes 100%
- A rig with no valid flags pays its rewards to `CENTRAL_BANK` (the house wins).
- Accepted reality, document it in the labs: whoever controls a rig
  controls what its miner reports. A compromised host can lie. Defenders can
  respond with file integrity checks, hardening, and monitoring.

### How payouts work (built in Phase 6a)
- Only blocks whose coinbase pays `MINE_ESCROW` (rig blocks) are game money.
  Each is paid once (`game_last_height`).
- **Baseline comes out of the rig block's reward first** (every player gets
  `baseline_income_per_block`, scaled down if the reward can't cover it),
  then the rest is split among the rig's counted flag holders.
- Blackout rig, unknown rig, or no counted holders: the rest goes to
  `CENTRAL_BANK`. Collector overflow too. Owed coins are swept
  `MINE_ESCROW -> CENTRAL_BANK` as one real transfer per block.
- Payout % under 100 keeps the difference for the bank; over 100 pays the
  bonus `CENTRAL_BANK -> MINE_ESCROW` first (skipped + admin warning if the
  bank can't cover it).
- **Promise:** `MINE_ESCROW` always holds at least the sum of collectors
  (+ owed sweep). The admin page shows this check.
- **Collect is a signed game request**, its own signing domain
  `"ClassCoin Game Request\n" + chain_id + "\n" + canonical JSON`
  `{"action":"collect","address":...,"time":...}`: 5-minute window, each
  signature usable once, address must be the player's linked address.
  No password needed: the key is the proof. The password protects the
  player page (flag token, linking).
- Players link a wallet by signing a one-time `classcoin-link:<alias>:<random>`
  message on their page (or admin sets the address).
- Starting passwords: `coinctl player passwords` (or the admin page) makes
  readable ones, shown once, for the instructor to hand out. Login over
  plain HTTP is allowed on purpose (sniffing lab); the page warns and
  points to HTTPS. LAB TOGGLE `limit_player_logins` (default true).
- Reset rotates the flag secret (old flag files die) and wipes game tables;
  accounts (roster + passwords) stay.

### Collector → Vault (the gold mine loop)
- Collector = pending coin owed to a player, held in `MINE_ESCROW`.
  It has a cap (live param). Production beyond the cap is lost and goes to
  `CENTRAL_BANK`. Players have to show up and collect.
- **Collect** = player clicks Collect (or runs `wallet.py collect`), signing a
  request with their key; the server sends a real transfer from
  `MINE_ESCROW` to the player's address.
- **Vault** = the player's on-chain wallet. Vault level sets the most a
  collect can fill it to: if balance >= vault capacity, collecting is blocked
  until they spend or upgrade. Coins received from other players are never
  blocked (so a crew boss can hold a pile, but then can't collect their own
  mining until they spend).
- **Accepted loophole (bank lesson, do NOT "fix"):** a player can deposit
  coins in Rosenbank to drop below vault capacity and keep collecting. Real
  people use banks to game rules too.
- **Baseline income**: every player's collector gets a small amount per
  block regardless of rigs (live param), so nobody gets wiped out and quits.

### In-game shop (MOVED OUT: a separate service, decided 2026-11-05)
The instructor decided the shop will be its own entity, like Rosenbank,
talking to ClassCoin through the Node API. The text below is kept as the
design for that service. Do not build it inside classcoind.

- Purchases are on-chain transfers to `CENTRAL_BANK` with the item id in `memo`.
  The game grants the item when the tx is confirmed.
- Upgrade costs are **burned** (coin sink). Other purchases go to `CENTRAL_BANK`.
- Item categories (GAME items only):
  - Upgrades: vault level, collector cap
  - Consumables: shield (N hours), post a bounty, crew tag (cosmetic)
- **Two stores:** this shop sells game items for ClassCoin. Real prizes and
  cyber-range services are sold for RosenBucks in the Rosenbank store. The
  exchange is the only bridge between the game and real rewards.
- Prices, stock and availability are live and editable on the admin site.
- Track total coin supply vs coins burned on the dashboard so the class can
  see inflation.

### Combat rules
- **Takeover**: a player's flag is removed from a rig → that's a takeover
  event, logged and announced ("akoval knocked jsmith off pi03").
- **Shield**: after a player loses flags in a takeover, that player gets a
  shield (live length, default 2 h): the server will not drop their remaining
  flags on any rig for that time. Shields can also be bought.
- **New player protection**: first N days (live param) are shielded.
- **Vault theft** only happens by stealing a private key and signing a
  transfer. No game mechanic moves coins out of a vault.
- **Raid cap**: a single takeover can't remove more than `raid_cap_percent`
  (default 20%) of the defender's total recent rig income share; extra
  flags beyond the cap stay counted for the defender until the shield
  window ends. (Keeps one bad afternoon from ending someone's game.)

**How 6c is built** (one report = one rig; a "loss" = a report without
the player's flag):
- New-player protection counts from the ROSTER entry (`players.created_at`),
  not the season, so a reset does not shield the whole class.
- A shielded player's missing flags are simply kept (shields stop takeovers).
- A real loss gives the defender a shield of `shield_minutes`. "Recent
  income" = payout events from the last 24 h. If the lost rig's share is
  OVER `raid_cap_percent`, the flag stays (and keeps earning, keeps its
  place in line) with `rig_flags.drop_after` = shield end; it then drops
  quietly ("raid cap time is over") without a new shield. Putting the
  file back before then clears `drop_after`.
- `shield_minutes = 0` turns off shields AND the raid cap.
- Admin/coinctl can grant or remove shields (`coinctl player shield A M`).
  Buying shields belongs to the separate shop service.

### Bounties
- Instructor bounties: posted from the admin site, paid manually on approval.
- Player bounties: player sends coin to `BOUNTY_ESCROW` with a target
  (rig or alias) and description; the poster or instructor approves the
  payout; unclaimed bounties refund after N days.

### Achievements (skill evidence, never grades)
Badge = name, description, how it's granted (automatic or instructor
button), timestamp. Examples: first share accepted, first block found on a
rig, first signed transfer, first collect, held a rig flag 24 h, first
takeover, captured stratum traffic in Wireshark (instructor-granted),
reported a vulnerability (instructor-granted).

### Events
Scheduled or instant from the admin site: gold rush (reward multiplier),
halving day, sale at the shop, double collector cap, rig blackout (one rig
pays nothing), flag amnesty (all shields off). All announced on the
projector, all revert automatically.

### Seasons
`coinctl season-end` writes the top players, richest vaults and most
achievements to the Hall of Fame, then runs a full reset.

**Accepted (bank-run lesson, do NOT "fix"):** Rosenbank converts customer
CC to RB at the last price when the chain resets, so players will rush
coins into the bank before a season ends. Finding ways to game the banking
system is part of the lesson.

## Node API (port 8332) and message signing

A separate JSON API for other services (the optional Rosenbank, future
shops, scripts). ClassCoin must run normally when no client uses it.

- Clients and API keys come from `server/api_clients.toml` (gitignored)
  until Phase 5 moves them to the admin site. Every request needs
  `Authorization: Bearer <key>`. Each client has a name and a list of
  allowed scopes: `read`, `submit`.
- `read`: `GET /v1/info` (height, tip hash, chain_id, difficulty, params
  version), `GET /v1/block/{height_or_hash}`, `GET /v1/tx/{txid}` (with
  confirmations), `GET /v1/address/{addr}` (balance, nonce),
  `GET /v1/address/{addr}/txs?since_height=N`, `GET /v1/mempool`.
- `submit`: `POST /v1/tx` (a fully signed tx; same validation as any other).
- The node NEVER holds a client's private keys. Clients sign their own txs.
- Every response includes `chain_id`, so clients detect a reset.
- Firewall: ufw allows 8332 only from the IPs listed for each client.
- **Encryption** (server setting `[node_api] tls` in `config.toml`, changed
  live with `systemctl reload classcoind`): `off` (plain HTTP, the DEFAULT
  on purpose for the bank MITM lab), `tls`, or `mtls` (client cert too).
  Certs come from `server/certs.py` (our own classroom CA, no internet).
  A missing cert keeps the API OFF; it never silently downgrades to `off`.

**Message signing** (used to prove you own an address, e.g. linking a
wallet to a bank account): `wallet.py sign-message` and the browser wallet
sign `"ClassCoin Signed Message\n" + chain_id + "\n" + message` with
Ed25519. The prefix means a signed message can never be valid as a
transaction. `tx.py` provides `verify_message(pubkey, message, sig,
chain_id)`.

## Web (port 8080)

- `/` — projector dashboard: latest blocks + which rig found them, live rig
  map (who holds each rig's flags and for how long), leaderboard, takeover
  feed, active events, network hashrate, difficulty, supply vs burned.
  Live updates over Server-Sent Events. Big fonts, dark theme.
- `/player/{alias}` — public stats; logged-in view shows flag token,
  collector, Collect button, vault, shop.
- `/wallet` — browser wallet: keys stored in browser localStorage (clear
  warning), send, collect, buy.
- `/blocks`, `/block/{id}`, `/tx/{txid}`, `/address/{addr_or_alias}`
- `/rigs`, `/rig/{rig_id}` — flag history and payouts per rig
- `/shop`, `/bounties`, `/halloffame`
- `/admin` — token login. Sections: live params (every param with its
  description, current value, and change history), scheduled events,
  players, rigs (register, rotate key, blackout), shop editor, bounties,
  achievements, danger zone (reset, season end, rotate flag secret,
  snapshot/restore).
- **Admin IP allowlist**: `server/admin_allow.txt`, one IP or CIDR per line,
  `#` comments, re-read live so the instructor can add/remove easily.
  While building on the internet-facing subnet it allows everyone
  (`0.0.0.0/0`); tighten it before the move to the air gap.
- `/api/...` — JSON for everything above.
- `/miner.py`, `/install.sh` — served for the Pis. `/wallet.py` — the CLI
  wallet for students. `/ca.crt` — the classroom CA (public).
- `POST /api/tx` — public: anyone may broadcast a SIGNED tx (rate-limited
  per IP; the mempool caps txs per sender and expires old ones).
- **HTTPS copy on 8443** (`web_https_port`), same app, started when the
  `server/certs.py` certs exist. Browsers only allow WebCrypto on HTTPS,
  so the browser wallet works ONLY there; on plain 8080 it explains why
  and links to 8443. Plain 8080 stays for the dashboard and sniffing labs.
- `/wallet/selftest` — checks the browser makes the same keys, txs and
  signatures as `tx.py` (deterministic Ed25519 test vectors).
- Vanilla JS + CSS only, everything served locally.

## Students' computers

Windows 11 PCs, mixed browsers, students have admin rights. No Chromebooks.
- CLI wallet: `curl.exe -O http://SERVER:8080/wallet.py`, then
  `py wallet.py --server ... install` (pip from the server's `/wheels/`,
  falls back to PyPI). Wheels come from `wallet/fetch_wheels.sh` (run it
  while the server still has internet, before the air gap).
- Browser wallet: students import `/ca.crt` into the Windows "Trusted Root
  Certification Authorities" store (Current User), then use HTTPS 8443.
- Server name: `miner.cyber-prey.com`. The HTTPS cert must name it (and the
  IP). The range DNS or hosts files must resolve it.

## Admin site and coinctl: how they are locked and what reset keeps

- `/admin` needs ALL of: IP in `server/admin_allow.txt`, HTTPS (8443)
  unless the request is from the server itself, and the admin token
  (session cookie: HttpOnly, SameSite=Strict, Secure; cookie POSTs must
  also send `X-ClassCoin-Admin: 1` against cross-site requests). Login is
  rate-limited. Every action goes to the append-only `admin_log` table.
- Rigs live in the database (`rigs` table), managed on the admin site or
  with `coinctl rig ...`. `server/rigs.toml` is imported ONCE into an empty
  registry. Rig keys are stored as sha256 hashes and shown once.
- `reset` KEEPS: rigs, players (roster), server keys, the admin token, the
  admin log, the Hall of Fame. It WIPES: blocks, mempool, rig reports,
  scheduled changes. It takes a snapshot first. Snapshots are SQLite
  copies in `data/snapshots/`; restore takes a safety snapshot first.
- Scheduled changes live in `scheduled_changes` (server setting); the
  daemon sends a governance tx at the start and another to change back.

## Easy build and the module API

- `economy/build-economy.sh` runs on a Proxmox host: one unprivileged
  container per resource, one CA, one player list. Settings live OUTSIDE
  the repo in `/root/classcoin-economy/`. Test mode unless `--go`. It never
  deletes a container, a chain or a player.
- `install-server.sh` notices a container: the host keeps the clock, no ufw.
- **Join lines** (`server/access.py`, `server/joinweb.py`): `rig join` makes
  a one-time code (24 h). `/join/CODE` is a script that sets up the Pi.
- **Limited tokens** (`token add NAME SCOPE...`): `read`, `players`, `rigs`,
  `pause`. None of them can reset a chain or change a rule. Only hashes are
  stored. They work only from allowlisted IPs over HTTPS.
- **Module API** (`server/moduleapi.py`, `docs/module_api.md`): how
  ForgeRange and the range's service checker talk to this server. ClassCoin
  must run normally when nobody uses it.
- A rig is paused if the instructor paused it OR a service check did.
- **Sign-in from ForgeRange**: a one-time link, `/enter/TICKET`, 60 seconds.
  ForgeRange passwords are never copied here.

## Instructor CLI (`coinctl`)

Mirrors the admin site for scripting: `status`, `param get|set|list`,
`event start|schedule`, `player add|remove|alias`, `rig add|key|blackout`,
`airdrop`, `freeze`, `kick`, `ban`, `achievement grant`, `snapshot`,
`restore`, `season-end`, `reset`.

## Security lab toggles (live params, defaults secure/realistic)

Mark each one in the code with a `# LAB TOGGLE:` comment.

- `require_signatures` (true) — false accepts unsigned txs (forgery lab)
- `check_tx_nonce` (true) — false allows replay attacks
- `bind_shares_to_session` (true) — false allows share stealing
- `check_flag_tokens` (true) — false accepts any flag name (spoofing lab)
- `require_rig_key` (true) — false lets anyone authorize as any rig

Stratum is ALWAYS plaintext (sniffing / rogue pool / ARP-spoof labs).

**Server-setting lab toggle (exception to "defaults secure"):** Node API
encryption (`[node_api] tls`) starts `off` ON PURPOSE. Students attack the
bank <-> node traffic (sniff the API key, MITM fake deposits); the class
then turns on `tls`, then `mtls`. It is a server setting, not a chain
param, because it protects a connection, not the chain rules.

## Rules of engagement (`docs/rules_of_engagement.md`)

Write in short sentences for students. In scope: the rig Pis and anything
on them, other players' keys if they leave them exposed, network traffic on
the lab network, **Rosenbank and the traffic between Rosenbank and the
ClassCoin Node API** (bank MITM lab). Rosenbank runs on the air-gapped cyber
range segment. Out of scope: the ClassCoin server itself, the pool and the
admin site; destroying SD cards or the OS (`rm -rf /`, `dd`, filling the disk);
physical access to rigs; school network and devices outside the lab. The
instructor keeps a golden SD image and can reflash any rig.

**City rigs have stricter rules.** On a `city` rig, only the miner and the
flags directory are in scope. Stopping, changing or slowing down the Pi's
city job (train control, kiosk, Cyber Cube, etc.) is out of scope and costs
the player their flags on every rig. Attacking the city systems themselves
is a separate, instructor-run lab, never part of the mining game.

## Related services

`rosenbank` (separate repo, separate VM, optional) is the fiat bank and
coin exchange for Rosenbucks. It only talks to ClassCoin through the Node
API. Nothing in this repo may depend on it. Rosenbucks buy classroom goods
and cyber-range services at fixed prices (never grades, never random
rewards). The bank is IN SCOPE for students (see Rules of engagement).

## MQTT (optional, Cyber City)

If enabled, publish to the existing broker:
`classcoin/block` → `{height, hash, rig, holders, reward}`,
`classcoin/takeover` → `{rig, attacker, defender}`,
`classcoin/event` → `{name, active}`,
`classcoin/stats` every 10 s → `{hashrate, difficulty, height, rigs}`.
Fire-and-forget; the node must never stall if the broker is down.

## Build phases (do in order, each one working end-to-end before the next)

1. `chain.py` + `tx.py` + `params.py` + tests: genesis, hashing, bits,
   merkle, retarget, validation, governance txs. Pytest at trivial difficulty.
2. `stratum.py` + `miner.py`: one Pi mines real blocks against the server.
3. Dashboard + explorer with SSE. Node API (8332) + message signing.
4. Wallet CLI + browser wallet + transfers + mempool.
5. `coinctl` + admin site (live params, reset, players, rigs).
6. Game layer: flags + KotH splits → collectors/vaults (6a, done) →
   skins → shields/raid cap → bounties → achievements → events → seasons.
   The shop is NOT part of this repo any more (see "In-game shop").
7. MQTT events.
7b. Onboard city rigs ONE AT A TIME: install as `city`, watch its temp and
    its real job for a full class day before adding the next one.
8. (Later) P2P between student-run nodes: 51% attack and double-spend labs.
9. Lab handouts + rules of engagement (short sentences, screenshots,
   numbered steps).

## Testing

- `pytest tests/` must pass before every commit.
- `tests/fake_miner.py` mines at minimum difficulty for integration tests.
- `tests/fake_rig.py` mines AND sends scripted `rig.flags` reports, so the
  KotH split, shields and raid cap can be tested without Pis.
- Run locally with `target_block_seconds = 5` for quick checks.
