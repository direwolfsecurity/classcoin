# ClassCoin: where we are (resume here)

Last updated: 2026-12-22. The spec is `CLAUDE.md`; this file
is the running status, the decisions made in conversation, and the next
steps. Start tomorrow by reading this, then "Next up".

## Status

| Phase | State | Commit |
|---|---|---|
| 1. Chain, tx, params | done | `24d8559` (+ spec sync `0323ba2`) |
| 2. Stratum + Pi miner | done | `92a8f05` |
| 3. Dashboard, explorer, SSE, Node API, message signing | done | `867f84f` |
| 4. CLI wallet, browser wallet, public tx submit | done | `2563762` |
| 5. Admin site, coinctl, rigs in DB, reset/snapshots | done | `e47f607` |
| 6a. Flags, KotH payouts, collectors, collect, player login | done | `21fe94d` |
| Skins (one server per resource) | done | `0f62581` |
| 6c. Shields, new-player protection, raid cap (+ skin bank rate) | done | `d6463e5` |
| Easy build: containers, join lines, limited tokens, one roster, sign-in from ForgeRange | done | |
| 6d. Bounties | **next** | |
| 6e. Achievements | to do | |
| 6f. Events (presets), daily unclaimed sweep, season end + Hall of Fame | to do | |
| 6g. Flag folder permissions on the rigs (instructor: do LAST) | to do | |
| 7. MQTT, 7b city rigs, 8 P2P, 9 lab handouts + rules of engagement | to do | |

Tests: 429 passing. Run `cd /opt/classcoin && ./venv/bin/pytest -q` (about 1 minute).

## Next up (in order)

1. **6d Bounties** (spec: "Bounties" in CLAUDE.md). Instructor bounties
   from the admin site, paid on approval. Player bounties: coins sent to
   `BOUNTY_ESCROW` with a target (rig or alias) + description; poster or
   instructor approves the payout; unclaimed ones refund after
   `bounty_refund_days`. Every coin move is a real transfer.
2. **6e Achievements** (skill badges, never grades).
3. **6f Events + seasons**: presets (gold rush, halving day, double
   collector cap, rig blackout, flag amnesty = all shields off) on top of
   the existing scheduled changes; the daily `unclaimed_after_days` sweep;
   `coinctl season-end` writes the Hall of Fame then resets.
4. **6g** flag folder permissions (held until last, instructor decision).
5. Then Phase 7 (MQTT) onward.

## Decisions made in conversation (also written into CLAUDE.md)

- **Teaching style:** keep weaknesses open with a live toggle for the fix;
  "more vulnerability = more to teach". Students gaming the economy or the
  bank is part of the lesson (bank run before a reset, using the bank to
  dodge the vault cap) — do NOT design those away.
- **Node API encryption** (`[node_api] tls` = off / tls / mtls) starts OFF on
  purpose for the bank MITM lab; switch live with `systemctl reload`.
- **Rosenbank is in scope** for students (air-gapped range). The ClassCoin
  server itself, pool and admin site stay out of scope.
- **Students:** Windows 11, mixed browsers, admin rights. `wallet.py install`
  pulls `cryptography` from the server's `/wheels/` (run
  `wallet/fetch_wheels.sh` while online; add new Python versions there).
- **Browser wallet needs HTTPS** (WebCrypto rule) → site also on 8443.
- **Server name:** `miner.cyber-prey.com` (not resolving yet). Make the REAL
  classroom CA when it does: `server/certs.py ca` then
  `server/certs.py server --ip 192.168.50.100 --dns miner.cyber-prey.com`.
- **Admin access:** `server/admin_allow.txt` (text file, re-read live).
  Currently allows everyone while building — tighten before the air gap.
- **Roster:** CSV `first,last,alias`; instructor assigns aliases; only aliases
  are ever public. Players log in with passwords (more to attack); starting
  passwords from `coinctl player passwords`.
- **The shop is a separate service** (not in this repo). Real prizes and
  range services are sold for RosenBucks in the Rosenbank store.
- **Skins:** one Ubuntu server per resource (Electricity, Water, Corn,
  Crude Oil, Research Credits, ClassCoin). Words/colors only, never the
  protocol. **One key = same address on every resource** (OK "for now").
  Economics per resource come later (spoilage, cross-resource recipes).
- **Bank as a commodities market:** each skin has `rb_reference_cents`
  (a suggested starting price); the bank seeds from it once, then the
  central bank (instructor) sets every rate.

## Files OUTSIDE the repo

- `/home/sadmin/bank.md` — your original Rosenbank spec (untouched).
- `/home/sadmin/bank.proposed.md` — the updated Rosenbank spec to hand to
  the Rosenbank VM: in-scope, store, wallet linking bytes, RESERVE memo,
  peg/band/market exchange, Node API details, `node_api_tls` lab toggle,
  multi-commodity exchange + board. See the changes with
  `diff -u bank.md bank.proposed.md`.
- `/home/sadmin/server-setup.sh` — server bootstrap. Not in the repo yet.
  It does NOT open port 8443 in ufw; add `ufw allow 8443/tcp` there.
- `/home/sadmin/classcoin-demo/` — the demo (throwaway data, certs, keys).

## Running the demo again

```
cd /home/sadmin/classcoin-demo
/opt/classcoin/venv/bin/python demo.py electricity     # or water, corn, oil, research, classcoin
```

- Dashboard: http://192.168.50.100:8080/ · Wallet: https://192.168.50.100:8443/wallet
- Admin: https://192.168.50.100:8443/admin — token in `data/admin_token` here.
- Demo players + passwords: `demo-passwords.txt` (new passwords each start).
- From the server: `/opt/classcoin/venv/bin/python /opt/classcoin/coinctl.py --token-file /home/sadmin/classcoin-demo/data/admin_token status`
- Demo-only settings used last: `new_player_shield_days=0 shield_minutes=3`
  (so takeovers happen at once). Set them again after starting if wanted.
- Ctrl+C (or kill the process) to stop.

## Reminders

- **Remove the throwaway demo CA** from any Windows/browser where it was
  installed (it can vouch for any site, and its key sits in the demo folder).
- `data/` holds real secrets on a real install (server keys, admin token,
  TLS keys) and is gitignored. Never commit it.
- Known limits: mempool is in memory (lost on restart); after a reorg,
  txs from dropped blocks don't return to the mempool (matters in Phase 8);
  game payouts only follow the tip (P2P will need more).
