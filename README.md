# ClassCoin

A classroom proof-of-work blockchain and mining game, built from scratch
for teaching networking and security.

Raspberry Pi rigs mine blocks. Students fight over the rigs by planting
flags, collect what their flags earn, and move coins with real signed
transactions. The instructor can change almost any rule live and reset
everything to zero at any time.

- **Coins are not grades.** There is no cash-out and no gambling.
- **Vulnerable on purpose.** Many weaknesses stay open, each with a live
  "lab toggle" that turns on the fix. Gaming the economy is part of the
  lesson.
- **Air-gap friendly.** No internet at runtime, no CDNs. The server hosts
  the miner, the wallet and the libraries students need.

## The parts

| Part | Where it runs | What it does |
|---|---|---|
| `server/` (`classcoind`) | Ubuntu 24.04 | Node, mining pool, game, web site, admin site |
| `miner/miner.py` | Raspberry Pi | Mines. Standard library only, Python 3.9+ |
| `miner/screen.py` | Raspberry Pi with a small LCD | Shows the mining status. Same rules as the miner |
| `wallet/wallet.py` | Student PCs | Command-line wallet (there is also a browser wallet) |
| `coinctl.py` | The server | Instructor command line |

Ports on the server:

| Port | What |
|---|---|
| 3333 | Mining pool (stratum-lite, plain text on purpose) |
| 8080 | Web site: dashboard, explorer, player pages, files for the Pis |
| 8443 | The same web site over HTTPS. The browser wallet and admin site need it |
| 8332 | Node API for other services, such as a bank. Closed unless you add clients |

### One server per resource

Every server runs the same code. A **skin** changes only the words and
colors, never the protocol. Built-in skins: `classcoin`, `electricity`,
`water`, `corn`, `oil`, `research` (see `server/skins/`). Run one server
for each resource you want in the game.

## Build a whole economy on Proxmox (the easy way)

One command makes a small container for each resource, installs it, shares
one classroom CA and one player list, and checks that everything answers.
On the Proxmox host, as root:

```
git clone https://github.com/direwolfsecurity/classcoin.git
cd classcoin
bash economy/build-economy.sh setup     # four questions, writes your settings
bash economy/build-economy.sh           # shows the plan, changes nothing
bash economy/build-economy.sh --go      # builds it
```

| Task | Command (`bash economy/build-economy.sh ...`) |
|---|---|
| Add a Pi | `join electricity miner3`, then run the line it prints on that Pi |
| Load the class everywhere | `roster class.csv` (`first,last,alias`) |
| Add a resource | Add a line to `/root/classcoin-economy/economy.conf`, then `--go` |
| Update the code | `git pull`, then `--go`. Chains and players stay |
| Is it up? | `status` |

**Logins.** The containers have no root password, so the login prompt on
the Proxmox console does not work. Go in from the Proxmox host instead.
`status` prints these lines with your own numbers:

| To get | On the Proxmox host |
|---|---|
| A root shell | `pct enter 130` (`pct list` shows the numbers) |
| The admin token | `pct exec 130 -- cat /opt/classcoin/data/admin_token` |
| A console password, if you want one | `pct exec 130 -- passwd root` |

The admin site is `https://ADDRESS:8443/admin`. Each resource has its own
token, and the site opens only from the addresses in `ADMIN_IPS`.

The four questions: Proxmox or one Ubuntu machine, which resources, the
network and names, on its own or with ForgeRange. Every question has a
default. `economy/economy.example.conf` explains each setting.

The containers do not run a firewall. Filter on the Proxmox host or the
switch if you need to.

**With ForgeRange**, the build also writes
`/root/classcoin-economy/forgerange.json`. It holds one limited token per
resource. ForgeRange then owns the player list, and students open each
resource from ForgeRange with no second password. See `docs/module_api.md`.

## Install one server by hand

You need a fresh Ubuntu 24.04 machine and a normal user with sudo.

### 1. Get the code onto the new server

Clone it:

```
git clone https://github.com/direwolfsecurity/classcoin.git
```

Or make a tarball on a server that already has the code, and copy it:

```
git -C /opt/classcoin archive --prefix=classcoin/ -o ~/classcoin.tar.gz HEAD
scp ~/classcoin.tar.gz NEWSERVER:
ssh NEWSERVER
tar xzf classcoin.tar.gz
```

The tarball is made from git, so it never holds the chain, keys, roster
or other local files.

### 2. Run the installer

From your normal user (not root):

```
sudo bash classcoin/install-server.sh --skin water --admin-ip YOUR_PC_IP
```

It installs packages, makes the `classcoin` service user, puts the code
in `/opt/classcoin`, builds the Python venv, runs the tests, makes the
TLS certificates, sets up the firewall and starts the `classcoind`
service. It is safe to run again. It never deletes the chain, keys,
certificates or your local files.

