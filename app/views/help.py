"""
Help system
===========

One browsable help panel with the five categories the hosting uses:

===========  ==============================================================
``user``     👤 User commands — everything a member needs day to day
``admin``    🛡️ Admin commands — staff tools (hidden from non-staff)
``vps``      📦 VPS management — deploy, power, rebuild, resize, credentials
``ports``    🔌 Port forwarding — opens, quotas, connect strings
``system``   ⚙️ System commands — cluster status, nodes, health, config
===========  ==============================================================

Commands register themselves with :class:`HelpRegistry` (the cogs call
:func:`HelpRegistry.add` at import time), which means help can never drift away
from what the bot actually offers, and a command hidden by the active
``OPERATING_MODE`` is hidden from help too.

The panel offers a category dropdown, prev/next paging, and a keyword search —
so ``!help ports`` and typing "forward" in the search box both land in the same
place.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import discord

from .. import theme, util
from ..config import Config, HostingMode
from .base import BaseView, Paginator, deny, options_for, respond

LOGGER = logging.getLogger("views.help")

#: Category key -> (emoji, title, blurb).
CATEGORIES: Dict[str, Tuple[str, str, str]] = {
    "user": ("👤", "User commands",
             "Everything you need day to day — your servers, invites and account."),
    "vps": ("📦", "VPS management",
            "Deploy, start, stop, rebuild, resize and manage credentials."),
    "ports": ("🔌", "Port forwarding",
             "Open ports on your server, check quotas and build connect strings."),
    "system": ("⚙️", "System commands",
               "Cluster status, node health, local IPs and bot configuration."),
    "admin": ("🛡️", "Admin commands",
              "Staff tools: members, plans, nodes, orders and maintenance."),
}

#: Display order of the categories.
CATEGORY_ORDER: Tuple[str, ...] = ("user", "vps", "ports", "system", "admin")


@dataclass
class HelpEntry:
    """One documented command or button flow."""

    name: str
    category: str
    summary: str
    usage: str = ""
    detail: str = ""
    aliases: Tuple[str, ...] = ()
    staff_only: bool = False
    owner_only: bool = False
    modes: Tuple[str, ...] = ()          # empty = every mode
    buttons: Tuple[str, ...] = ()        # panel buttons that do the same thing
    examples: Tuple[str, ...] = ()

    @property
    def line(self) -> str:
        prefix = ""
        locks = "🔒" if self.staff_only else ("👑" if self.owner_only else "")
        aliases = f" -# ({', '.join(self.aliases)})" if self.aliases else ""
        return f"{prefix}{locks} `{self.usage or self.name}` — {self.summary}{aliases}"

    def visible_in(self, mode: HostingMode) -> bool:
        return not self.modes or mode.value in self.modes


class HelpRegistry:
    """The catalogue every help panel reads from."""

    def __init__(self) -> None:
        self._entries: Dict[str, HelpEntry] = {}

    def add(self, entry: HelpEntry) -> HelpEntry:
        self._entries[entry.name.lower()] = entry
        return entry

    def command(self, name: str, category: str, summary: str, *, usage: str = "",
                detail: str = "", aliases: Sequence[str] = (), staff_only: bool = False,
                owner_only: bool = False, modes: Sequence[str] = (),
                buttons: Sequence[str] = (), examples: Sequence[str] = ()) -> HelpEntry:
        """Register a command (usable as a decorator factory too)."""
        return self.add(HelpEntry(
            name=name, category=category, summary=summary,
            usage=usage or name, detail=detail, aliases=tuple(aliases),
            staff_only=staff_only, owner_only=owner_only, modes=tuple(modes),
            buttons=tuple(buttons), examples=tuple(examples),
        ))

    def entries(self, *, category: str = "", mode: Optional[HostingMode] = None,
                staff: bool = False, owner: bool = False) -> List[HelpEntry]:
        out: List[HelpEntry] = []
        for entry in self._entries.values():
            if category and entry.category != category:
                continue
            if mode is not None and not entry.visible_in(mode):
                continue
            if entry.staff_only and not (staff or owner):
                continue
            if entry.owner_only and not owner:
                continue
            out.append(entry)
        out.sort(key=lambda item: (CATEGORY_ORDER.index(item.category)
                                   if item.category in CATEGORY_ORDER else 99, item.name))
        return out

    def search(self, needle: str, *, mode: Optional[HostingMode] = None,
               staff: bool = False, owner: bool = False) -> List[HelpEntry]:
        """Rank entries by how well they match ``needle``."""
        wanted = str(needle).strip().lower()
        if not wanted:
            return []
        scored: List[Tuple[int, HelpEntry]] = []
        for entry in self.entries(mode=mode, staff=staff, owner=owner):
            score = 0
            if entry.name.lower() == wanted:
                score = 100
            elif wanted in entry.name.lower():
                score = 60
            elif any(wanted == alias for alias in entry.aliases):
                score = 55
            elif any(wanted in alias for alias in entry.aliases):
                score = 40
            if wanted in entry.summary.lower():
                score += 20
            if wanted in entry.detail.lower():
                score += 10
            if wanted in entry.category.lower():
                score += 8
            if any(wanted in button.lower() for button in entry.buttons):
                score += 5
            if score:
                scored.append((score, entry))
        scored.sort(key=lambda item: (-item[0], item[1].name))
        return [entry for _, entry in scored[:24]]

    def get(self, name: str) -> Optional[HelpEntry]:
        return self._entries.get(str(name).strip().lower())

    def replace_with(self, other: "HelpRegistry") -> "HelpRegistry":
        """Adopt another registry's entries in place.

        ``bot.build_help_registry`` uses this to keep the process-wide
        :data:`REGISTRY` in step after a ``!reload``: panels restored from a
        previous session fall back to ``REGISTRY``, so it must never go stale.
        """
        self._entries = dict(other._entries)
        return self

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)

    def categories(self, *, mode: Optional[HostingMode] = None, staff: bool = False,
                   owner: bool = False) -> List[Tuple[str, int]]:
        """``(category, count)`` pairs that actually have visible entries."""
        out = []
        for key in CATEGORY_ORDER:
            count = len(self.entries(category=key, mode=mode, staff=staff, owner=owner))
            if count:
                out.append((key, count))
        return out


#: Process-wide registry; cogs populate it at import time.
REGISTRY = HelpRegistry()


def build_default_registry(config: Config) -> HelpRegistry:
    """Populate :data:`REGISTRY` for the active configuration.

    Entries belonging to an inactive ``OPERATING_MODE`` are still registered
    (with ``modes`` set) but are filtered out at render time, so switching the
    mode in ``.env`` immediately hides the other modes' commands from help.
    """
    registry = REGISTRY
    registry._entries.clear()
    prefix = config.prefix
    mode = config.mode

    def cmd(name: str, category: str, summary: str, **kwargs: Any) -> None:
        kwargs.setdefault("usage", f"{prefix}{name}")
        registry.command(name, category, summary, **kwargs)

    # ── user ─────────────────────────────────────────────────────────────────
    cmd("help", "user", "This panel — browse every command by category.",
        aliases=["h", "commands", "cmds"], buttons=["❓ Help"])
    cmd("about", "user", "What this hosting is, who runs it and how to reach us.",
        aliases=["info", "hosting"], buttons=["ℹ️ About"])
    cmd("ping", "user", "Bot latency, gateway health and cluster round-trip.",
        buttons=["🏓 Ping"])
    cmd("status", "user", "Live cluster status board: nodes, health and totals.",
        aliases=["uptime", "nodes"], buttons=["🖧 Status"], detail=(
            "Opens an auto-refreshing board with every node's pill, latency and load. "
            "Nodes connect securely via the HMAC-SHA256 Node Agent."))
    cmd("myvps", "user", "List your servers with state, specs and expiry.",
        aliases=["servers", "list"], buttons=["📦 My servers"])
    cmd("manage", "user", "Open the button panel for your servers.",
        aliases=["panel", "control"], buttons=["🎛️ Manage"], detail=(
            "The panel replaces most commands: start, stop, restart, stats, console, "
            "password, ports, share, reinstall and the advanced tools are buttons."))
    cmd("dashboard", "user", "The live cluster dashboard: nodes, load and quick actions.",
        aliases=["dash", "board"], buttons=["🖧 Nodes", "▶️ Start", "⏹️ Stop", "🔄 Restart",
                                            "🔐 SSH", "🌐 Web SSH"], detail=(
            "Posts the same board that lives in the dashboard channel. Every management "
            "button opens a private picker listing only *your* servers, so the public "
            "board stays clean and nobody can touch anybody else's machine.\n"
            f"Staff can run `{prefix}dashboard here` to make a channel its permanent home."),
        examples=[prefix + "dashboard", prefix + "dashboard here"])
    cmd("mydash", "user", "An auto-refreshing card of your own server.",
        aliases=["live", "mylive"], buttons=["📈 Live"])
    cmd("ssh", "user", "Your SSH command and address, sent by DM.",
        aliases=["login", "credentials"], buttons=["🔑 Password → Send to DM"])
    cmd("renew", "user", "Extend a server's lifetime when renewal is open.",
        aliases=["extend"], buttons=["⏳ Renew"], detail=(
            f"Renewal opens {config.limits.renew_window_days} day(s) before expiry and "
            f"adds {config.limits.renew_days} day(s)."))
    if mode is HostingMode.INVITE:
        cmd("invites", "user", "Your invite card: total, left, bonus and leaderboard.",
            aliases=["invite", "inv"], modes=["invite"], buttons=["🎟️ Invites"], detail=(
                "Invite people with your Discord link, then spend the invites on a plan."))
        cmd("plans", "user", "Every invite plan and what it unlocks.",
            aliases=["tiers", "shop"], modes=["invite"], buttons=["📜 Plans"])
        cmd("claim", "user", "Claim a plan by spending invites.",
            usage=f"{prefix}claim <plan>", aliases=["redeem", "buy"], modes=["invite"],
            examples=[f"{prefix}claim gold", f"{prefix}claim 3"])
        cmd("leaderboard", "user", "Top inviters of this hosting.",
            aliases=["top", "lb"], modes=["invite"])
    if mode in (HostingMode.PAID, HostingMode.HYBRID):
        cmd("plans", "user", "Every paid plan, price and specs.",
            aliases=["tiers", "shop", "pricing"], modes=["paid", "hybrid"], buttons=["💳 Plans"])
        cmd("myplan", "user", "Your current plan, expiry and what it unlocks.",
            aliases=["subscription"], modes=["paid", "hybrid"])
        cmd("orders", "user", "Your plan requests and their status.",
            modes=["paid", "hybrid"])
    if mode in (HostingMode.FREE, HostingMode.HYBRID):
        cmd("tier", "user", "What the free tier gives you.",
            aliases=["freetier"], modes=["free", "hybrid"], buttons=["🆓 Free tier"])
    cmd("deploy", "user", "Open the deploy panel and build a new server.",
        aliases=["create", "new"], buttons=["🚀 Deploy"], detail=(
            "Four clicks: virtualisation type (LXC or KVM), operating system, node and "
            "specs. A live progress panel shows all eleven build steps."))

    # ── vps management ───────────────────────────────────────────────────────
    cmd("start", "vps", "Start one of your servers.", usage=f"{prefix}start [server]",
        buttons=["▶ Start"])
    cmd("stop", "vps", "Stop a server (add `force` to cut the power).",
        usage=f"{prefix}stop [server] [force]", buttons=["⏹ Stop"])
    cmd("restart", "vps", "Restart a server.", usage=f"{prefix}restart [server]",
        buttons=["🔄 Restart"])
    cmd("stats", "vps", "Live CPU, RAM, disk and network for a server.",
        usage=f"{prefix}stats [server]", buttons=["📊 Stats"])
    cmd("console", "vps", "Tail the server's console/system log.",
        usage=f"{prefix}console [server]", buttons=["📟 Console"])
    cmd("exec", "vps", "Run one command inside your server and see the output.",
        usage=f"{prefix}exec <command…>", aliases=["run", "cmd"], buttons=["⌨️ Execute"],
        examples=[f"{prefix}exec apt update", f"{prefix}exec df -h"])
    cmd("rebuild", "vps", "Reinstall the OS, keeping name, node and forwards.",
        usage=f"{prefix}rebuild [server]", aliases=["reinstall"], buttons=["♻ Reinstall"])
    cmd("delete", "vps", "Destroy a server and free its slot.",
        usage=f"{prefix}delete [server]", aliases=["destroy"], buttons=["🗑️ Delete"])
    cmd("password", "vps", "Rotate the root password (sent to you by DM).",
        usage=f"{prefix}password [server]", aliases=["passwd"], buttons=["🔑 Password"])
    cmd("sshkey", "vps", "Install an SSH public key on your server.",
        usage=f"{prefix}sshkey <key>", aliases=["addkey"], buttons=["🗝️ Add SSH key"])
    cmd("localip", "vps", "The address your server has on its node ('get ip local').",
        usage=f"{prefix}localip [server]", aliases=["ip", "getip"], buttons=["📍 Local IP"],
        detail="Shows your container's internal network address.")
    cmd("processes", "vps", "Top processes inside your server.",
        usage=f"{prefix}processes [server]", aliases=["ps", "top"], buttons=["🧾 Processes"])
    cmd("netinfo", "vps", "Interfaces, routes and DNS inside your server.",
        usage=f"{prefix}netinfo [server]", aliases=["network"], buttons=["🌐 Network"])
    cmd("syslog", "vps", "Recent system log lines from your server.",
        usage=f"{prefix}syslog [server]", aliases=["logs"], buttons=["📜 Logs"])
    cmd("snapshot", "vps", "Create or restore a snapshot (premium).",
        usage=f"{prefix}snapshot <create|list|restore> [label]", aliases=["snap"],
        buttons=["📸 Snapshot"])
    cmd("resize", "vps", "Change RAM, vCPU or disk (premium).",
        usage=f"{prefix}resize <ram|cpu|disk> <value>", buttons=["🎚️ Resize"],
        examples=[f"{prefix}resize ram 4096", f"{prefix}resize disk 80"])
    cmd("migrate", "vps", "Move a server to another node (premium).",
        usage=f"{prefix}migrate <node>", buttons=["🚚 Migrate"])
    cmd("share", "vps", "Give a friend access to your server.",
        usage=f"{prefix}share <user>", aliases=["unshare"], buttons=["👥 Share"])
    cmd("webssh", "vps", "A short-lived browser terminal link (premium).",
        aliases=["terminal"], buttons=["🌐 Web SSH"])
    cmd("specs", "vps", "What your plan allows: RAM, vCPU, disk, ports, servers.",
        aliases=["limits", "quota"], buttons=["📏 Specs"])

    # ── ports ────────────────────────────────────────────────────────────────
    cmd("ports", "ports", "Port-forwarding panel for your servers.",
        buttons=["🔌 Ports"], detail=(
            "Each forward maps a port on the node to a port inside your server, TCP and "
            "UDP together. Connect with `<node IP>:<host port>`."))
    cmd("forward", "ports", "Open a port on your server.",
        usage=f"{prefix}forward <port> [tcp|udp|both] [server]", aliases=["port", "open"],
        examples=[f"{prefix}forward 25565", f"{prefix}forward 80 tcp"],
        buttons=["➕ Add forward"])
    cmd("unforward", "ports", "Close a forwarded port.",
        usage=f"{prefix}unforward <port> [server]", aliases=["closeport"],
        buttons=["remove from the dropdown"])
    cmd("forwards", "ports", "List every forward you own.",
        aliases=["portlist"], buttons=["🔌 Ports"])
    cmd("reforward", "ports", "Re-create all forwards after a node reboot.",
        aliases=["fixports"], buttons=["🔁 Re-create all"])

    # ── system ───────────────────────────────────────────────────────────────
    cmd("cluster", "system", "Cluster panel: every node, load and capacity.",
        aliases=["nodes", "health"], buttons=["🖥️ Nodes"])
    cmd("node", "system", "One node in detail: stats, servers, ping.",
        usage=f"{prefix}node <name>", staff_only=True, buttons=["🖥️ Node panel"])
    cmd("check", "system", "Run a node health check immediately.",
        usage=f"{prefix}check [node]", staff_only=True, buttons=["🩺 Check now"])
    cmd("localip-node", "system", "Control plane host address and configured nodes.",
        aliases=["myip"], buttons=["📍 Local IP"], staff_only=True)
    cmd("graph", "system", "Usage history chart for a server or a node.",
        usage=f"{prefix}graph [server|node]", aliases=["history"])
    cmd("audit", "system", "Recent audit entries (staff).",
        usage=f"{prefix}audit [action]", staff_only=True)
    cmd("config", "system", "Show the running configuration (staff).",
        aliases=["settings"], staff_only=True)
    cmd("reload", "system", "Reload .env without restarting (staff).",
        staff_only=True, detail=(
            "Re-reads .env, re-registers nodes (keeping their live status), swaps plans "
            "and limits, and drops the entitlement cache."))
    cmd("backup", "system", "Back up the database file (staff).", staff_only=True)
    cmd("broadcast", "system", "DM every member who owns a server (staff).",
        usage=f"{prefix}broadcast <message>", staff_only=True)

    # ── admin ────────────────────────────────────────────────────────────────
    cmd("admin", "admin", "The staff panel: members, servers, plans, orders.",
        aliases=["staff", "mod"], staff_only=True, buttons=["🛡️ Admin"])
    cmd("create", "admin", "Create a server for somebody else.",
        usage=f"{prefix}create <user> [type] [node]", staff_only=True)
    cmd("listall", "admin", "Every server on the cluster.",
        usage=f"{prefix}listall [node]", aliases=["all"], staff_only=True)
    cmd("userinfo", "admin", "A member's plan, quota, invites and servers.",
        usage=f"{prefix}userinfo <user>", aliases=["whois"], staff_only=True)
    cmd("suspend", "admin", "Suspend a server (stops it and blocks the owner).",
        usage=f"{prefix}suspend <server> [reason]", staff_only=True)
    cmd("unsuspend", "admin", "Lift a suspension and start the server again.",
        usage=f"{prefix}unsuspend <server>", staff_only=True)
    cmd("whitelist", "admin", "Exempt a server from expiry and auto-suspend.",
        usage=f"{prefix}whitelist <server>", aliases=["unwhitelist"], staff_only=True)
    cmd("setexp", "admin", "Set or clear a server's expiration date.",
        usage=f"{prefix}setexp <server> <days|clear>", aliases=["expiration"], staff_only=True)
    cmd("give", "admin", "Give a member a plan, port slots or server slots.",
        usage=f"{prefix}give <user> <plan|ports|servers> <value>", staff_only=True,
        examples=[f"{prefix}give @user plan gold", f"{prefix}give @user ports 5"])
    cmd("giveinvites", "admin", "Grant bonus invites (invite mode).",
        usage=f"{prefix}giveinvites <user> <amount>", staff_only=True, modes=["invite"])
    cmd("order", "admin", "Approve, refuse or list plan requests (paid mode).",
        usage=f"{prefix}order <approve|deny|list> [id]", staff_only=True, modes=["paid"])
    cmd("addnode", "admin", "Show the node line for a new machine.",
        usage=f"{prefix}addnode <name> <host>", staff_only=True, detail=(
            "Prints the exact `NODES` entry for a machine. You can paste it into .env, or "
            f"add the node without a restart through `{prefix}nodeadmin` (or /admin → Nodes), "
            "which stores it in the database."))

    # ── the configuration dashboard ──────────────────────────────────────────
    cmd("adminsettings", "admin", "Manage mode, nodes, plans, limits and branding.",
        aliases=["configpanel", "adminconfig"], staff_only=True,
        buttons=["🧭 Mode", "🖥️ Nodes", "📦 Plans", "🎛️ Settings", "📜 Audit"], detail=(
            "Everything that used to live in .env, editable from Discord: the operating "
            "mode, the plan lists, the cluster, the free limits, the palette. Changes are "
            "validated before they are stored and apply without a restart. The same store "
            "backs the web dashboard, so both stay in step."))
    cmd("nodeadmin", "admin", "Add, edit, park, probe and remove cluster nodes.",
        aliases=["managenodes", "editnodes"], staff_only=True,
        buttons=["🖥️ Nodes", "＋ Add node", "🅿️ Park", "🩺 Check"], detail=(
            "Nodes are stored in the database in the same `name:host:port:driver:group:"
            "Connect nodes from `/admin` → Nodes using the 1-command HMAC-SHA256 Node Agent."))
    cmd("manageplans", "admin", "Add, edit, reorder and delete the plan lists.",
        usage=f"{prefix}manageplans [free|invite|paid]",
        aliases=["planadmin", "editplans"], staff_only=True,
        buttons=["📦 Plans", "🧮 Specs", "🎟️ Terms", "✨ Features", "🌱 Seed"], detail=(
            "Each mode keeps its own list, whether or not it is the active one. Invite "
            "plans cost invites; paid plans have a price per period. A modal holds five "
            "inputs, so a plan is edited through Specs, Terms and Features — each one "
            "pre-fills its own fields and the rest of the record is preserved."))
    cmd("setmode", "admin", "Switch between free, invite and paid mode.",
        usage=f"{prefix}setmode <free|invite|paid>", aliases=["switchmode", "mode"],
        staff_only=True, owner_only=True, detail=(
            "Applies immediately: plans, entitlements, the deploy panel and the help "
            "categories all follow. Invite and paid mode need a plan list, so switching to "
            "one seeds its defaults when the list is empty."))
    cmd("webadmin", "admin", "The link to the web admin dashboard.",
        aliases=["adminurl", "adminweb"], staff_only=True, detail=(
            "Opens /admin on the bot's own web server: the full configuration editor in a "
            "browser, with the cluster overview, people, servers, the audit log and a .env "
            "export. Signs in with ADMIN_SECRET from .env."))
    cmd("orphans", "admin", "Find instances that are not tracked (or vice versa).",
        staff_only=True, buttons=["🧹 Orphan scan"])
    cmd("maintenance", "admin", "Park a node so it stops receiving new servers.",
        usage=f"{prefix}maintenance <node> [on|off]", staff_only=True,
        buttons=["🚧 Maintenance"])
    cmd("ban", "admin", "Block or unblock a member from creating servers.",
        usage=f"{prefix}ban <user> [on|off]", aliases=["unban"], staff_only=True,
        owner_only=True)
    cmd("staffadd", "admin", "Add or remove a staff member by ID.",
        usage=f"{prefix}staffadd <add|remove> <user>", staff_only=True, owner_only=True)

    return registry


# ═════════════════════════════════════════════════════════════════════════════
# Panel
# ═════════════════════════════════════════════════════════════════════════════


class HelpView(BaseView):
    """Category browser with search."""

    lock_to_author = False
    PER_PAGE = 8

    def __init__(self, services: Any, author_id: int, *, category: str = "",
                 registry: Optional[HelpRegistry] = None, timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.registry = registry or REGISTRY
        self.category = category or self._first_category(services, author_id)
        self.page = 0
        self.search_results: List[HelpEntry] = []
        self._sync_options()

    @property
    def staff(self) -> bool:
        with contextlib.suppress(Exception):
            return self.services.guard.config.is_staff_id(self.author_id or 0)
        return False

    def _visible(self, category: str = "") -> List[HelpEntry]:
        return self.registry.entries(
            category=category or self.category,
            mode=self.services.config.mode,
            staff=self.staff,
            owner=self.services.config.owner_id == self.author_id,
        )

    def _first_category(self, services: Any, author_id: int) -> str:
        return "user"

    def _sync_options(self) -> None:
        staff = self.staff
        counts = self.registry.categories(mode=self.services.config.mode, staff=staff,
                                          owner=self.services.config.owner_id == self.author_id)
        self.category_select.options = options_for([
            (key, f"{CATEGORIES[key][0]} {CATEGORIES[key][1]}",
             f"{count} command(s) • {CATEGORIES[key][2][:60]}")
            for key, count in counts if key in CATEGORIES
        ])
        self.category_select.placeholder = CATEGORIES.get(
            self.category, ("❓", "Help", ""))[1]

    async def render(self) -> discord.Embed:
        if self.search_results:
            entries = self.search_results
            title = f"🔎 {len(entries)} result(s)"
            colour = "info"
        else:
            entries = self._visible()
            emoji, label, blurb = CATEGORIES.get(self.category, ("❓", "Help", ""))
            title = f"{emoji} {label}"
            colour = "brand"
            blurb_text = blurb
        pages = [entries[i:i + self.PER_PAGE] for i in range(0, len(entries), self.PER_PAGE)]
        if not pages:
            pages = [[]]
        self.page = max(0, min(self.page, len(pages) - 1))
        chunk = pages[self.page]

        if self.search_results:
            description = "-# Clear the search with **All commands**."
        else:
            description = f"-# {blurb_text}"
        card = theme.embed(title, description, colour, theme=self.theme)

        prefix = self.config.prefix
        lines = [entry.line for entry in chunk] or ["Nothing here yet."]
        card.add_field(name="commands", value=util.non_empty("\n".join(lines)), inline=False)

        buttons = sorted({button for entry in chunk for button in entry.buttons})
        if buttons:
            theme.add_field(card, "🖱️ Or use the buttons",
                            util.human_list(buttons, conjunction="or", limit=8), False)
        if not self.search_results and self.category == "user":
            theme.add_field(
                card, "Start here",
                f"1. `{prefix}deploy` — build a server\n"
                f"2. `{prefix}manage` — control it with buttons\n"
                f"3. `{prefix}forward <port>` — open a port\n"
                f"4. `{prefix}status` — is everything up?",
                False,
            )
        if not self.staff:
            card.add_field(name="🔒 Staff commands",
                           value="Hidden — this panel only shows what you can use.",
                           inline=False)
        self._sync_options()
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= len(pages) - 1
        self.page_label.label = f"{self.page + 1}/{len(pages)}"
        return card

    @discord.ui.select(placeholder="Choose a category", min_values=1, max_values=1, row=0)
    async def category_select(self, interaction: discord.Interaction,
                              select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.category = str(select.values[0])
        self.page = 0
        self.search_results = []
        await self.refresh(interaction)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.primary, row=1)
    async def previous(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.page -= 1
        await self.refresh(interaction)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.secondary, disabled=True, row=1)
    async def page_label(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        return None

    @discord.ui.button(label="▶", style=discord.ButtonStyle.primary, row=1)
    async def next(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.page += 1
        await self.refresh(interaction)

    @discord.ui.button(label="Search", style=discord.ButtonStyle.secondary, emoji="🔎", row=1)
    async def search(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(HelpSearchModal(self))

    @discord.ui.button(label="All commands", style=discord.ButtonStyle.secondary,
                       emoji="📚", row=1)
    async def everything(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.search_results = []
        entries = self.registry.entries(mode=self.services.config.mode, staff=self.staff,
                                        owner=self.config.owner_id == self.author_id)
        pages: List[discord.Embed] = []
        per_page = 12
        for start in range(0, len(entries), per_page):
            chunk = entries[start:start + per_page]
            page = theme.embed(
                f"📚 All commands ({len(entries)})",
                f"-# Page {start // per_page + 1} of {-(-len(entries) // per_page)} • "
                f"mode `{self.config.mode.value}`",
                "brand", theme=self.theme, thumbnail=False,
            )
            grouped: Dict[str, List[str]] = {}
            for entry in chunk:
                grouped.setdefault(entry.category, []).append(entry.line)
            for key, lines in grouped.items():
                emoji, label, _ = CATEGORIES.get(key, ("❓", key, ""))
                page.add_field(name=f"{emoji} {label}", value=util.non_empty("\n".join(lines)),
                               inline=False)
            pages.append(page)
        paginator = Paginator(self.services, interaction.user.id, pages=pages or None,
                              lock=False)
        await respond(interaction, embed=paginator.current, view=paginator, ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=2)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


class HelpSearchModal(discord.ui.Modal):
    def __init__(self, view: HelpView) -> None:
        super().__init__(title="Search the help", timeout=300)
        self.view = view
        self.needle = discord.ui.TextInput(
            label="Command, keyword or button name",
            placeholder="forward, ports, deploy, snapshot…",
            required=True, max_length=40,
        )
        self.add_item(self.needle)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        view = self.view
        needle = str(self.needle.value or "").strip()
        results = view.registry.search(
            needle, mode=view.services.config.mode, staff=view.staff,
            owner=view.config.owner_id == interaction.user.id,
        )
        view.search_results = results
        view.page = 0
        await view.refresh()
        await respond(interaction, embed=theme.info(
            f"🔎 {len(results)} result(s) for “{needle}”",
            "\n".join(entry.line for entry in results[:8]) or
            "Nothing matched. Try a shorter word, or browse the categories.",
            theme=view.theme), ephemeral=True)


def entry_card(entry: HelpEntry, *, theme_: theme.Theme, prefix: str = "!") -> discord.Embed:
    """One command in detail — used by ``!help <command>``."""
    emoji, label, _ = CATEGORIES.get(entry.category, ("❓", "Command", ""))
    card = theme.embed(
        f"{emoji} `{entry.usage or entry.name}`",
        entry.summary,
        "brand", theme=theme_, thumbnail=False,
    )
    if entry.detail:
        theme.add_field(card, "Details", entry.detail, False)
    if entry.aliases:
        theme.add_field(card, "Aliases",
                        util.human_list([util.inline(a) for a in entry.aliases]), True)
    if entry.buttons:
        theme.add_field(card, "🖱️ Panel buttons",
                        util.human_list(entry.buttons, limit=6), True)
    locks = []
    if entry.owner_only:
        locks.append("👑 owner only")
    elif entry.staff_only:
        locks.append("🔒 staff only")
    if entry.modes:
        locks.append(f"🎛️ mode: {', '.join(entry.modes)}")
    if locks:
        theme.add_field(card, "Access", util.human_list(locks), True)
    if entry.examples:
        theme.add_field(card, "Examples",
                        util.code_block("\n".join(entry.examples), limit=400), False)
    return card


__all__ = [
    "CATEGORIES", "CATEGORY_ORDER", "HelpEntry", "HelpRegistry", "HelpSearchModal",
    "HelpView", "REGISTRY", "build_default_registry", "entry_card",
]
