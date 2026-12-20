# VPS Hosting Bot

A production-shaped Discord bot for running a VPS hosting community on your own
hardware: members deploy **LXC containers and KVM virtual machines** across a
cluster of nodes, watch them live, forward ports, open a browser terminal, and
manage files — while you keep three business models (free, invite-to-earn, paid
plans), a staff panel, an audit log and a self-healing dashboard.

Everything is configured from one `.env`. Nodes are reached over **Tailscale**,
so no node needs a public IPv4 address.

```
 ██╗   ██╗██████╗ ███████╗      ██████╗  ██████╗ ████████╗
 ██║   ██║██╔══██╗██╔════╝      ██╔══██╗██╔═══██╗╚══██╔══╝
 ██║   ██║██████╔╝███████╗█████╗██████╔╝██║   ██║   ██║
 ╚██╗ ██╔╝██╔═══╝ ╚════██║╚════╝██╔══██╗██║   ██║   ██║
  ╚████╔╝ ██║     ███████║      ██████╔╝╚██████╔╝   ██║
   ╚═══╝  ╚═╝     ╚══════╝      ╚═════╝  ╚═════╝    ╚═╝
```

---

## Contents

- [What it does](#what-it-does)
- [Quick start](#quick-start)
- [The three operating modes](#the-three-operating-modes)
- [Nodes, Tailscale and drivers](#nodes-tailscale-and-drivers)
- [The node agent](#the-node-agent)
- [The live dashboard](#the-live-dashboard)
- [The web console](#the-web-console)
- [Configuration](#configuration)
- [Command surface](#command-surface)
- [Project layout](#project-layout)
- [Testing](#testing)
- [Security notes](#security-notes)
- [Troubleshooting](#troubleshooting)

---

## What it does

**For members**

| | |
|---|---|
| 🚀 Deploy | LXC or KVM, 12 OS images, live 11-step progress panel with elapsed time and ETA |
| 🎛️ Manage | start · stop · restart · rebuild · resize · rename · suspend · delete |
| 📊 Watch | CPU / RAM / disk meters, heat bars, sparkline history, uptime, processes, network, boot log |
| 🔌 Forward | TCP/UDP port forwards with a host-port pool that never collides |
| 🖥️ Terminal | browser SSH console (WebSocket) with a PIN, plus one-command exec from Discord |
| 📸 Protect | snapshots, restore, password rotation, SSH key install |
| 🎟️ Earn | invite tracking, leaderboard, stay bonuses, plan redemption — or paid plans with staff-approved orders |

**For you**

| | |
|---|---|
| 🛰️ Cluster | multi-node registry, health loop, placement by capacity/type/group/region, maintenance parking, orphan scan |
| 📈 Dashboard | one channel-resident message with every node's live state, load and latency — plus buttons to control *your own* servers |
| 🌐 Web | read-only purple/blue dashboard at `/dashboard` and JSON at `/api/cluster` |
| 🧑‍💼 Staff | node control, member plans, bans, refunds, order approval, audit log, log channel |
| 🛡️ Guardrails | rate limits, cooldowns, fraud score, per-user and global quotas, entitlement-gated features |
| 🧪 Verifiable | `--check`, `--selftest`, and 304 tests that run with no hardware at all |

Credentials are **only ever sent by DM**; panels are author-locked; destructive
actions ask for confirmation; nothing is posted publicly that a stranger could
use.

---

## Quick start

```bash
# 1. dependencies (Python 3.10+)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt          # + requirements-dev.txt for tests

# 2. configuration — the wizard writes .env, generates the secrets, validates it
.venv/bin/python -m scripts.setup_env

# 3. prove the configuration parses and the whole bot assembles
.venv/bin/python -m app.main --check
.venv/bin/python -m app.main --selftest

# 4. run
.venv/bin/python -m app.main
```

No hardware yet? Point the nodes at the simulator and everything — deploy,
ports, rebuilds, the dashboard, the web console — behaves like the real thing:

```bash
.venv/bin/python -m app.main --selftest            # NODE_DRIVER=mock
.venv/bin/python -m app.main --web-only --port 8080 # browse the dashboard alone
```

In the Discord developer portal, enable **Message Content Intent** and **Server
Members Intent** — the bot is prefix-driven and gates staff commands by role.

Exit codes: `0` success · `1` a check or selftest failed · `2` unusable `.env`
or the web server could not start · `3` Discord refused the login.

---

## The three operating modes

`OPERATING_MODE` decides the business model. The commands and plans of the other
modes are **never registered** — they cannot be listed, tab-completed or guessed.

| Mode | How a member gets a server | Plans | Commands |
|---|---|---|---|
| `free` | Deploys immediately with the specs in `.env` | — | 65 prefix · 22 slash |
| `invite` | Invites people, earns 🎟️, spends them on a plan | exactly 6 (`INVITE_PLAN_1…6`) | 69 prefix · 24 slash |
| `paid` | Buys a plan; staff approves the order | exactly 5 (`PAID_PLAN_1…5`) | 68 prefix · 23 slash |

One plan shape serves both plan modes:

```
Name : Cost : MaxServers : RAM(MB) : vCPU : Disk(GB) : Ports : Days : SSH : Extras [| group | types]
Gold :  12  :     2      :   4096   :  2   :    60    :   5   :  30  : 22  : web_console snapshots live_graphs
```

`Cost` is invites in invite mode and a price in paid mode. `Extras` are the
feature flags (`snapshots`, `live_graphs`, `resize`, `migrate`, `ipv6`,
`nested_virt`, `priority_support`, …) that gate the premium tools; a paid plan
also receives the paid defaults automatically. A command gated on a flag is
hidden from help and refuses with an upgrade hint naming the cheapest plan that
has it.

Invites are a currency, so the accounting is transactional: one credit per join,
none for inviting yourself, none twice for the same person, one taken back when
somebody leaves, a stay bonus paid at most once per day, and a redemption that
reads-checks-decrements in a single transaction — so a double click cannot buy
twice.

---

## Nodes, Tailscale and drivers

```
NODES=node1:100.64.0.11:22:ssh:default:lxc+kvm:50:eu-west:fast, node2:100.64.0.12:8790:agent
      └name └host        └port └driver └group  └types    └max  └region  └tags
```

Only `name` and `host` are required. Install Tailscale on a node
(`curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`), use
the `100.x.y.z` address from `tailscale ip -4`, and the node needs no public IP,
no port forwarding and no firewall hole. Any address in `100.64.0.0/10` or
ending in `.ts.net` is recognised as a tailnet address and shown with 🔒.

| Driver | What it does | When to use it |
|---|---|---|
| `ssh` | Runs `lxc` / `virsh` / `iptables` over the system `ssh` binary | Default — nothing to install on the node |
| `agent` | Calls `agent/node_agent.py` over HTTP with a shared key | Faster, richer stats, no SSH key management |
| `mock` | Simulates a node completely | Demos, CI, development, `--selftest` |
| `local` | The machine the bot runs on | Single-box setups |

Placement picks the best node by capacity, load, requested type, plan group and
region; a node parked in maintenance is never offered; a full node is never
over-subscribed; and when nothing fits, the reason is reported in plain language
rather than a stack trace.

Health runs every `NODE_HEALTH_INTERVAL` seconds — a driver ping, or a TCP
connect to the SSH/agent port (a genuine end-to-end test of the WireGuard
tunnel). State changes are persisted, survive restarts, and push an immediate
dashboard refresh plus a log-channel message. Set
`SIMULATED_HEALTH_CHECK=true` to watch the whole system live before any hardware
exists.

---

## The node agent

Optional, dependency-free (standard library only), and the same HTTP contract the
bot's `AgentDriver` speaks.

```bash
# on the node
python3 agent/node_agent.py --print-key        # 32 bytes of hex for the bot's .env
python3 agent/node_agent.py --print-systemd    # a ready unit file
sudo NODE_AGENT_KEY=<key> python3 agent/node_agent.py --host 100.64.0.11 --port 8790
```

- authenticates every request with `X-Node-Key` (constant-time compare), `403` without it
- binds its Tailscale address and **refuses `0.0.0.0`** unless `--allow-public` is passed
- LXC via `lxc`/`incus`, KVM via `virsh`/`virt-install` with a cloud-init seed
- host statistics from `/proc`, per-instance stats, exec, console log, processes, network
- port forwards as LXD proxy devices or persisted DNAT rules that are re-applied on start
- `404` for a route it does not know and `400` for a payload it cannot use, so an
  out-of-date agent says so instead of looking broken

Put the key in the bot's `.env` as `NODE_<NAME>_API_KEY` and set that node's
driver field to `agent`.

---

## The live dashboard

One message in one channel (`DASHBOARD_CHANNEL_ID`, or `!dashboard here` for
staff). It is public, never times out, re-registers its buttons after a restart,
re-posts itself if somebody deletes it, refreshes on a timer **and** the instant
a node flips state.

- cluster pulse and a 🟢/🟠/🔴/⚪ state line
- a card per node: transport, type support, latency, CPU/RAM/disk heat bars, capacity, maintenance
- server totals, a CPU/RAM/disk meter, and a sparkline of the last 24 samples
- bot vitals: uptime, gateway latency, guilds, members, command count
- buttons for Deploy · Servers · Nodes · Plans · Help · Start · Stop · Restart · SSH · Web SSH · Stats · Console · Ports · Manage · Rebuild · Orphans · Staff

Every control button opens a **private** picker listing only *your* servers, and
every detail it reveals is ephemeral. `!mydash` gives a member the same personal
card on demand; `!status` is the read-only cluster view.

The rule throughout: *the panel is public, the detail is ephemeral.*

---

## The web console

`WEB_CONSOLE_ENABLED=true` starts one small HTTP server (aiohttp) that serves:

| Route | What it is |
|---|---|
| `/dashboard` | the read-only purple/blue dashboard, polling `/api/cluster` every 5 s |
| `/api/cluster` | the exact snapshot the Discord dashboard renders, as JSON |
| `/console/<token>` | a browser terminal (WebSocket, with a REST fallback) for **one** server |
| `/healthz` | liveness probe |

Console links are minted per server by the 🌐 Web SSH button or `!webssh`:
single-server, 30-minute, use-counted, PIN-protected. The PIN is stored only as
a fingerprint and compared in constant time; the server password is never stored
in the token and never sent to the browser; every command is written to the
audit log. Bind to `127.0.0.1` and put a TLS proxy in front, then set
`WEB_CONSOLE_PUBLIC_URL` so the link the bot posts is the public one.

With `paramiko` installed the console upgrades to a real interactive PTY; without
it, it runs in line mode — one command per round trip — which is why `paramiko`
is optional rather than required.

---

## Configuration

`.env.example` is the documentation: twelve commented sections covering identity
and palette, Discord, mode, nodes and cluster, free specs, invite plans, paid
plans, feature flags, the dashboard, the web console, security and storage, and
the reserved panel field. Copy it, or let the wizard build it:

```bash
python -m scripts.setup_env                 # interactive
python -m scripts.setup_env --yes           # every default, no prompts
python -m scripts.setup_env --mode invite --name MyHosting --force
python -m scripts.setup_env --check-only    # validate the .env you have
```

The wizard generates `SECRET_KEY` and one `NODE_<NAME>_API_KEY` per agent node,
never invents a Discord token, keeps a timestamped backup before overwriting,
offers your current values as defaults, and validates the result with the real
parser before it finishes.

Precedence is deliberate: **the environment as it was when the process started**
(so a systemd unit or `--mode` on the command line wins) → **the `.env` file** →
**the built-in default**. An empty line in `.env` means "use the default", and
`Services.reload_config()` can therefore unset something as well as set it.

The palette is configuration too — `BRAND_COLOR`, `ACCENT_COLOR`,
`DASHBOARD_COLOR` and friends drive every embed, panel, button and web page at
once. The shipped theme is a professional purple/blue:

| | | | |
|---|---|---|---|
| brand | `#7C5CFF` | accent | `#4C8DFF` |
| dashboard | `#5B4BFF` | node | `#A86BFF` |
| network | `#37C8E8` | vault | `#C77DFF` |
| success | `#3DDC97` | danger | `#FF5C7A` |
| warning | `#FFC24B` | info | `#5AA9FF` |

---

## Command surface

Prefix commands (default `!`) and slash commands are generated from the same
definitions, so they never drift. Counts per mode, from `--selftest`:

| Mode | Prefix | Slash | Help entries | Cogs |
|---|---|---|---|---|
| free | 65 | 22 | 63 | Core, Server, Port, Free, System, Admin |
| invite | 69 | 24 | 66 | Core, Server, Port, Invite, System, Admin |
| paid | 68 | 23 | 65 | Core, Server, Port, Paid, System, Admin |

A few worth knowing:

```
!deploy !servers !server <name> !start !stop !restart !rebuild !resize !migrate
!ports !forward <port> !ssh !webssh !console !stats !processes !network !logs
!snapshot !restore !password !renew !delete
!dashboard [here] !mydash !status !nodes !node <name> !orphans !health
!plans !claim <plan> !invites !leaderboard      (invite mode)
!plans !order !orders                          (paid mode)
!help [command] !about !ping
!staff !ban !unban !staffadd !grant !refund !stopall !reload !audit !export
```

`!help` is a searchable registry with categories, examples, cooldowns and
required features — filtered to the active mode, so it never advertises a command
that does not exist.

---

## Project layout

```
app/
  main.py        entry point: CLI, preflight, --check, --selftest, --web-only
  bot.py         HostingBot: setup hook, cog loading, background loops, presence
  config.py      the .env contract: parsing, validation, plans, node specs
  db.py          SQLite (WAL, one serialised writer, 0600, backups, schema v3)
  models.py      Virtualisation, NodeStatus, ServerBlueprint, Credentials, NodeResult
  security.py    passwords, encryption, rate limits, fraud score, audit log
  entitlement.py who may do what, per mode, per plan, per expiry
  invites.py     the invite economy
  services.py    naming, ports, servers, nodes — the business logic
  cluster.py     node registry, health loop, placement
  drivers.py     ssh · agent · mock · local node drivers
  dashboard.py   the channel-resident live dashboard keeper
  webconsole.py  console tokens + the aiohttp app (/dashboard, /api/cluster, /console)
  theme.py       one embed builder, pills, meters, heat bars, sparklines, cards
  util.py        validation, formatting, secrets, async helpers
  commands/      base · core · servers · ports · plans · system · admin
  views/         base · deploy · manage · cluster_views · plans · help · dashboard
agent/node_agent.py   standalone node agent (standard library only)
scripts/setup_env.py  the .env wizard
web/dashboard.html    the read-only dashboard (purple/blue, live polling)
web/console.html      the browser terminal
tests/                304 tests, no hardware required
```

---

## Testing

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

304 tests across 12 modules, all running against the `mock` driver and a
throwaway database — no Discord token, no SSH, no LXC, no network:

| Module | Covers |
|---|---|
| `test_config` | the `.env` contract: modes, node lines, Tailscale detection, plan shapes, colours, limits |
| `test_util` | validation, secrets, formatting, JSON, async helpers |
| `test_theme` | pills, meters, cards, embed limits, the configured palette |
| `test_cluster` | placement, capacity, maintenance, health, status reporting |
| `test_entitlements` | the three modes, feature gating, expiry, quota counters |
| `test_invites` | earning, spending, refunds, stay bonuses, leaderboard |
| `test_services` | the whole server lifecycle: deploy → ports → rebuild → expire → delete |
| `test_webconsole` | tokens, PINs, use limits, audit, the dashboard snapshot |
| `test_bot_assembly` | the real bot for all three modes, command collisions, mode isolation |
| `test_node_agent` | the agent over real loopback HTTP: auth, payloads, honest failures |
| `test_setup_env` | the wizard as a subprocess, judged by the real parser |

`--selftest` is the same idea from the command line: it assembles the bot, loads
every cog, renders the dashboard, reads the cluster and resolves an entitlement,
then reports instead of hiding anything.

---

## Security notes

- **Rotate the token if it was ever committed.** A Discord token in Git history
  stays there after the file is deleted — reset it in the developer portal.
- `.env`, `data/`, databases, logs and backups are git-ignored; `.env.example`
  ships with empty secrets only.
- Server passwords are encrypted with `SECRET_KEY` (Fernet when `cryptography` is
  installed) and delivered **by DM only**, never in a channel.
- Console tokens are single-server, short-lived, use-counted and PIN-protected;
  the PIN is stored as a fingerprint and compared with `hmac.compare_digest`.
- Guest commands run through the node driver with a stripped environment; the
  browser never talks to a node and never sees a password.
- The MOTD written into a server is generated locally — **nothing is downloaded
  or piped into a shell** on your nodes or your guests.
- Destructive actions are confirmed, panels are author-locked, staff actions are
  audited, and the agent refuses to bind a public interface without an explicit
  flag.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `DISCORD_TOKEN is missing` | Put the token in `.env`, and enable both intents in the portal |
| Bot connects, prefix commands do nothing | Message Content Intent is off |
| Slash commands missing | Set `GUILD_ID` for instant sync, or wait up to an hour for global sync |
| `Every node is offline` | `tailscale status` on the node; check `NODES` host/port; try `--selftest` with `NODE_DRIVER=mock` |
| Deploy fails at "Install and configure SSH" | The node needs `lxc`/`incus` (or `virsh`) and root, and the image must be pullable |
| Console link does not open | `WEB_CONSOLE_HOST` must be reachable; behind a proxy set `WEB_CONSOLE_PUBLIC_URL` |
| `agent driver but NODE_<NAME>_API_KEY is empty` | `agent/node_agent.py --print-key`, then put it in `.env` |
| Dashboard never appears | Set `DASHBOARD_CHANNEL_ID`, or run `!dashboard here` in the channel |

---

Built for **Gamer_Aditya764**. v1.0.0.