| Option | Meaning |
|---|---|
| `--skin NAME` | Which resource this server is. Default `classcoin` |
| `--ip IP` | An IP for the HTTPS certificate (repeat). Default: this server's IPv4 addresses |
| `--dns NAME` | A DNS name for the HTTPS certificate (repeat) |
| `--ca-dir DIR` | Use an existing classroom CA (see below) |
| `--admin-ip IP` | A PC or range allowed on the admin site (repeat). Default: only the server itself |
| `--lab-subnet CIDR` | Who may reach 3333, 8080 and 8443. Default: anyone |
| `--api-client IP` | An IP allowed on the Node API, 8332 (repeat) |
| `--no-tests` | Skip the tests (about 1 minute) |
| `--no-wheels` | Skip downloading the wallet libraries for Windows PCs |
| `--no-start` | Install, but do not start the service |
| `--public-host NAME` | The name or IP that Pis and students use. Default: the first `--dns`, else the first `--ip` |
| `--no-firewall` | Leave `ufw` alone. Automatic in a container |
| `--update-code` | Copy this folder over `/opt/classcoin` (for code that is not a git clone) |

### 3. After the installer

1. Log out and back in, so your user is in the `classcoin` group. You
   need that to read the admin token and run `coinctl`.
2. Check it: `/opt/classcoin/venv/bin/python /opt/classcoin/coinctl.py status`
3. Open the admin site: `https://SERVER:8443/admin`. The token is in
   `/opt/classcoin/data/admin_token`.
4. Add players from a CSV of `first,last,alias`:
   `coinctl.py player import roster.csv`. Only aliases are ever shown in
   public.
5. Add each Pi (below).

## Certificates: one classroom CA for every server

HTTPS needs certificates. The server signs its own certificate with a
**classroom CA** (certificate authority). Students import that CA once
on their PC, and then their browser trusts the server.

If every server makes its own CA, students must import one CA per
server. So make the CA **once**, on the first server, and copy it to
every other server before you run the installer there.

### The first server

Nothing to do. The installer makes the CA in `/opt/classcoin/data/tls/`
and puts a copy of the public part in your home folder:
`~/classcoin-ca.crt`. That is the file students import.

### Every other server

Copy the CA from the first server to the new one. On the **first** server:

```
sudo cat /opt/classcoin/data/tls/ca.key > ~/ca.key && chmod 600 ~/ca.key
ssh NEWSERVER 'mkdir -p ~/ca && chmod 700 ~/ca'
scp /opt/classcoin/data/tls/ca.crt ~/ca.key NEWSERVER:ca/
rm ~/ca.key
```

Then on the **new** server, add `--ca-dir ~/ca` to the install command:

```
sudo bash classcoin/install-server.sh --skin water --ca-dir ~/ca
rm -rf ~/ca
```

Delete the copy when the installer is done. The installer keeps its own
copy in `/opt/classcoin/data/tls/`, which only the service can read.

### Keep `ca.key` secret

`ca.key` can make a certificate for **any** web site, and every PC that
imported your CA will trust it. Never commit it, never leave copies
lying around, and never put it where students can reach it. (Stealing it
would be a great lesson, but not on your real CA.)

### Students: import the CA on Windows 11

1. Download `classcoin-ca.crt` (the instructor shares it).
2. Double-click it, then **Install Certificate**.
3. Choose **Current User**, then **Place all certificates in the
   following store**, then **Browse** and pick **Trusted Root
   Certification Authorities**.
4. Finish, and say **Yes** to the warning.
5. Restart the browser. `https://SERVER:8443/wallet` should now open with
   no warning.

Firefox keeps its own list. In Firefox: **Settings, Privacy & Security,
Certificates, View Certificates, Authorities, Import**, then tick "Trust
this CA to identify websites".

### New name or new IP

The server certificate lists the IPs and names it is valid for. If the
server gets a new IP or a DNS name, make a new server certificate (the
CA stays the same, so students do not import anything again):

```
sudo rm /opt/classcoin/data/tls/node-api.crt /opt/classcoin/data/tls/node-api.key
sudo -u classcoin /opt/classcoin/venv/bin/python /opt/classcoin/server/certs.py \
    server --ip NEW_IP --dns NEW_NAME
sudo systemctl restart classcoind
```

### mTLS for the Node API

For the bank (or any Node API client) in `mtls` mode, make it a client
certificate with the same CA:

```
sudo -u classcoin /opt/classcoin/venv/bin/python /opt/classcoin/server/certs.py client rosenbank
```

Copy `ca.crt`, `client-rosenbank.crt` and `client-rosenbank.key` to the
client. See `docs/node_api.md`.

## Install the miner on a Pi

On the server, make a join line for the rig (or use the button on the
admin site):

```
/opt/classcoin/venv/bin/python /opt/classcoin/coinctl.py rig join miner1
```

It prints one line. Run that line on the Pi. The Pi gets the miner, its
rig id and its key by itself. A line works once, for 24 hours. Running a
new line on a Pi that is already set up moves it to that server.

By hand, with a key from `coinctl.py rig add`, on the Pi:

```
curl -O http://SERVER:8080/install.sh
curl -O http://SERVER:8080/miner.py
curl -O http://SERVER:8080/classcoin-miner.service
sudo bash install.sh
```

