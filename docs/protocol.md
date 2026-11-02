# Stratum-lite protocol

ClassCoin miners talk to the pool on **TCP port 3333**.
Every message is one line of JSON, ending with a newline (`\n`).
It is **plaintext on purpose**. Open Wireshark, filter `tcp.port == 3333`,
and use *Follow TCP Stream*. You can read everything.

It is shaped like real **Stratum v1** (the protocol Bitcoin pools use),
so what you learn here carries over. The differences are listed at the end.

## Message shapes (JSON-RPC)

A **request** has an `id`. The other side must answer it.

```json
{"id": 5, "method": "mining.submit", "params": ["pi03.main", "1a", "0000a3f1"]}
```

A **reply** has the same `id`, plus `result` and `error`.

```json
{"id": 5, "result": true, "error": null}
{"id": 6, "result": null, "error": [23, "share is above the target (low difficulty)", null]}
```

A **notification** has `"id": null`. Nobody answers it.

```json
{"id": null, "method": "mining.set_difficulty", "params": [65536]}
```

## A normal session

```
miner  -> {"id":1,"method":"mining.subscribe","params":["classcoin-miner/1.0"]}
server <- {"id":1,"result":[[["mining.set_difficulty","9f2c11ab"],["mining.notify","9f2c11ab"]],"6264cda8",0],"error":null}
miner  -> {"id":2,"method":"mining.authorize","params":["pi03.main","RIGKEY"]}
server <- {"id":2,"result":true,"error":null}
server <- {"id":null,"method":"rig.config","params":[{"workers":0,"paused":false,"temp_pause_c":75,"temp_resume_c":68}]}
server <- {"id":null,"method":"mining.set_difficulty","params":[65536]}
server <- {"id":null,"method":"mining.notify","params":["1","00000001ab12...","00007fffff0000...",true]}
miner  -> {"id":100,"method":"mining.submit","params":["pi03.main","1","0012ab9f"]}
server <- {"id":100,"result":true,"error":null}
miner  -> {"id":null,"method":"rig.flags","params":[[{"name":"jsmith","token":"5e1f..."}]]}
miner  -> {"id":null,"method":"rig.status","params":[{"model":"Raspberry Pi 4 Model B Rev 1.4","os_bits":64,"python":"3.11.2","cores":4,"workers":4,"temp_c":52.1,"paused_reason":"","khs":812.4}]}
```

## Methods

### `mining.subscribe` (miner → server)

`params`: anything (we ignore it; real miners send their name).

`result`: `[subscriptions, extranonce1, extranonce2_size]`

- `extranonce1`: 8 hex characters, different for every connection.
  The server puts it in the coinbase, so no two miners hash the same headers.
- `extranonce2_size` is always `0` (see differences).

### `mining.authorize` (miner → server)

`params`: `["<rig_id>.<worker>", "<rig_key>"]`

- `rig_id` must be in the rig registry (`server/rigs.toml` for now).
- `worker` is any short name. The Pi miner uses its hostname.
- If the live param `allow_personal_miners` is true, the name may also be a
  player's address (`cc...`). That player gets the whole block reward.
  (Player aliases come with the game layer in Phase 6.)

After a good login the server sends `rig.config`, `mining.set_difficulty`
and a first `mining.notify` with `clean_jobs = true`.

### `mining.set_difficulty` (server → miner)

`params`: `[share_difficulty]`. A whole number, 1 or more.

Difficulty 1 is the easiest target the chain allows (`bits = 0x207fffff`).
Share target = `max_target / share_difficulty`. A share is never harder
than a whole block: if the block difficulty is lower, the server sends that.

### `mining.notify` (server → miner)

`params`: `[job_id, header_prefix_hex, share_target_hex, clean_jobs]`

- `header_prefix_hex`: the first **76 bytes** of the 80-byte block header
  (152 hex characters). Everything except the nonce:
  `version u32 | prev_hash 32B | merkle_root 32B | timestamp u32 | bits u32`
  All numbers are big-endian.
- `share_target_hex`: 32 bytes (64 hex characters), big-endian.
  A share is good if `sha256(sha256(prefix + nonce)) <= share_target`.
