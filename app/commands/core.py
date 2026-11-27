"""
Core commands
=============

The handful of commands a member actually types.  Everything else is a button:
these open the panels that do the work.

``help`` ``about`` ``ping`` ``status`` ``myvps`` ``manage`` ``dashboard``
``specs`` ``dashboard`` ``mydash`` ``deploy``

``deploy`` lives here rather than in the server cog because it is the front
door of the whole bot — it opens the wizard and nothing else.
"""

from __future__ import annotations

import contextlib
import logging
import platform
import time
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from .. import theme, util
from ..config import HostingMode, Virtualisation
from ..models import os_label
from ..security import PermissionDenied
from ..views.base import respond
from ..views.cluster_views import StatusBoard
from ..views.dashboard import DashboardPanel
from ..views.deploy import DeployView
from ..views.help import HelpView, entry_card
from ..views.manage import LiveServerPanel, ManageView
from .base import HostingCog, kind_from_text, throttle

LOGGER = logging.getLogger("commands.core")


class CoreCog(HostingCog):
    """Front door: help, identity, status, server list and the deploy wizard."""

    # ── help ─────────────────────────────────────────────────────────────────
    @commands.command(name="help", aliases=["h", "commands", "cmds"],
                      help="Browse every command by category.")
    @throttle()
    async def help_command(self, ctx: commands.Context, *, topic: str = "") -> None:
        """``!help`` opens the browser; ``!help <command|word>`` jumps straight there."""
        registry = self.bot.help_registry
        topic = topic.strip()
        if topic:
            entry = registry.get(topic.lower().lstrip(self.prefix))
            if entry is None:
                results = registry.search(topic, mode=self.config.mode,
                                          staff=self.is_staff(ctx),
                                          owner=self.services.guard.is_owner(ctx.author))
                if results:
                    entry = results[0]
            if entry is not None and (not entry.staff_only or self.is_staff(ctx)):
                await self.say(ctx, entry_card(entry, theme_=self.theme, prefix=self.prefix))
                return
            if topic.lower() in ("user", "vps", "ports", "system", "admin", "management",
                                 "port forwarding", "forwarding"):
                category = {"management": "vps", "port forwarding": "ports",
                            "forwarding": "ports", "user": "user", "vps": "vps",
                            "ports": "ports", "system": "system", "admin": "admin"}[topic.lower()]
                view = HelpView(self.services, ctx.author.id, category=category,
                                registry=registry)
                await self.panel(ctx, view)
                return
            await self.fail(
                ctx, "Nothing matched",
                f"No command or keyword matches `{topic}`.\n\n"
                f"Try `{self.prefix}help` and use the search button, or one of the "
                f"categories: user, vps, ports, system, admin.",
            )
            return
        view = HelpView(self.services, ctx.author.id, registry=registry)
        await self.panel(ctx, view)

    @commands.command(name="about", aliases=["info", "hosting", "botinfo"],
                      help="What this hosting is and who runs it.")
    @throttle()
    async def about(self, ctx: commands.Context) -> None:
        services = self.services
        branding = self.config.branding
        counts = await util.run_blocking(services.repo.counts)
        guilds = len(self.bot.guilds)
        members = sum(guild.member_count or 0 for guild in self.bot.guilds)

        card = theme.embed(
            f"🏢 {branding.name}",
            f"{branding.tagline}\n\n"
            f"{theme.banner(self.theme)}",
            "brand", theme=self.theme,
        )
        theme.add_field(card, "Operating mode",
                        f"{self.config.mode.emoji} **{self.config.mode.label}**\n"
                        f"-# {self.config.mode.value} mode, set in `.env`", True)
        theme.add_field(card, "Cluster",
                        f"🖧 **{len(services.cluster)}** node(s)\n"
                        f"-# {services.cluster.health_line()}", True)
        theme.add_field(card, "Servers",
                        f"📦 **{counts.get('servers', 0)}** total\n"
                        f"-# 🟢 {counts.get('running', 0)} running • "
                        f"🟡 {counts.get('suspended', 0)} suspended", True)
        theme.add_field(card, "Virtualisation",
                        " • ".join(f"{theme.type_icon(k)} {k.value.upper()}"
                                  for k in self.config.limits.allowed_types) or "LXC", True)
        theme.add_field(card, "Reach",
                        f"👥 {members} member(s) across {guilds} server(s)", True)
        theme.add_field(card, "Transport",
                        f"🔒 Tailscale • {services.cluster.tailscale_coverage:.0f}% of nodes\n"
                        f"-# no public IPv4 required", True)
        theme.add_field(card, "Version",
                        f"`{branding.version}` on discord.py {discord.__version__}\n"
                        f"-# Python {platform.python_version()}", True)
        if branding.website or branding.support_url:
            links = []
            if branding.website:
                links.append(f"🌐 {branding.website}")
            if branding.support_url:
                links.append(f"💬 {branding.support_url}")
            theme.add_field(card, "Links", "\n".join(links), False)
        theme.add_field(card, "Run by",
                        f"👑 <@{self.config.owner_id}>" if self.config.owner_id else "the team",
                        True)
        theme.add_field(card, "Uptime", f"⏱️ {services.uptime()}", True)
        await self.say(ctx, card)

    @commands.command(name="ping", help="Latency of the bot, the gateway and the cluster.")
    @throttle()
    async def ping(self, ctx: commands.Context) -> None:
        started = time.monotonic()
        message = await self.say(ctx, theme.loading("Measuring latency", theme=self.theme))
        roundtrip = (time.monotonic() - started) * 1000
        gateway = getattr(self.bot, "latency", 0.0) * 1000
        cluster = self.services.cluster
        latencies = [node.latency_ms for node in cluster.nodes
                     if node.status.value != "offline" and node.latency_ms]
        node_avg = sum(latencies) / len(latencies) if latencies else 0.0

        card = theme.embed(
            "🏓 Latency",
            f"-# measured {util.utcnow():%H:%M:%S} UTC",
            "success" if max(roundtrip, gateway) < 400 else "warning",
            theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Message round-trip",
                        f"{theme.meter(min(1.0, roundtrip / 1000), width=8)} `{roundtrip:.0f} ms`",
                        True)
        theme.add_field(card, "Gateway",
                        f"{theme.meter(min(1.0, gateway / 1000), width=8)} `{gateway:.0f} ms`",
                        True)
        theme.add_field(card, "Nodes (avg)",
                        f"{theme.meter(min(1.0, node_avg / 250), width=8)} `{node_avg:.0f} ms`\n"
                        f"-# {cluster.online_count}/{len(cluster)} online", True)
        if cluster.last_pass_at:
            theme.add_field(card, "Last health pass",
                            f"{util.discord_timestamp(cluster.last_pass_at, 'R')} "
                            f"({cluster.pass_seconds * 1000:.0f} ms)", True)
        theme.add_field(card, "Verdict", _verdict(roundtrip, gateway, node_avg), False)
        await self.done(message, card)

    # ── status ───────────────────────────────────────────────────────────────
    @commands.command(name="status", aliases=["uptime", "clusterstatus"],
                      help="Live cluster status board.")
    @throttle()
    async def status(self, ctx: commands.Context) -> None:
        board = StatusBoard(self.services, ctx.author.id)
        await self.panel(ctx, board)
        with contextlib.suppress(Exception):
            await board.start()

    # ── my servers ───────────────────────────────────────────────────────────
    @commands.command(name="myvps", aliases=["servers", "list", "vpslist"],
                      help="List your servers.")
    @throttle()
    async def myvps(self, ctx: commands.Context) -> None:
        rows = await util.run_blocking(self.services.repo.servers_of, ctx.author.id)
        entitlement = self.entitlement(ctx)
        if not rows:
            card = theme.info(
                "You have no servers",
                f"Deploy one in about a minute with `{self.prefix}deploy` — or press the "
                f"button below.",
                theme=self.theme,
            )
            theme.add_field(card, "Your plan",
                            f"**{entitlement.plan.name}** • {entitlement.specs_line()}", False)
            theme.add_field(card, "What you get",
                            f"📦 {entitlement.max_servers} server slot(s) • "
                            f"🔌 {entitlement.ports} port forward(s) • "
                            f"{' + '.join(t.value.upper() for t in entitlement.allowed_types)}",
                            False)
            await self.say(ctx, card)
            return

        cluster = self.services.cluster
        card = theme.embed(
            f"📦 Your servers ({len(rows)})",
            f"-# Plan **{entitlement.plan.name}** • slots "
            f"`{entitlement.server_quota_line}` • ports `{entitlement.port_quota_line}`",
            "brand", theme=self.theme,
        )
        for index, row in enumerate(rows, start=1):
            node = cluster.get(row.get("node", ""))
            forwards = await util.run_blocking(self.services.repo.forwards_for, row["name"])
            card.add_field(
                name=f"{index}. {theme.pill(row.get('state'))} `{row['name']}`",
                value=util.non_empty(
                    f"{theme.type_label(row.get('type'))} • {os_label(row.get('os'))}\n"
                    f"-# {util.mb_to_text(row.get('ram_mb'))} • {row.get('vcpu')} vCPU • "
                    f"{row.get('disk_gb')} GB • node `{row.get('node')}`"
                    + (f" {node.pill.split()[0]}" if node else "")
                    + f"\n-# {theme.expiry_line(row.get('expires_at'))}"
                    + (f"\n-# 🔌 {len(forwards)} forward(s)" if forwards else ""),
                ),
                inline=False,
            )
        view = ManageView(self.services, ctx.author.id, rows)
        await self.say(ctx, card, view=view)
        if ctx.interaction is None:
            view.message = None

    @commands.command(name="manage", aliases=["panel", "control", "vps"],
                      help="Open the button panel for your servers.")
    @throttle()
    async def manage(self, ctx: commands.Context, *, name: str = "") -> None:
        rows = await util.run_blocking(self.services.repo.servers_of, ctx.author.id)
        index = 0
        if name:
            wanted = name.strip().lower()
            for position, row in enumerate(rows):
                if row["name"].lower() == wanted:
                    index = position
                    break
        view = ManageView(self.services, ctx.author.id, rows, index=index)
        await self.panel(ctx, view)

    @commands.command(name="dashboard", aliases=["dash", "board"],
                      help="The live cluster dashboard (nodes, load, your servers).")
    @throttle()
    async def dashboard(self, ctx: commands.Context, *, argument: str = "") -> None:
        """``!dashboard`` posts the live board here.

        ``!dashboard here`` (staff) makes this channel the permanent home of the
        dashboard: it is re-posted there after every restart and kept up to date
        every ``DASHBOARD_REFRESH`` seconds.
        """
        argument = argument.strip().lower()
        if argument in ("here", "install", "pin", "set", "channel"):
            if not self.is_staff(ctx):
                await self.fail(ctx, "🔒 Staff only",
                                "Only staff can choose the channel the live dashboard stays in.")
                return
            keeper = getattr(self.bot, "dashboard", None)
            if keeper is None:
                await self.fail(ctx, "Dashboard unavailable",
                                "The dashboard keeper did not start. Check the bot log.")
                return
            moved = await keeper.relocate(ctx.channel)
            if not moved:
                await self.fail(ctx, "Could not post",
                                "I cannot send messages in this channel "
                                "(missing Send Messages or Embed Links).")
                return
            await util.run_blocking(self.services.repo.set_setting, "dashboard.channel_id",
                                    str(ctx.channel.id))
            await self.ok(ctx, "Dashboard installed here",
                          f"This channel now holds the live dashboard.\n\n"
                          f"-# refreshes every {keeper.refresh}s • survives restarts • "
                          f"re-posts itself if deleted\n"
                          f"-# Set `DASHBOARD_CHANNEL_ID={ctx.channel.id}` in `.env` to make "
                          f"this permanent across configuration changes.")
            return

        panel = DashboardPanel(self.services, self.bot,
                               interval=float(self.config.dashboard_refresh))
        await self.panel(ctx, panel)
        with contextlib.suppress(Exception):
            await panel.start()

    @commands.command(name="mydash", aliases=["live", "mylive", "livedash"],
                      help="An auto-refreshing card of your own server.")
    @throttle()
    async def mydash(self, ctx: commands.Context) -> None:
        rows = await util.run_blocking(self.services.repo.servers_of, ctx.author.id)
        if not rows:
            await self.note(ctx, "Nothing to show",
                            f"You have no servers yet — run `{self.prefix}deploy`.")
            return
        if len(rows) == 1:
            panel = LiveServerPanel(self.services, ctx.author.id, rows[0])
            await self.panel(ctx, panel)
            with contextlib.suppress(Exception):
                await panel.start()
            return
        view = ManageView(self.services, ctx.author.id, rows)
        await self.panel(ctx, view)

    @commands.command(name="specs", aliases=["limits", "quota", "plan"],
                      help="What your plan allows.")
    @throttle()
    async def specs(self, ctx: commands.Context) -> None:
        entitlement = self.entitlement(ctx)
        config = self.config
        card = theme.embed(
            f"📏 Your entitlements • {entitlement.plan.name}",
            f"-# {config.mode.emoji} {config.mode.label} mode",
            "vault", theme=self.theme,
        )
        theme.add_field(card, "Servers",
                        f"{theme.quota(entitlement.used_servers, entitlement.max_servers, noun='slot')}",
                        True)
        theme.add_field(card, "Port forwards",
                        theme.quota(entitlement.used_ports, entitlement.ports), True)
        theme.add_field(card, "Per server",
                        f"💾 {util.mb_to_text(entitlement.ram_mb)} RAM\n"
                        f"⚙️ {entitlement.vcpu} vCPU\n"
                        f"🗄️ {entitlement.disk_gb} GB disk", True)
        theme.add_field(card, "Types",
                        " • ".join(f"{theme.type_icon(t)} {t.value.upper()}"
                                  for t in entitlement.allowed_types), True)
        theme.add_field(card, "Lifetime",
                        f"{entitlement.lifetime_days} day(s)" if entitlement.lifetime_days
                        else "no expiration", True)
        theme.add_field(card, "Renewal",
                        f"+{config.limits.renew_days} day(s), opens "
                        f"{config.limits.renew_window_days} day(s) before expiry", True)

        premium = entitlement.missing([flag for flag, _ in theme_premium_features()])
        if premium:
            theme.add_field(card, "🔒 Locked on your plan",
                            util.human_list([_FEATURE_LABELS.get(flag, flag) for flag in premium],
                                            limit=8), False)
        unlocked = [flag for flag, _ in theme_premium_features() if entitlement.allows(flag)]
        if unlocked:
            theme.add_field(card, "✨ Unlocked",
                            util.human_list([_FEATURE_LABELS.get(flag, flag)
                                             for flag in unlocked], limit=8), False)
        if entitlement.expires_at:
            theme.add_field(card, "Plan expires", theme.expiry_line(entitlement.expires_at),
                            False)
        if config.mode is HostingMode.INVITE:
            balance = await util.run_blocking(self.services.invites.balance, ctx.author.id)
            theme.add_field(card, "🎟️ Invites", balance.summary(), False)
        view = ManageView(self.services, ctx.author.id,
                          await util.run_blocking(self.services.repo.servers_of, ctx.author.id))
        await self.say(ctx, card, view=None)
        del view

    # ── deploy ───────────────────────────────────────────────────────────────
    @commands.command(name="deploy", aliases=["new", "newvps", "createvps"],
                      help="Open the deploy panel and build a new server.")
    @throttle("provision")
    async def deploy(self, ctx: commands.Context, *, arguments: str = "") -> None:
        """``!deploy``, ``!deploy kvm``, ``!deploy kvm debian:12 node2``."""
        parts = arguments.split()
        kind = kind_from_text(parts[0]) if parts else Virtualisation.LXC
        os_key = ""
        node = ""
        for part in parts[1:]:
            lowered = part.lower()
            if ":" in lowered or lowered in ("ubuntu", "debian", "alpine", "fedora",
                                             "almalinux", "rockylinux", "archlinux",
                                             "opensuse"):
                os_key = lowered
            else:
                node = lowered
        entitlement = self.entitlement(ctx)
        if not entitlement.allows_type(kind):
            await self.fail(
                ctx, "Plan limit",
                f"Your **{entitlement.plan.name}** plan covers "
                f"{', '.join(t.value.upper() for t in entitlement.allowed_types)} servers. "
                f"Run `{self.prefix}specs` to see the details.",
            )
            return
        try:
            self.services.guard.can_create(ctx.author, kind=kind.value)
        except PermissionDenied as exc:
            await self.fail(ctx, exc.title, exc.message)
            return
        view = DeployView(self.services, ctx.author.id, kind=kind, os_key=os_key, node=node)
        await self.panel(ctx, view)

    # ── slash mirrors ────────────────────────────────────────────────────────
    @discord.app_commands.command(name="help", description="Browse every command by category.")
    @discord.app_commands.describe(topic="A command name or keyword to search for")
    async def slash_help(self, interaction: discord.Interaction, topic: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.help_command.callback(self, ctx, topic=topic)

    @discord.app_commands.command(name="manage", description="Open the button panel for your servers.")
    @discord.app_commands.describe(name="The server to open (blank for the first one)")
    async def slash_manage(self, interaction: discord.Interaction, name: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.manage.callback(self, ctx, name=name)

    @discord.app_commands.command(name="myvps", description="List your servers.")
    async def slash_myvps(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.myvps.callback(self, ctx)

    @discord.app_commands.command(name="status", description="Live cluster status board.")
    async def slash_status(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.status.callback(self, ctx)

    @discord.app_commands.command(name="deploy", description="Open the deploy panel.")
    @discord.app_commands.describe(
        type="LXC container or KVM virtual machine",
        os="Operating system image (e.g. ubuntu:24.04)",
        node="A specific node name (blank = automatic)",
    )
    @discord.app_commands.choices(type=[
        discord.app_commands.Choice(name="📦 LXC container", value="lxc"),
        discord.app_commands.Choice(name="🖥️ KVM virtual machine", value="kvm"),
    ])
    async def slash_deploy(self, interaction: discord.Interaction, type: str = "lxc",
                           os: str = "", node: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        arguments = " ".join(part for part in (type, os, node) if part)
        await self.deploy.callback(self, ctx, arguments=arguments)

    @discord.app_commands.command(name="specs", description="What your plan allows.")
    async def slash_specs(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.specs.callback(self, ctx)

    @discord.app_commands.command(name="about", description="About this hosting.")
    async def slash_about(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.about.callback(self, ctx)

    @discord.app_commands.command(name="ping", description="Latency of the bot and the cluster.")
    async def slash_ping(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.ping.callback(self, ctx)


def _verdict(roundtrip: float, gateway: float, nodes: float) -> str:
    worst = max(roundtrip, gateway)
    if worst < 200 and nodes < 80:
        return "🟢 Everything is responsive."
    if worst < 500:
        return "🟡 A little slow, but healthy."
    return "🟠 High latency — if a node is offline, check `!status`."


def theme_premium_features() -> List[tuple]:
    from ..entitlement import PREMIUM_FEATURES

    return list(PREMIUM_FEATURES)


_FEATURE_LABELS: Dict[str, str] = {
    "web_console": "Browser terminal",
    "live_graphs": "Live graphs",
    "snapshots": "Snapshots",
    "backups": "Backups",
    "ssh_keys": "SSH keys",
    "resize": "Resize",
    "migrate": "Migrate",
    "port_range": "Port ranges",
    "bulk_actions": "Bulk actions",
    "priority_support": "Priority support",
    "ipv6": "IPv6",
    "nested_virt": "Nested virtualisation",
    "custom_hostname": "Custom hostname",
    "suspend_instead_of_delete": "Suspend instead of delete",
}


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(CoreCog(bot))
