"""
System commands
===============

Cluster, nodes, health, history and bot housekeeping.

``status`` (public) lives in the core cog; this cog holds the staff-facing side:

``cluster`` ``node`` ``check`` ``localip-node`` ``graph`` ``audit`` ``config``
``reload`` ``backup`` ``broadcast``

Nodes are declared in ``.env``, so ``addnode`` does not modify anything at
runtime — it prints the exact line to add and what to restart.  That keeps a
single source of truth and makes adding a machine reviewable in git.
"""

from __future__ import annotations

import contextlib
import logging
import platform
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from .. import theme, util
from ..cluster import resolve_local_ip, tailscale_addresses
from ..config import HostingMode, NodeSpec, NodeStatus, Virtualisation
from ..models import os_label
from ..security import PermissionDenied
from ..views.cluster_views import ClusterPanel, NodePanel, StatusBoard
from .base import HostingCog, owner, staff, throttle

LOGGER = logging.getLogger("commands.system")


class SystemCog(HostingCog):
    """Cluster introspection and bot housekeeping."""

    # ── cluster ──────────────────────────────────────────────────────────────
    @commands.command(name="cluster", aliases=["nodes", "health"],
                      help="Cluster panel: every node, load and capacity.")
    @throttle()
    async def cluster(self, ctx: commands.Context) -> None:
        view = ClusterPanel(self.services, ctx.author.id)
        await self.panel(ctx, view)

    @commands.command(name="node", help="One node in detail: stats, servers, ping.")
    @throttle()
    async def node_command(self, ctx: commands.Context, *, name: str = "") -> None:
        if not name.strip():
            board = StatusBoard(self.services, ctx.author.id)
            await self.panel(ctx, board)
            with contextlib.suppress(Exception):
                await board.start()
            return
        target = await self.node(ctx, name.strip())
        if not self.is_staff(ctx):
            # Members see a read-only card: state, latency and capacity only.
            card = theme.embed(
                f"{target.pill} `{target.name}`",
                f"-# {target.transport}",
                "node" if target.healthy else "danger", theme=self.theme, thumbnail=False,
            )
            theme.add_field(card, "Capabilities", target.spec.types_label, True)
            theme.add_field(card, "Servers", str(target.servers), True)
            theme.add_field(card, "Ping",
                            f"{target.latency_ms:.0f} ms" if target.healthy else "—", True)
            if target.region:
                theme.add_field(card, "Region", target.region, True)
            if target.healthy:
                card.add_field(name="Load", value=theme.meter(target.load.score / 100),
                               inline=False)
            await self.say(ctx, card)
            return
        view = NodePanel(self.services, ctx.author.id, target.name)
        await self.panel(ctx, view)

    @commands.command(name="check", aliases=["healthcheck", "pingnodes"],
                      help="Run a node health check immediately.")
    @staff()
    @throttle()
    async def check(self, ctx: commands.Context, *, name: str = "") -> None:
        spinner = await self.busy(ctx, "Checking nodes…" if not name else f"Checking `{name}`…")
        try:
            statuses = await self.services.nodes.check(name.strip())
        except PermissionDenied as exc:
            await self.done(spinner, theme.error(exc.title, exc.message, theme=self.theme))
            return
        lines = [f"{NodeStatus(status).pill} `{node}`" for node, status in statuses.items()]
        card = theme.success(
            f"Health check finished • {len(statuses)} node(s)",
            "\n".join(lines) or "No nodes are configured.",
            theme=self.theme,
        )
        cluster = self.services.cluster
        theme.add_field(card, "Pass time", f"{cluster.pass_seconds * 1000:.0f} ms", True)
        theme.add_field(card, "Mode",
                        "🧪 simulated" if self.config.cluster.simulated_health else "🩺 live",
                        True)
        theme.add_field(card, "Checks run", str(cluster.checks_run), True)
        await self.done(spinner, card)

    @commands.command(name="localip-node", aliases=["myip", "botip", "localip-host"],
                      help="The bot host's local and Tailscale addresses.")
    @throttle()
    async def localip_node(self, ctx: commands.Context) -> None:
        primary = await util.run_blocking(resolve_local_ip)
        tailscale = await util.run_blocking(tailscale_addresses)
        card = theme.embed(
            "📍 Bot host addresses",
            "What the nodes talk to when they call back, and what this machine "
            "sees as its own address.",
            "network", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Local IP", util.inline(primary), True)
        theme.add_field(card, "Hostname", util.inline(platform.node()), True)
        theme.add_field(card, "Tailscale IP(s)",
                        util.inline(", ".join(tailscale)) if tailscale else
                        "⚠️ none — is `tailscale up` running on this host?", True)
        rows = [
            [node.name, node.host, "yes" if node.is_tailscale else "no",
             node.status.value.upper(), f"{node.latency_ms:.0f}ms"]
            for node in self.services.cluster.nodes
        ]
        card.add_field(
            name="Nodes in .env",
            value=util.code_block(util.table(rows, ["NODE", "HOST", "TS", "STATE", "PING"])
                                  if rows else "no nodes configured", limit=900),
            inline=False,
        )
        await self.say(ctx, card)

    @commands.command(name="graph", aliases=["history", "chart", "usage-history"],
                      help="Usage history chart for a server or a node.")
    @throttle()
    async def graph(self, ctx: commands.Context, *, target: str = "") -> None:
        target = target.strip()
        cluster = self.services.cluster
        scope = "cluster"
        label = "the cluster"
        node = cluster.get(target) if target else None
        if node is not None:
            scope = f"node:{node.name}"
            label = f"node `{node.name}`"
            await util.run_blocking(self.services.nodes.stats, node.name)
        elif target:
            row = self.services.repo.server(target)
            if row is None:
                context = await self.server(ctx, target)
                row = context.row
            scope = f"server:{row['name']}"
            label = f"`{row['name']}`"
            info = await self.services.servers.info(row)
            await util.run_blocking(
                self.services.repo.snapshot, scope, cpu=info.cpu, ram=info.ram_percent,
                disk=info.disk_percent, net_in=info.net_in, net_out=info.net_out)
        rows = await util.run_blocking(self.services.repo.history, scope, limit=60)
        if len(rows) < 2:
            await self.note(
                ctx, "Not enough history",
                f"Only {len(rows)} sample(s) recorded for {label} so far.\n\n"
                f"-# Samples are taken every "
                f"{self.config.cluster.health_interval}s for nodes and on each stats read "
                f"for servers. Come back in a few minutes.",
            )
            return
        cpu = [float(row.get("cpu") or 0) for row in rows]
        ram = [float(row.get("ram") or 0) for row in rows]
        disk = [float(row.get("disk") or 0) for row in rows]
        card = theme.embed(
            f"📈 Usage history • {label}",
            f"-# {len(rows)} sample(s), oldest {util.discord_timestamp(rows[0]['ts'], 'R')}",
            "info", theme=self.theme, thumbnail=False,
        )
        card.add_field(name="CPU %", value=util.code_block(
            util.ascii_chart(cpu, label="%"), language="", limit=1000), inline=False)
        card.add_field(name="Memory %", value=util.code_block(
            util.ascii_chart(ram, label="%"), language="", limit=1000), inline=False)
        card.add_field(name="Disk %", value=util.code_block(
            util.ascii_chart(disk, label="%"), language="", limit=1000), inline=False)
        theme.add_field(card, "Trend",
                        f"CPU {theme.trend(cpu)} `{cpu[-1]:.0f}%`\n"
                        f"RAM {theme.trend(ram)} `{ram[-1]:.0f}%`\n"
                        f"DISK {theme.trend(disk)} `{disk[-1]:.0f}%`", False)
        await self.say(ctx, card)

    # ── housekeeping (staff) ─────────────────────────────────────────────────
    @commands.command(name="audit", aliases=["auditlog", "security-log"],
                      help="Recent audit entries.")
    @staff()
    @throttle()
    async def audit(self, ctx: commands.Context, action: str = "", count: int = 15) -> None:
        count = max(3, min(int(count or 15), 50))
        rows = await util.run_blocking(self.services.audit.entries, limit=count,
                                       action=action.strip() or None)
        if not rows:
            await self.note(ctx, "Nothing recorded",
                            "No audit entries match that filter yet.")
            return
        icons = {True: "✅", False: "⛔"}
        lines = [
            f"{icons.get(bool(row.get('success')), '❔')} `{row['action']}` "
            f"{util.discord_timestamp(row['ts'], 'R')}\n"
            f"-# by {row.get('actor') or 'system'}"
            + (f" → `{row['target']}`" if row.get("target") else "")
            + (f" • {util.truncate(row.get('detail'), 80)}" if row.get("detail") else "")
            for row in rows
        ]
        card = theme.embed(
            f"🧾 Audit log • {len(rows)} entr(ies)",
            "\n".join(lines),
            "dark", theme=self.theme, thumbnail=False,
        )
        summary = await util.run_blocking(self.services.audit.summary, hours=24)
        if summary:
            top = sorted(summary.items(), key=lambda item: -item[1])[:8]
            theme.add_field(card, "Last 24 h",
                            "\n".join(f"• `{action}` × {count}" for action, count in top), False)
        await self.say(ctx, card)

    @commands.command(name="config", aliases=["settings", "showconfig"],
                      help="Show the running configuration.")
    @staff()
    @throttle()
    async def config_command(self, ctx: commands.Context) -> None:
        config = self.config
        services = self.services
        card = theme.embed(
            f"⚙️ Running configuration • {config.branding.name}",
            f"-# Values come from `.env`. Nothing below is a secret — tokens and keys are "
            f"never shown.",
            "dark", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Identity",
                        f"name `{config.branding.name}`\n"
                        f"version `{config.branding.version}`\n"
                        f"developer `{config.branding.developer}`\n"
                        f"credit `{config.branding.credit}`", True)
        theme.add_field(card, "Mode",
                        f"{config.mode.emoji} `{config.mode.value}` — {config.mode.label}\n"
                        f"prefix `{config.prefix}`\n"
                        f"naming `{config.naming_scheme}`\n"
                        f"-# {services.naming.explain(ctx.author)}", True)
        theme.add_field(card, "Cluster",
                        f"{len(config.nodes)} node(s) • "
                        f"{services.cluster.tailscale_coverage:.0f}% on Tailscale\n"
                        f"driver default `{config.cluster.default_driver}`\n"
                        f"health every {config.cluster.health_interval}s "
                        f"({'simulated' if config.cluster.simulated_health else 'live'})\n"
                        f"timeout {config.cluster.command_timeout}s", True)
        theme.add_field(card, "Free/default limits",
                        f"{util.mb_to_text(config.limits.ram_mb)} RAM • "
                        f"{config.limits.vcpu} vCPU • {config.limits.disk_gb} GB\n"
                        f"{config.limits.max_servers_per_user} server(s)/user • "
                        f"{config.limits.max_servers_global} global\n"
                        f"{config.limits.ports} ports • "
                        f"{config.limits.lifetime_days or '∞'} day lifetime", True)
        if config.mode is HostingMode.INVITE:
            theme.add_field(card, "Invite plans",
                            "\n".join(f"• {plan.name} — 🎟️ {plan.cost} — {plan.specs}"
                                      for plan in config.invite_plans) or "none", False)
        elif config.mode is HostingMode.PAID:
            theme.add_field(card, "Paid plans",
                            "\n".join(f"• {plan.name} — {plan.price:,.2f} {plan.currency} — "
                                      f"{plan.specs}" for plan in config.paid_plans) or "none",
                            False)
        theme.add_field(card, "Nodes",
                        util.code_block(util.table(
                            [[node.name, node.host, node.spec.types_label, node.driver,
                              node.group, node.region or "-", node.max_servers or "∞"]
                             for node in services.cluster.nodes],
                            ["NAME", "HOST", "TYPES", "DRV", "GROUP", "REGION", "MAX"]),
                            limit=900) if config.nodes else "no nodes configured", False)
        theme.add_field(card, "Security",
                        f"secret backend `{services.secrets.backend}`\n"
                        f"database `{config.database_path.name}`\n"
                        f"owner `{config.owner_id or 'unset'}`\n"
                        f"staff role `{config.staff_role_id or 'unset'}`\n"
                        f"{len(config.admin_ids)} admin id(s)", True)
        theme.add_field(card, "Web console",
                        ("✅ enabled on "
                         f"`{config.web_console_host}:{config.web_console_port}`"
                         if config.web_console_enabled else "❌ disabled") +
                        (f"\n-# {config.web_console_public_base}" if config.web_console_public_base
                         else ""), True)
        limiter = services.limiter.stats()
        theme.add_field(card, "Rate limiter",
                        f"{limiter['buckets']} bucket(s) • {limiter['lockouts']} lockout(s) • "
                        f"{limiter['blocked_events']} blocked", True)
        await self.say(ctx, card, ephemeral=True)

    @commands.command(name="reload", aliases=["reloadconfig", "reloadenv"],
                      help="Reload .env without restarting the bot.")
    @staff()
    @throttle()
    async def reload(self, ctx: commands.Context) -> None:
        from ..config import ConfigError, load_config

        spinner = await self.busy(ctx, "Re-reading .env…")
        try:
            fresh = await util.run_blocking(load_config, None, require_token=False)
        except ConfigError as exc:
            await self.done(spinner, theme.error(
                "Configuration is invalid", str(exc), theme=self.theme))
            return
        before = len(self.config.nodes)
        self.services.reload_config(fresh)
        self.bot.theme = theme.Theme(fresh)
        with contextlib.suppress(Exception):
            self.bot.help_registry = self.bot.build_help_registry(fresh)
        self.services.audit.record("config.reload", ctx.author,
                                   detail=f"{before} → {len(fresh.nodes)} nodes")
        card = theme.success(
            "Configuration reloaded",
            f"`{fresh.branding.name}` • {fresh.mode.emoji} {fresh.mode.label} • "
            f"{len(fresh.nodes)} node(s)",
            theme=self.theme,
        )
        theme.add_field(card, "Nodes",
                        util.human_list([util.inline(node.name) for node in fresh.nodes])
                        or "none", False)
        theme.add_field(card, "Kept",
                        "Node statuses, live panels and the database are untouched.", False)
        theme.add_field(card, "Note",
                        "`DISCORD_TOKEN` is only read at startup — changing it needs a restart.",
                        False)
        await self.done(spinner, card)

    @commands.command(name="backup", aliases=["backupdb", "dbbackup"],
                      help="Back up the database file.")
    @staff()
    @throttle()
    async def backup(self, ctx: commands.Context) -> None:
        spinner = await self.busy(ctx, "Backing up the database…")
        path = await util.run_blocking(self.services.repo.db.backup)
        if path is None:
            await self.done(spinner, theme.error("Backup failed",
                                                 "See the bot log for the reason.",
                                                 theme=self.theme))
            return
        removed = await util.run_blocking(self.services.repo.db.prune_backups, 5)
        size = path.stat().st_size if path.exists() else 0
        self.services.audit.record("backup", ctx.author, detail=str(path.name))
        card = theme.success(
            "Database backed up",
            f"`{path.name}` • {util.format_bytes(size)}\n\n"
            f"-# {removed} older backup(s) pruned; the newest 5 are kept.",
            theme=self.theme,
        )
        theme.add_field(card, "Location", util.code_block(str(path.parent), limit=400), False)
        if ctx.guild is None or self.is_staff(ctx):
            with contextlib.suppress(discord.HTTPException, Exception):
                await ctx.author.send(file=discord.File(str(path), filename=path.name))
                theme.add_field(card, "Copy", "A copy was sent to you by DM.", False)
        await self.done(spinner, card)

    @commands.command(name="broadcast", help="DM every member who owns a server.")
    @staff()
    @throttle()
    async def broadcast(self, ctx: commands.Context, *, message: str = "") -> None:
        message = util.strip_control(message).strip()
        if len(message) < 8:
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}broadcast <message>`\n\n"
                            f"The message is DM'd to every member who owns a server. "
                            f"Minimum 8 characters, mentions are defused.")
            return
        from ..views.base import confirm_action

        owners = await util.run_blocking(self.services.repo.db.all,
                                         "SELECT DISTINCT user_id FROM servers")
        confirmed = await confirm_action(
            ctx.interaction or _ContextInteraction(ctx), self.services,
            title=f"DM {len(owners)} member(s)?",
            detail=f"They will receive:\n\n{util.code_block(message, limit=800)}",
            confirm_label="Send broadcast", emoji="📣",
        )
        if not confirmed:
            return
        spinner = await self.busy(ctx, f"Sending to {len(owners)} member(s)…")
        card = theme.embed(
            f"📣 {self.config.branding.name}",
            message,
            "brand", theme=self.theme,
        )
        card.add_field(name="—", value=f"-# sent by {ctx.author.display_name} • "
                                       f"{self.config.branding.credit}", inline=False)
        sent = failed = 0
        for row in owners:
            user = self.bot.get_user(int(row["user_id"]))
            if user is None:
                with contextlib.suppress(discord.HTTPException, Exception):
                    user = await self.bot.fetch_user(int(row["user_id"]))
            if user is None:
                failed += 1
                continue
            try:
                await user.send(embed=card)
                sent += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1
            await util.run_blocking(lambda: None)  # yield to the loop
        self.services.audit.record("broadcast", ctx.author, detail=f"sent={sent} failed={failed}")
        await self.done(spinner, theme.success(
            "Broadcast sent", f"✅ {sent} delivered • ⛔ {failed} could not be reached "
                              f"(closed DMs).", theme=self.theme))

    @commands.command(name="addnode", aliases=["newnode", "node-add"],
                      help="Print the .env line for a new node.")
    @staff()
    @throttle()
    async def addnode(self, ctx: commands.Context, name: str = "", host: str = "",
                      *, extra: str = "") -> None:
        """``!addnode node3 100.64.0.13`` — prints the line to add to .env."""
        if not name or not host:
            await self.fail(
                ctx, "Usage",
                f"`{self.prefix}addnode <name> <tailscale-ip> [types] [driver] [max]`\n\n"
                f"Example: `{self.prefix}addnode node3 100.64.0.13 lxc+kvm ssh 40`\n\n"
                f"-# Nodes live in `.env`, so this command prints the line to add. "
                f"Adding a machine never needs a code change.",
            )
            return
        name = name.strip().lower()
        host = host.strip()
        parts = extra.split()
        types = parts[0] if parts else "lxc+kvm"
        driver = parts[1] if len(parts) > 1 else self.config.cluster.default_driver
        maximum = parts[2] if len(parts) > 2 else "0"
        try:
            spec = NodeSpec(name=name, host=host, driver=driver,
                            types=tuple(Virtualisation(part) for part in
                                        types.replace("+", ",").split(",") if part),
                            max_servers=int(maximum))
        except Exception as exc:
            await self.fail(ctx, "Invalid node", str(exc))
            return
        if self.services.cluster.get(name):
            await self.fail(ctx, "Already configured",
                            f"`{name}` is already in NODES.")
            return
        entry = f"{name}:{host}:22:{driver}:default:{types}:{maximum}"
        card = theme.success(
            f"Add `{name}` to your cluster",
            "Nodes are declared in `.env`. Add this entry to the `NODES` line, then "
            f"run `{self.prefix}reload`.",
            theme=self.theme,
        )
        card.add_field(name="NODES entry", value=util.code_block(entry), inline=False)
        card.add_field(name="Full line", value=util.code_block(
            "NODES=" + ", ".join(
                [f"{node.name}:{node.host}:{node.spec.port}:{node.driver}:{node.group}:"
                 f"{'+'.join(t.value for t in node.types)}:{node.max_servers}"
                 for node in self.services.cluster.nodes] + [entry]), limit=900), inline=False)
        if driver == "agent":
            card.add_field(name="Also set", value=util.code_block(
                f"NODE_{name.upper().replace('-', '_')}_API_KEY=<key from the agent>"),
                inline=False)
        card.add_field(
            name="On the node",
            value=util.code_block(
                "# 1. install tailscale and join the tailnet\n"
                "curl -fsSL https://tailscale.com/install.sh | sh\n"
                "sudo tailscale up\n"
                "tailscale ip -4          # this is the host you put in NODES\n\n"
                "# 2. the tooling for the types this node offers\n"
                "sudo apt install -y lxd incus   # LXC\n"
                "sudo apt install -y qemu-kvm libvirt-daemon-system virtinst   # KVM\n\n"
                "# 3. let the bot in (ssh driver only)\n"
                "sudo mkdir -p /root/.ssh && sudo chmod 700 /root/.ssh\n"
                "echo '<bot public key>' | sudo tee -a /root/.ssh/authorized_keys\n",
                limit=1000),
            inline=False,
        )
        transport = ("yes" if spec.is_tailscale
                     else "no — prefer the Tailscale IP of that node")
        theme.add_field(card, "Detected",
                        f"🔒 Tailscale address: {transport}\n"
                        f"types: {spec.types_label} • driver: `{spec.driver}`", False)
        self.services.audit.record("node.add.request", ctx.author, target=name,
                                   detail=entry)
        await self.say(ctx, card)

    # ── slash mirrors ────────────────────────────────────────────────────────
    @discord.app_commands.command(name="cluster", description="Cluster panel: nodes, load, capacity.")
    async def slash_cluster(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.cluster.callback(self, ctx)

    @discord.app_commands.command(name="graph", description="Usage history chart.")
    @discord.app_commands.describe(target="A server or node name (blank = whole cluster)")
    async def slash_graph(self, interaction: discord.Interaction, target: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.graph.callback(self, ctx, target=target)


class _ContextInteraction:
    """Prefix-command adapter for interaction-only helpers."""

    def __init__(self, ctx: commands.Context) -> None:
        self.ctx = ctx
        self.user = ctx.author
        self.guild = ctx.guild
        self.channel = ctx.channel
        self.id = 0
        self.response = _Response()
        self.data: Dict[str, Any] = {}
        self.followup = _Followup(ctx)


class _Response:
    def is_done(self) -> bool:
        return False

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def defer(self, *args: Any, **kwargs: Any) -> None:
        return None


class _Followup:
    def __init__(self, ctx: commands.Context) -> None:
        self.ctx = ctx

    async def send(self, content: Optional[str] = None, *, embed: Optional[discord.Embed] = None,
                   view: Optional[discord.ui.View] = None, ephemeral: bool = False,
                   **kwargs: Any) -> discord.Message:
        return await self.ctx.send(content=content, embed=embed, view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SystemCog(bot))
