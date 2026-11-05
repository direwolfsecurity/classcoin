# Node API (port 8332)

A JSON API for other services, like the optional Rosenbank or a script.
ClassCoin runs fine with no clients. If `server/api_clients.toml` does not
exist, port 8332 is never opened.

## Setup

1. Copy `server/api_clients.example.toml` to `server/api_clients.toml`.
2. Give each client a long random key:
   `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`
3. Open the port in ufw ONLY for that client's IP:
   `sudo ufw allow from 10.20.1.50 to any port 8332 proto tcp`
4. `sudo systemctl restart classcoind`

`api_clients.toml` is gitignored. Real keys never go in git.

## Encryption: off, tls, mtls

Set in `server/config.toml`, then `sudo systemctl reload classcoind`.
The chain keeps running during the switch.

```toml
[node_api]
tls = "off"     # or "tls" or "mtls"
```

| Mode | What an attacker in the middle can do |
|---|---|
| `off` (default, on purpose) | Read everything, including the API key. **Change** answers, for example tell the bank a fake deposit is confirmed. |
| `tls` | Nothing, IF the client checks the server cert against `ca.crt`. A client that skips the check (`verify=False`) can still be fooled by the attacker's own cert. |
| `mtls` | Nothing, and only clients holding a cert from our CA can even connect. A stolen API key alone is not enough. |

Make the certificates once, on the ClassCoin server:

```
python3 server/certs.py ca
python3 server/certs.py server --ip 192.168.50.100
python3 server/certs.py client rosenbank        # only needed for mtls
```

Files land in `/opt/classcoin/data/tls/` (gitignored). Copy to the bank VM:
`ca.crt` (always), plus `client-rosenbank.crt` and `client-rosenbank.key`
for mtls. Keep the `.key` files secret. The CA key (`ca.key`) never leaves
the ClassCoin server.

If a needed cert file is missing, the Node API stays **off** and the log
says why. It never falls back to plain HTTP by itself, because a quiet
downgrade is exactly what an attacker wants.

A careful client in Python:

```python
import ssl, httpx
ctx = ssl.create_default_context(cafile="ca.crt")          # trust ONLY our CA
ctx.load_cert_chain("client-rosenbank.crt", "client-rosenbank.key")  # mtls
httpx.get("https://192.168.50.100:8332/v1/info", verify=ctx,
          headers={"Authorization": "Bearer <key>"})
```

## Every request

```
Authorization: Bearer <key>
```

| Code | Meaning |
|---|---|
| 401 | no key, or wrong key |
| 403 | key not allowed from this IP, or missing scope |
| 404 | not found |
| 400 | tx refused (the `error` says why) |

**Every** answer, even an error, has `chain_id`. If it changes, the
instructor reset the chain: forget all old balances, txs and nonces.

## Scope `read`

| Request | Answer |
|---|---|
| `GET /v1/info` | `height, tip_hash, chain_id, difficulty, params_version, target_block_seconds, min_fee`, plus the skin: `resource` (like "Water"), `symbol` (like "H2O"), `unit` (like "gallons") and `rb_reference_cents` (a SUGGESTED starting bank price, RB cents per 1 unit) |
| `GET /v1/block/{height_or_hash}` | header, txs, confirmations |
| `GET /v1/tx/{txid}` | the tx, `status` (`pending` or `confirmed`), `height`, `confirmations` |
| `GET /v1/address/{addr}` | `balance`, `nonce` (next nonce on chain), `pending_nonce` (next nonce counting the mempool) |
| `GET /v1/address/{addr}/txs?since_height=N&limit=500` | txs at height N **or higher**, oldest first, each with `height`, `block_hash`, `confirmations` and `change` (coins in or out for this address). `truncated: true` means ask again with a higher `since_height`. If a tx you saw before is gone or its `block_hash` changed, a reorg removed it: undo the credit. |
| `GET /v1/mempool` | txs waiting for a block |

All amounts are whole numbers of base units. 1 coin = 100,000,000.

## Scope `submit`

`POST /v1/tx` with one fully signed tx as JSON:

```json
{"type": "transfer", "from_pubkey": "...", "to": "cc...", "amount": 500000000,
 "fee": 1000000, "nonce": 0, "memo": "deposit", "signature": "..."}
```

The node checks it exactly like a block would. The node **never** holds
your private keys. You sign your own txs.

Use `pending_nonce` from `/v1/address/{addr}` as the nonce for your next tx.

## Signing: transactions vs messages

The same Ed25519 key signs two kinds of things. Each kind starts with its
own fixed prefix, so the signed bytes can never be the same:

| Kind | Exact bytes signed |
|---|---|
| Transaction | `classcoin:` + chain_id + `:` + canonical tx JSON |
| Message | `ClassCoin Signed Message\n` + chain_id + `\n` + message |

Canonical tx JSON = all fields except `signature`, sorted keys, no spaces.

The two prefixes differ in the very first byte (`c` vs `C`). So:

- a signed message can **never** be a valid transaction, and
- a transaction signature can **never** be a valid signed message.

Use message signing to prove someone owns an address (for example, to link
a wallet to a bank account):

1. You pick a one-time message, like `link rosenbank account 42 nonce 9f3a`.
2. They sign it (`wallet.py sign-message`, coming in Phase 4).
3. You check: `tx.verify_message(pubkey, message, sig, chain_id)` is true
   AND `address_from_pubkey(pubkey)` is the address they claim.

Always put something one-time in the message (your account id plus a random
nonce), or an old signature could be shown to you again.

## One server per resource

Each resource (Electricity, Water, Corn, Crude Oil, Research Credits,
ClassCoin) is its own ClassCoin server with its own chain and chain_id,
and the same Node API. A client like Rosenbank keeps one connection per
server and tells them apart by `symbol`. One student key has the same
address on every server, with a separate balance on each. A signature
made for one chain never works on another (the chain_id is signed).