- `clean_jobs`: `true` means "a new block was found, drop old work NOW."
  Old jobs are forgotten, and shares for them get error 21.

New jobs come every `job_refresh_seconds` (live param, default 30) with a
fresh timestamp, and right away on every new block.

The miner can read `bits` (bytes 72–75 of the prefix) and work out the
**block** target itself. That is how the Pi miner knows a share was a block.

### `mining.submit` (miner → server)

`params`: `[worker, job_id, nonce_hex]`

- `worker` must be the name used in `mining.authorize` on this connection.
- `nonce_hex`: 8 hex characters, the 4-byte nonce, **big-endian**.

`result`: `true`, or an error. If the hash also beats the block target,
the server adds the block to the chain and sends every miner a clean job.

### `rig.flags` (miner → server, every 30 s)

`params`: `[[{"name": "<alias>", "token": "<flag token>"}, ...]]`

The contents of the rig's flag folder (`/opt/classcoin/flags/`).
File name = player alias, file content = that player's flag token.
The miner does not judge flags. The server does (Phase 6).
Names are cut to 32 characters, tokens to 128, and at most 64 flags count.

### `rig.status` (miner → server, every 30 s)

`params`: `[{model, os_bits, python, cores, workers, temp_c, paused_reason, khs}]`

Shown on the rig map. Unknown fields are thrown away.

### `rig.config` (server → miner, any time)

`params`: `[{workers, paused, temp_pause_c, temp_resume_c}]`

- `workers`: how many worker processes. `0` = all cores.
  Default: all cores for `dedicated` rigs, 1 for `city` rigs.
- `paused`: `true` = stop mining now (no restart needed).
- `temp_pause_c` / `temp_resume_c`: thermal limits in Celsius.

The server sends it after login and again whenever it changes.

## Error codes

Same numbers as real Stratum v1.

| Code | Meaning |
|---|---|
| 20 | Other (bad params, unknown method, paused, server error) |
| 21 | Job not found (stale: a newer block came, or the job is too old) |
| 22 | Duplicate share (same job and nonce sent twice) |
| 23 | Low difficulty (hash is above the share target) |
| 24 | Unauthorized (wrong rig key, unknown rig, wrong worker) |
| 25 | Not subscribed (send `mining.subscribe` first) |

## Differences from real Stratum v1

| Real Stratum v1 | Stratum-lite | Why |
|---|---|---|
| `mining.notify` sends coinbase parts, merkle branches, version, nbits, ntime separately. The miner builds the header. | We send the finished 76-byte header prefix. | Much simpler miner. The Pi only hashes. |
| Miners roll `extranonce2` (and often `ntime`) to get more work. | `extranonce2_size` is 0, and the miner cannot change the time. The nonce is the only thing it changes. | 4 billion nonces is about an hour for a Pi 4, and a new job comes every 30 s anyway. |
| Header numbers are little-endian, hashes are shown byte-reversed. | Everything is big-endian. Hashes are shown in the byte order sha256 makes them. | Fewer confusing byte flips. |
| Difficulty 1 = target `0x00000000ffff0000...`. Difficulty can be a fraction. | Difficulty 1 = our easiest target (`0x207fffff`). Always a whole number. | Classroom hardware is slow. |
| `mining.submit` sends `[worker, job_id, extranonce2, ntime, nonce]`. | `[worker, job_id, nonce]`. | No extranonce2 or ntime to send. |
| Password is often ignored (`x`). | Password is the **rig key** and is checked. | The rig game needs to know which Pi is which. |
| No such methods. | `rig.flags`, `rig.status`, `rig.config`. | The King-of-the-Hill game and being a good guest on city Pis. |
| Often wrapped in TLS today. | Always plaintext. | Sniffing, rogue-pool and ARP-spoofing labs. |

## Lab toggles that change the protocol

These are live params. They are `true` (secure) by default.

- `require_rig_key`: if `false`, any key works for any rig.
- `bind_shares_to_session`: if `false`, a share for another connection's job
  is accepted (share stealing). Note the block reward still goes where that
  job's coinbase says. The thief only gets credit for the share.
- `check_flag_tokens` (Phase 6): if `false`, any flag name counts.