It asks for the pool (`SERVER:3333`), the rig id and rig key (from the
admin site) and the rig class (`dedicated` or `city`). The miner runs as
its own user at the lowest priority, and pauses when the Pi gets hot.

### A Pi with a small screen

If the Pi has a small LCD (for example one set up with
[goodtft's LCD-show](https://github.com/goodtft/LCD-show)), the install finds
it and shows the mining status there: rig name, speed, blocks, shares,
temperature, who holds the rig, and the Pi's IP address. A normal HDMI
monitor is left alone.

**Before the Pi is a rig**, install the LCD's driver, then run this once on
the Pi (any of your servers will do):

```
curl -fsS http://SERVER:8080/pi | sudo bash
```

From then on the Pi starts with the status screen: its IP address and
"NOT SET UP YET". Now you know where to connect to run the join line. It
holds no secrets, so you can also do this on an SD card image and copy it.

| The screen says | Do this |
|---|---|
| NO NETWORK | Plug in the cable, check DHCP or the static address |
| NOT SET UP YET | Run a join line on the Pi |
| CONNECTING | Wait a few seconds |
| SERVER NOT FOUND | The name has no address: check DNS |
| NO ANSWER | The server is off, or something blocks port 3333 |
| RIG KEY REFUSED | Run a new join line |
| MINER STOPPED | `sudo systemctl restart classcoin-miner` |

The desktop is turned off, so the miner gets that CPU and memory. SSH works
as before. To choose, put `SCREEN=` in the join line:

| | |
|---|---|
| `curl ... \| sudo SCREEN=off bash` | Do not use the screen. Also gives the desktop back |
| `curl ... \| sudo SCREEN=on bash` | Use it on a `city` rig too (they are left alone by default) |

See what it does: `journalctl -u classcoin-screen -f`. By hand, also download
`screen.py` and `classcoin-screen.service` before you run `install.sh`.

## The student wallet

Students need only a browser:

1. Install the classroom certificate once on each PC (`http://SERVER:8080/ca.crt`,
   see above).
2. Log in, open the player page and press **Make my wallet**. This makes the
   wallet, links it to the student, and saves `wallet-ALIAS.json` in Downloads.
3. On every other resource, or another PC, press **Load my wallet file** and
   pick that file. Then **Collect** works there too.

The file holds the student's private key. Whoever has it can take what is in
the wallet. Nobody can get a lost key back.

**The command-line wallet** does the same, and reads the same file
(`py wallet.py --wallet wallet-ALIAS.json balance`). On a Windows PC (PowerShell; use `curl.exe`, not `curl`):

```
curl.exe -O http://SERVER:8080/wallet.py
py wallet.py --server http://SERVER:8080 install
py wallet.py --server http://SERVER:8080 new
```

`install` gets the `cryptography` library from the server, so no
internet is needed. Run `py wallet.py --help` for everything else. The
browser wallet is at `https://SERVER:8443/wallet`.

## Running a server

| Task | Command |
|---|---|
| Status | `coinctl.py status` |
| Logs | `journalctl -u classcoind -f` |
| Restart | `sudo systemctl restart classcoind` |
| Re-read settings files | `sudo systemctl reload classcoind` |
| Change a live rule | `coinctl.py param set block_reward=100` |
| Pause the network | `coinctl.py pause` / `coinctl.py resume` |
| Snapshot | `coinctl.py snapshot` |
| Limited token for another service | `coinctl.py token add checker pause` (see `docs/module_api.md`) |
| Wipe everything (new chain) | `coinctl.py reset` |
| Change the skin | Run `install-server.sh` again with a new `--skin` |
| Update the code | `git -C /opt/classcoin pull`, then restart |

`coinctl.py` lives in `/opt/classcoin`; run it with
`/opt/classcoin/venv/bin/python`. Every command is in `coinctl.py --help`.

Files that stay on the server and never go in git: `data/` (chain, server
keys, admin token, TLS keys), `server/admin_allow.txt`,
`server/rigs.toml`, `server/api_clients.toml`, `server/roster.csv`. The
`*.example.*` files show the format with fake values.

## Development

```
cd /opt/classcoin
./venv/bin/pytest -q
```

The tests must pass before every commit. `CLAUDE.md` is the full design
spec, and `docs/PROGRESS.md` is the build status.

## License

- **Guides, docs and other content:** [CC BY-SA 4.0](LICENSE).
- **Code and scripts:** [GPL-3.0](LICENSE-CODE).

Use it in your class, change it, share it, even in something you sell. Two conditions: credit "Dire Wolf Security / Tim Rosenberg",
and release your changed version under the same license so it stays free for the next person.

## About Dire Wolf Security

Dire Wolf Security is a **fictional company**, made up for teaching. It is not a registered business.
It sells nothing, offers no services and is not tied to any school, employer or real company.
Any resemblance to a real organization is a coincidence.

The content is real, though: written by Tim Rosenberg, free to use, copy and change.

Views are my own (Tim Rosenberg), not those of any school, employer or other organization.
