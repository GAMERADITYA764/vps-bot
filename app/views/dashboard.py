"""
Live dashboard
==============

The one place where the whole hosting is visible and drivable.

Two pieces live here:

:class:`DashboardPanel`
    A **public**, auto-refreshing embed intended for a dedicated Discord channel
    (``DASHBOARD_CHANNEL_ID``).  It shows every node's live status pill, latency,
    CPU/RAM/disk heat bars, capacity, the server totals, cluster trend and the
    bot's own health — and it re-renders itself every ``DASHBOARD_REFRESH``
    seconds, so the channel is a real status page rather than a screenshot.

:class:`ServerPickerView`
    The panel is public, so it cannot know whose servers to act on.  Every
    management button therefore opens a short-lived **ephemeral** picker listing
    only the clicking member's own servers; picking one runs
    :func:`run_action`, which performs the action and answers ephemerally.  The
    public dashboard stays clean, and nobody can touch anybody else's server.

Actions reachable with buttons (no command needed):
    ``start`` ``stop`` ``restart`` ``stats`` ``live`` ``console`` ``exec`` ``ssh``
    ``webssh`` ``password`` ``ports`` ``manage`` ``rebuild`` ``delete``
Staff additions: ``nodes`` ``node`` ``orphans`` ``staff``

Everything is purple/blue: the palette lives in :mod:`app.theme` and
``config.Branding``, so re-skinning is a single block of hex values.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Callable, Dict, List, Optional, Sequence

import discord

from .. import theme, util
from ..config import HostingMode, Virtualisation
from ..models import os_label
from ..security import PermissionDenied
from .base import (BaseView, LivePanel, ProgressPanel, confirm_action, defer, deny,
                   options_for, respond, safe_edit)

LOGGER = logging.getLogger("views.dashboard")

#: Action key → (emoji, label, needs a running server, staff only)
ACTIONS: Dict[str, Dict[str, Any]] = {
    "start": {"emoji": "▶️", "label": "Start", "running": False},
    "stop": {"emoji": "⏹️", "label": "Stop", "running": True},
    "restart": {"emoji": "🔄", "label": "Restart", "running": True},
    "stats": {"emoji": "📊", "label": "Stats", "running": False},
    "live": {"emoji": "📈", "label": "Live", "running": True, "feature": "live_graphs"},
    "console": {"emoji": "📟", "label": "Console", "running": False},
    "exec": {"emoji": "⌨️", "label": "Run", "running": True},
    "ssh": {"emoji": "🔐", "label": "SSH", "running": False},
    "webssh": {"emoji": "🌐", "label": "Web SSH", "running": False, "feature": "web_console"},
    "password": {"emoji": "🔑", "label": "Password", "running": False},
    "ports": {"emoji": "🔌", "label": "Ports", "running": False},
    "manage": {"emoji": "🎛️", "label": "Manage", "running": False},
    "rebuild": {"emoji": "♻️", "label": "Rebuild", "running": False},
    "delete": {"emoji": "🗑️", "label": "Delete", "running": False},
}

#: Which actions sit on which button row of the public panel.
POWER_ROW = ("start", "stop", "restart", "stats", "live")
ACCESS_ROW = ("ssh", "webssh", "console", "exec", "ports")
LIFE_ROW = ("manage", "password", "rebuild", "delete")


# ═════════════════════════════════════════════════════════════════════════════
# The public live panel
# ═════════════════════════════════════════════════════════════════════════════


class DashboardPanel(LivePanel):
    """The channel-resident dashboard.  Public, never times out, self-refreshing.

    ``author_id`` is ``None``: nobody owns it, so every member may press the
    buttons, and each press is permission-checked against *that* member's own
    servers before anything happens.
    """

    def __init__(self, services: Any, bot: Any = None, *, interval: float = 20.0) -> None:
        # timeout=None keeps a channel dashboard alive indefinitely; a public
        # board that disables itself after ten minutes would be worse than none.
        super().__init__(services, None, interval=interval, lock=False, timeout=None)
        self.disable_on_timeout = False
        self.bot = bot
        self.cluster = services.cluster
        self._frame = 0
        self._history: List[float] = []
        # A channel-resident dashboard is permanent: nobody should be able to
        # close it with a button.  Refresh stays, because it is harmless.
        with contextlib.suppress(Exception):
            self.remove_item(self.close_button)

    # ── render ───────────────────────────────────────────────────────────────
    async def render(self) -> discord.Embed:
        services = self.services
        config = self.config
        overview = await util.run_blocking(services.nodes.overview)
        self._frame = (self._frame + 1) % len(theme.FRAME_PULSE)
        pulse = theme.FRAME_PULSE[self._frame]

        online = int(overview.get("online", 0))
        total = int(overview.get("total_nodes", 0))
        state = ("🟢 All nodes online" if total and online == total else
                 "🟠 Degraded — at least one node is down" if online else
                 "🔴 Cluster offline" if total else "⚪ No nodes configured")

        card = theme.embed(
            f"{pulse} {config.dashboard_title}",
            f"**{state}**\n"
            f"-# {overview.get('health_line', self.cluster.health_line())}\n"
            f"-# {config.mode.emoji} {config.mode.label} mode • "
            f"{config.branding.name} v{config.branding.version}",
            "dashboard", theme=self.theme, thumbnail=False,
        )

        # ── nodes: one live card each ────────────────────────────────────────
        node_lines = self.cluster.status_lines(limit=10)
        theme.add_field(
            card, f"🖧 Nodes • {online}/{total} online",
            "\n".join(node_lines) if node_lines else
            "No nodes in `NODES` yet — add one in `.env` and run `!reload`.",
            False,
        )

        # ── servers ──────────────────────────────────────────────────────────
        servers = int(overview.get("servers", 0))
        running = int(overview.get("running", 0))
        suspended = int(overview.get("suspended", 0))
        stopped = max(0, servers - running - suspended)
        theme.add_field(card, "📦 Servers",
                        f"{theme.meter(running / servers if servers else 0.0)}\n"
                        f"-# 🟢 {running} running • 🔴 {stopped} stopped • "
                        f"🟡 {suspended} suspended", False)

        # ── cluster load ─────────────────────────────────────────────────────
        cpu = float(overview.get("average_cpu", 0) or 0)
        ram = float(overview.get("average_ram", 0) or 0)
        disk = float(overview.get("average_disk", 0) or 0)
        self._history.append(cpu)
        self._history = self._history[-24:]
        theme.add_field(card, "⚡ Cluster load",
                        f"CPU {util.heat_bar(cpu / 100, 8)} `{cpu:.0f}%`\n"
                        f"RAM {util.heat_bar(ram / 100, 8)} `{ram:.0f}%`\n"
                        f"DISK {util.heat_bar(disk / 100, 8)} `{disk:.0f}%`"
                        + (f"\n-# trend {util.sparkline(self._history)}"
                           if len(self._history) > 2 else ""), False)

        # ── network & transport ──────────────────────────────────────────────
        coverage = float(overview.get("tailscale_coverage", 0) or 0)
        theme.add_field(card, "🔒 Transport",
                        f"Tailscale {theme.meter(coverage / 100)}\n"
                        f"-# {int(overview.get('forwards', 0))} port forward(s) • "
                        f"{'no public IPv4 needed' if coverage >= 100 else 'some nodes are on LAN'}",
                        True)

        # ── bot health ───────────────────────────────────────────────────────
        uptime = util.format_duration((util.utcnow() - services.started_at).total_seconds())
        gateway = (f"{self.bot.latency * 1000:.0f} ms"
                   if self.bot is not None and getattr(self.bot, "latency", float("nan"))
                   == self.bot.latency else "—")
        theme.add_field(card, "🤖 Bot",
                        f"up `{uptime}`\n-# gateway `{gateway}` • "
                        f"{int(overview.get('checks_run', 0))} health pass(es)\n"
                        f"-# members tracked `{int(overview.get('users', 0))}`", True)

        if overview.get("simulated"):
            theme.add_field(card, "🧪 Simulation",
                            "Health checks are **simulated** "
                            "(`SIMULATED_HEALTH_CHECK=true`), so node states move on their own "
                            "until real hardware is wired up.", False)

        last = overview.get("last_check")
        footer = (f"{self.theme.footer} • refreshes every {int(self.interval)}s"
                  + (f" • last pass {util.relative(last)}" if last else ""))
        if self.theme.icon:
            card.set_footer(text=util.truncate(footer, 2048), icon_url=self.theme.icon)
        else:
            card.set_footer(text=util.truncate(footer, 2048))
        return card

    # ── member buttons ───────────────────────────────────────────────────────
    @discord.ui.button(label="Deploy", style=discord.ButtonStyle.primary, emoji="🚀", row=0)
    async def deploy(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        from .deploy import DeployView

        view = DeployView(self.services, interaction.user.id)
        await view.start_from_interaction(interaction)

    @discord.ui.button(label="Servers", style=discord.ButtonStyle.secondary, emoji="📦", row=0)
    async def servers(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        rows = await util.run_blocking(self.services.repo.servers_of, interaction.user.id)
        if not rows:
            await deny(interaction,
                       "You do not have a server yet. Press **Deploy** to create one.",
                       title="Nothing to manage")
            return
        from .manage import ManageView

        view = ManageView(self.services, interaction.user.id, rows)
        await view.start_from_interaction(interaction)

    @discord.ui.button(label="Nodes", style=discord.ButtonStyle.secondary, emoji="🖧", row=0)
    async def nodes(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        from .cluster_views import ClusterPanel

        if self.services.guard.is_staff(interaction.user):
            view = ClusterPanel(self.services, interaction.user.id)
            await view.start_from_interaction(interaction)
            return
        # Members get the read-only board instead of the staff drill-down.
        from .cluster_views import StatusBoard

        board = StatusBoard(self.services, interaction.user.id)
        await board.start_from_interaction(interaction)

    @discord.ui.button(label="Plans", style=discord.ButtonStyle.secondary, emoji="💳", row=0)
    async def plans(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        mode = self.config.mode
        if mode is HostingMode.INVITE:
            from .plans import InviteCard

            view = InviteCard(self.services, interaction.user.id)
        elif mode is HostingMode.PAID:
            from .plans import PaidPlansView

            view = PaidPlansView(self.services, interaction.user.id)
        else:
            from .plans import FreeTierView

            view = FreeTierView(self.services, interaction.user.id)
        await view.start_from_interaction(interaction)

    @discord.ui.button(label="Help", style=discord.ButtonStyle.secondary, emoji="❓", row=0)
    async def help_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        from .help import HelpView

        registry = getattr(self.bot, "help_registry", None) if self.bot is not None else None
        view = HelpView(self.services, interaction.user.id, registry=registry)
        await view.start_from_interaction(interaction)

    # ── the three action rows ────────────────────────────────────────────────
    @discord.ui.button(label="Start", style=discord.ButtonStyle.success, emoji="▶️", row=1)
    async def start_action(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        await self._pick(interaction, "start")

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, emoji="⏹️", row=1)
    async def stop_action(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        await self._pick(interaction, "stop")

    @discord.ui.button(label="Restart", style=discord.ButtonStyle.primary, emoji="🔄", row=1)
    async def restart_action(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        await self._pick(interaction, "restart")

    @discord.ui.button(label="SSH", style=discord.ButtonStyle.secondary, emoji="🔐", row=1)
    async def ssh_action(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        await self._pick(interaction, "ssh")

    @discord.ui.button(label="Web SSH", style=discord.ButtonStyle.secondary, emoji="🌐", row=1)
    async def webssh_action(self, interaction: discord.Interaction,
                            button: discord.ui.Button) -> None:
        await self._pick(interaction, "webssh")

    @discord.ui.button(label="Stats", style=discord.ButtonStyle.secondary, emoji="📊", row=2)
    async def stats_action(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        await self._pick(interaction, "stats")

    @discord.ui.button(label="Console", style=discord.ButtonStyle.secondary, emoji="📟", row=2)
    async def console_action(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        await self._pick(interaction, "console")

    @discord.ui.button(label="Ports", style=discord.ButtonStyle.secondary, emoji="🔌", row=2)
    async def ports_action(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        await self._pick(interaction, "ports")

    @discord.ui.button(label="Manage", style=discord.ButtonStyle.primary, emoji="🎛️", row=2)
    async def manage_action(self, interaction: discord.Interaction,
                            button: discord.ui.Button) -> None:
        await self._pick(interaction, "manage")

    @discord.ui.button(label="Rebuild", style=discord.ButtonStyle.secondary, emoji="♻️", row=2)
    async def rebuild_action(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        await self._pick(interaction, "rebuild")

    # ── staff row ────────────────────────────────────────────────────────────
    @discord.ui.button(label="Orphans", style=discord.ButtonStyle.secondary, emoji="🧹", row=3)
    async def orphans_action(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Only staff can scan for orphaned instances.",
                       title="🔒 Staff only")
            return
        await defer(interaction, ephemeral=True)
        found = await self.services.nodes.orphans()
        from .cluster_views import OrphanPanel

        if not found:
            await respond(interaction, embed=theme.success(
                "No orphans", "Every instance on every online node is tracked.",
                theme=self.theme), ephemeral=True)
            return
        view = OrphanPanel(self.services, interaction.user.id, found)
        card = await view.render()
        view.message = await respond(interaction, embed=card, view=view, ephemeral=True)

    @discord.ui.button(label="Staff", style=discord.ButtonStyle.danger, emoji="🛡️", row=3)
    async def staff_action(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "This button is for the hosting staff.",
                       title="🔒 Staff only")
            return
        from .cluster_views import ClusterPanel

        view = ClusterPanel(self.services, interaction.user.id)
        await view.start_from_interaction(interaction)

    # ── shared plumbing ──────────────────────────────────────────────────────
    async def _pick(self, interaction: discord.Interaction, action: str) -> None:
        """Open the ephemeral server picker for ``action``."""
        if not await self.guard_interaction(interaction):
            return
        rows = await util.run_blocking(self.services.repo.servers_of, interaction.user.id)
        if not rows:
            await deny(interaction,
                       "You do not have a server yet. Press **Deploy** on the dashboard to "
                       "create one — it takes about a minute.",
                       title="Nothing to manage")
            return
        spec = ACTIONS[action]
        entitlement = self.services.entitlements.for_user(
            interaction.user.id, username=interaction.user.display_name)
        flag = str(spec.get("feature") or "")
        if flag and not entitlement.allows(flag):
            await deny(interaction,
                       f"**{spec['label']}** is not included in your "
                       f"**{entitlement.plan.name}** plan.",
                       title="Plan upgrade needed")
            return
        if len(rows) == 1:
            # Only one server: run it immediately, no picker needed.
            await run_action(self, interaction, action, dict(rows[0]))
            return
        picker = ServerPickerView(self.services, interaction.user.id, rows, action=action,
                                  title=f"{spec['emoji']} {spec['label']} — pick a server")
        await picker.start_from_interaction(interaction)


# ═════════════════════════════════════════════════════════════════════════════
# Per-member picker
# ═════════════════════════════════════════════════════════════════════════════


class ServerPickerView(BaseView):
    """Ephemeral dropdown listing *your* servers, then runs the chosen action."""

    def __init__(self, services: Any, author_id: int, rows: Sequence[Dict[str, Any]], *,
                 action: str, title: str = "Pick a server", timeout: int = 180) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.rows = [dict(row) for row in rows]
        self.action = action
        self.title = title
        spec = ACTIONS.get(action, {})
        self.select.placeholder = util.truncate(title, 98)
        self.select.emoji = spec.get("emoji")
        self.select.options = options_for([
            (str(row["name"]),
             f"{row['name']}",
             f"{str(row.get('type', 'lxc')).upper()} • {row.get('node', '?')} • "
             f"{util.mb_to_text(row.get('ram_mb', 0))} RAM")
            for row in self.rows
        ])

    async def render(self) -> discord.Embed:
        spec = ACTIONS.get(self.action, {})
        lines = [theme.server_card(row, index=index + 1, compact=True)
                 for index, row in enumerate(self.rows[:12])]
        return theme.embed(
            f"{spec.get('emoji', '🎛️')} {spec.get('label', self.action).title()}",
            "Choose which server this should happen to.\n\n" + "\n".join(lines),
            "brand", theme=self.theme, thumbnail=False,
        )

    @discord.ui.select(placeholder="Pick a server", min_values=1, max_values=1, row=0)
    async def select(self, interaction: discord.Interaction,
                     select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        name = str(select.values[0])
        row = next((item for item in self.rows if str(item["name"]) == name), None)
        if row is None:
            await deny(interaction, "That server is not in the list any more.",
                       title="Try again")
            return
        await run_action(self, interaction, self.action, row)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="↩️", row=1)
    async def cancel(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


# ═════════════════════════════════════════════════════════════════════════════
# Action dispatcher
# ═════════════════════════════════════════════════════════════════════════════


async def run_action(view: BaseView, interaction: discord.Interaction, action: str,
                     row: Dict[str, Any]) -> None:
    """Perform one dashboard action on one server and answer ephemerally.

    Every branch re-checks ownership through :class:`~app.security.Guard`, so a
    stale picker cannot be used to touch a server that was transferred or
    deleted in the meantime.
    """
    services = view.services
    theme_ = view.theme
    name = str(row["name"])
    spec = ACTIONS.get(action, {"label": action.title(), "emoji": "🎛️"})

    try:
        context = await util.run_blocking(services.guard.context, name)
        if context is None:
            await deny(interaction, f"`{name}` no longer exists.", title="Not found")
            return
        services.guard.can_control(interaction.user, context,
                                   destructive=action in ("delete", "rebuild"),
                                   feature=str(spec.get("feature") or ""))
    except PermissionDenied as exc:
        await deny(interaction, exc.message, title=exc.title)
        return
    row = dict(context.row)

    # ── power ────────────────────────────────────────────────────────────────
    if action in ("start", "stop", "restart"):
        await defer(interaction, ephemeral=True)
        panel = ProgressPanel(services, interaction, f"{spec['label']} `{name}`",
                              [f"{spec['label']} the server", "Wait for the node",
                               "Confirm the new state"], ephemeral=True)
        await panel.start()
        result = await services.servers.power(row, action, actor=interaction.user)
        card = (theme.success(f"{spec['emoji']} `{name}` {result.message or action + 'ed'}",
                              f"-# node `{row.get('node')}` • "
                              f"{os_label(row.get('os'))}", theme=theme_)
                if result.ok else
                theme.error(f"Could not {action}", result.detail, theme=theme_))
        await panel.finish(embed=card)
        return

    # ── statistics ───────────────────────────────────────────────────────────
    if action == "stats":
        await defer(interaction, ephemeral=True)
        info = await services.servers.info(row)
        node = services.cluster.get(row.get("node") or "")
        forwards = await util.run_blocking(services.repo.forwards_for, name)
        card = theme.embed(f"📊 `{name}`", f"{theme.pill(info.state)} • "
                           f"{theme.type_label(row.get('type'))} • {os_label(row.get('os'))}",
                           "info", theme=theme_, thumbnail=False)
        card.add_field(name="CPU", value=theme.meter(info.cpu / 100), inline=False)
        card.add_field(name="Memory", value=f"{theme.meter(info.ram_percent)}\n-# "
                                            f"{util.mb_to_text(info.ram_used_mb)} of "
                                            f"{util.mb_to_text(info.ram_total_mb)}", inline=False)
        card.add_field(name="Disk", value=f"{theme.meter(info.disk_percent)}\n-# "
                                          f"{info.disk_used_gb:.1f} GB of "
                                          f"{info.disk_total_gb:.0f} GB", inline=False)
        theme.add_field(card, "Network", f"⬇️ {util.format_bytes(info.net_in)}/s\n"
                                         f"⬆️ {util.format_bytes(info.net_out)}/s", True)
        theme.add_field(card, "Uptime", util.format_duration(info.uptime_seconds), True)
        theme.add_field(card, "Address", util.inline(info.ipv4 or row.get("ipv4") or "—"), True)
        theme.add_field(card, "Node", f"{node.pill if node else '—'} `{row.get('node')}`", True)
        if forwards:
            host = node.host if node else str(row.get("node"))
            theme.add_field(card, f"🔌 Forwards ({len(forwards)})",
                            "\n".join(f"`{host}:{item['host_port']}` → "
                                      f"`{item['guest_port']}` ({item['protocol']})"
                                      for item in forwards[:6]), False)
        await respond(interaction, embed=card, ephemeral=True)
        return

    if action == "live":
        from .manage import LiveServerPanel

        live = LiveServerPanel(services, interaction.user.id, row)
        await live.start_from_interaction(interaction)
        with contextlib.suppress(Exception):
            await live.start()
        return

    if action == "console":
        await defer(interaction, ephemeral=True)
        result = await services.servers.console(row)
        await respond(interaction, embed=theme.embed(
            f"📟 `{name}` • console",
            util.code_block(result.stdout or result.detail, limit=1400),
            "dark", theme=theme_, thumbnail=False), ephemeral=True)
        return

    if action == "exec":
        from .manage import ExecModal, ManageView

        manage = ManageView(services, interaction.user.id, [row])
        await interaction.response.send_modal(ExecModal(manage))
        return

    # ── access ───────────────────────────────────────────────────────────────
    if action == "ssh":
        from .deploy import _send_credentials

        await defer(interaction, ephemeral=True)
        credentials = services.servers._credentials(row)
        sent = await _send_credentials(services, interaction.user, row, credentials,
                                       subject="Your server credentials")
        node = services.cluster.get(row.get("node") or "")
        card = theme.embed(f"🔐 SSH • `{name}`", "\n".join(credentials.as_lines()),
                           "vault", theme=theme_, thumbnail=False)
        if sent:
            card = theme.success(f"🔐 Credentials sent • `{name}`",
                                 "Your login details are in your DMs.\n\n"
                                 f"-# `{credentials.ssh_command}`", theme=theme_)
        theme.add_field(card, "Node", f"`{node.host if node else row.get('node')}`", True)
        theme.add_field(card, "Port", util.inline(row.get("ssh_port") or 22), True)
        await respond(interaction, embed=card, ephemeral=True)
        return

    if action == "webssh":
        await defer(interaction, ephemeral=True)
        web = getattr(services, "web_console", None)
        if web is None or not web.enabled:
            await respond(interaction, embed=theme.error(
                "Console disabled",
                "The browser terminal is switched off. Set `WEB_CONSOLE_ENABLED=true` "
                "in `.env` and restart the bot.", theme=theme_), ephemeral=True)
            return
        link = await web.issue(row, user_id=interaction.user.id)
        if not link:
            await respond(interaction, embed=theme.error(
                "Console error", "Could not create a console link right now.",
                theme=theme_), ephemeral=True)
            return
        await respond(interaction, embed=theme.embed(
            f"🌐 Browser terminal • `{name}`",
            f"{link['url']}\n\n"
            f"-# Expires in {link['expires_in']} minutes • {link['max_uses']} uses\n"
            + (f"-# PIN `{link['pin']}` — asked for once." if link.get("pin") else ""),
            "vault", theme=theme_, thumbnail=False), ephemeral=True)
        return

    if action == "password":
        from .manage import PasswordView

        password_view = PasswordView(services, interaction.user.id, row)
        await password_view.start_from_interaction(interaction)
        return

    if action == "ports":
        from .manage import PortsView

        ports_view = PortsView(services, interaction.user.id, row)
        await ports_view.start_from_interaction(interaction)
        return

    if action == "manage":
        from .manage import ManageView

        manage_view = ManageView(services, interaction.user.id, [row])
        await manage_view.start_from_interaction(interaction)
        return

    if action == "rebuild":
        from .deploy import RebuildView

        rebuild_view = RebuildView(services, interaction.user.id, row)
        await rebuild_view.start_from_interaction(interaction)
        return

    if action == "delete":
        confirmed = await confirm_action(
            interaction, services,
            title=f"Delete `{name}`?",
            detail="This **destroys the server and every file on it**. It cannot be undone.",
            confirm_label="Delete forever", emoji="🗑️",
        )
        if not confirmed:
            return
        await defer(interaction, ephemeral=True)
        result = await services.servers.delete(row, actor=interaction.user,
                                               reason="deleted from the dashboard")
        await respond(interaction, embed=(
            theme.success(f"🗑️ `{name}` deleted", result.message, theme=theme_)
            if result.ok else
            theme.error("Delete failed", result.detail, theme=theme_)), ephemeral=True)
        return

    await deny(interaction, f"`{action}` is not a dashboard action.", title="Unknown action")


# ═════════════════════════════════════════════════════════════════════════════
# Compact board for a single channel message (no buttons)
# ═════════════════════════════════════════════════════════════════════════════


async def dashboard_embed(services: Any, *, bot: Any = None) -> discord.Embed:
    """Render the dashboard once, without a view.

    Used by the log channel, ``!status`` in DMs and the web dashboard's HTML
    fallback — anywhere a live panel would be wasteful.
    """
    panel = DashboardPanel(services, bot)
    return await panel.render()


__all__ = [
    "ACTIONS", "DashboardPanel", "ServerPickerView", "dashboard_embed", "run_action",
]
