# Module API: how ForgeRange and the checker talk to ClassCoin

This is optional. ClassCoin runs on its own when nobody uses it.

The base address is `https://SERVER:8443`. Every request needs all three:

1. HTTPS (check the certificate with the classroom CA, `/ca.crt`).
2. An IP address that is on the admin allowlist (`server/admin_allow.txt`).
3. The header `Authorization: Bearer TOKEN`.

## Limited tokens

A limited token can only do what its scopes say. No limited token can
reset a chain, change a rule or read a private key. The server keeps only
a hash, so a token is shown once.

```
coinctl.py token add forgerange read players rigs
coinctl.py token add checker pause
coinctl.py token list
coinctl.py token remove checker
```

| Scope | Allows |
|---|---|
| `read` | See the server's state, players (alias and address) and rigs |
| `players` | Send the player list, make a sign-in link |
| `rigs` | Make a join code for a Pi, report rig health |
| `pause` | Report rig health only |

A `players` token can sign in as any player. Treat it like a password.

## Requests

| Request | Scope | What it does |
|---|---|---|
| `GET /module/v1/info` | `read` | Resource name, unit, chain id, ports |
| `GET /module/v1/status` | `read` | Healthy or not, and one line per rig |
| `GET /module/v1/players` | `read` | Every alias and wallet address. No real names |
| `PUT /module/v1/players` | `players` | The whole player list |
| `POST /module/v1/players/{alias}/enter` | `players` | A sign-in link: works once, for 60 seconds |
| `POST /module/v1/rigs/join` | `rigs` | One line to run on a Pi: works once, for 24 hours |
| `POST /module/v1/rigs/{rig_id}/health` | `rigs` or `pause` | `{"ok": false}` pauses the rig, `{"ok": true}` lets it mine |

### The player list

```
PUT /module/v1/players
{"players": [{"alias": "jsmith"}, {"alias": "akoval", "address": "cc..."}]}
```

It adds players and sets addresses. It **never deletes** a player, because
that player may own coins. The answer says what happened: `added`,
`changed`, `skipped` (with the reason) and `not_in_list` (players here that
you did not send).

An alias has 2 to 20 characters. It starts with a letter, then letters,
numbers, `.`, `_` or `-`. Capitals become small letters.

### Rig health

A health pause and the instructor's pause are separate. `{"ok": true}`
never starts a rig that the instructor paused.
