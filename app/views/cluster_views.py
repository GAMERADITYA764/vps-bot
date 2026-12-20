"""
Cluster & status views
======================

Panels that show the health of the hosting itself:

:class:`StatusBoard`
    The public status page — every node with its pill, latency and load, plus
    the cluster totals.  Auto-refreshes on a timer so a channel can be pinned
    to it.
:class:`NodePanel`
    The staff view of one node: full stats, the servers on it, and the
    maintenance / health-check / orphan-scan buttons.
:class:`ClusterPanel`
    Staff overview of the whole cluster with a per-node drill-down.

The health data comes from :class:`~app.cluster.ClusterManager`, whose checks
are simulated by default (``SIMULATED_HEALTH_CHECK=true``), so these panels are
fully functional before any hardware exists.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, List, Optional, Sequence

import discord

from .. import theme, util
from ..cluster import Node, NodeStatus, resolve_local_ip, tailscale_addresses
from ..config import NodeSpec, Virtualisation
from ..models import os_label
from ..security import PermissionDenied
from .base import BaseView, LivePanel, Paginator, confirm_action, deny, options_for, respond

LOGGER = logging.getLogger("views.cluster")


# ═════════════════════════════════════════════════════════════════════════════
# Public status board
# ═════════════════════════════════════════════════════════════════════════════


class StatusBoard(LivePanel):
    """The "is everything up?" page. Public, auto-refreshing."""

    def __init__(self, services: Any, author_id: Optional[int] = None, *,
                 interval: float = 30.0, timeout: int = 1800) -> None:
        super().__init__(services, author_id, interval=interval, lock=False,
                         timeout=timeout)
        self.cluster = services.cluster

    async def render(self) -> discord.Embed:
        cluster = self.cluster
        overview = await util.run_blocking(self.services.nodes.overview)
        online = overview["online"]
        total = overview["total_nodes"] or 1

        if online == total:
            headline, colour = "🟢 All systems operational", "success"
        elif online == 0:
            headline, colour = "🔴 Every node is unreachable", "danger"
        else:
            headline, colour = f"🟠 {total - online} node(s) degraded", "warning"

        card = theme.embed(
            f"🖧 {self.config.branding.name} • cluster status",
            f"**{headline}**\n\n"
            f"{theme.bar(online, total, width=16, label='nodes online')}\n"
            f"-# {cluster.health_line()} • "
            f"{'simulated' if overview['simulated'] else 'live'} checks every "
            f"{self.config.cluster.health_interval}s",
            colour, theme=self.theme,
        )

        for node in cluster.nodes[:8]:
            latency = (f"{node.latency_ms:.0f} ms" if node.status is not NodeStatus.OFFLINE
                       else "no reply")
            card.add_field(
                name=f"{node.pill} {node.name}",
                value=util.non_empty(
                    f"`{node.host}` • {latency}\n"
                    f"-# {node.spec.types_label} • {node.servers} server(s)"
                    + (f" • {node.region}" if node.region else "")
                    + (" • 🔧 maintenance" if node.in_maintenance else "")
                    + ("\n-# " + theme.meter(node.load.cpu / 100, width=8, label="CPU")
                       if node.healthy else ""),
                ),
                inline=False,
            )
        if len(cluster) > 8:
            theme.add_field(card, "…", f"and {len(cluster) - 8} more node(s)", False)

        theme.add_field(card, "Servers",
                        f"📦 {overview['servers']} total • 🟢 {overview['running']} running • "
                        f"🟡 {overview['suspended']} suspended", True)
        theme.add_field(card, "Members", f"👥 {overview['users']}", True)
        theme.add_field(card, "Load average",
                        f"CPU {theme.meter(overview['average_cpu'] / 100, width=6)}\n"
                        f"RAM {theme.meter(overview['average_ram'] / 100, width=6)}",
                        True)
        theme.add_field(card, "Transport",
                        f"🔒 Tailscale on {overview['tailscale_coverage']:.0f}% of nodes\n"
                        f"-# no public IPv4 required", True)
        if cluster.last_pass_at:
            theme.add_field(card, "Last check",
                            util.discord_timestamp(cluster.last_pass_at, "R"), True)
        return card

    @discord.ui.button(label="Check now", style=discord.ButtonStyle.primary, emoji="🩺", row=1)
    async def check_now(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer_status(interaction)
        statuses = await self.cluster.check_all()
        await self.refresh()
        summary = " • ".join(f"`{name}` {status.pill.split()[0]}"
                             for name, status in list(statuses.items())[:6])
        await respond(interaction, embed=theme.success(
            "Health check finished", summary or "No nodes configured.", theme=self.theme),
            ephemeral=True)

    @discord.ui.button(label="Nodes", style=discord.ButtonStyle.secondary, emoji="🖥️", row=1)
    async def nodes_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        view = ClusterPanel(self.services, interaction.user.id)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)


async def defer_status(interaction: discord.Interaction) -> None:
    from .base import defer

    await defer(interaction, ephemeral=True)


# ═════════════════════════════════════════════════════════════════════════════
# Staff: whole cluster
# ═════════════════════════════════════════════════════════════════════════════


class ClusterPanel(BaseView):
    """Staff overview with a node drill-down and cluster-wide actions."""

    lock_to_author = False

    def __init__(self, services: Any, author_id: int, *, timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.cluster = services.cluster

    async def render(self) -> discord.Embed:
        cluster = self.cluster
        overview = await util.run_blocking(self.services.nodes.overview)
        card = theme.embed(
            f"🖥️ Cluster • {len(cluster)} node(s)",
            f"-# {cluster.health_line()}",
            "node", theme=self.theme, thumbnail=False,
        )
        rows = []
        for node in cluster.nodes:
            rows.append([
                node.name,
                node.status.value.upper(),
                f"{node.latency_ms:.0f}ms" if node.healthy else "—",
                f"{node.load.score:.0f}%",
                str(node.servers),
                node.spec.types_label,
                node.driver.upper(),
            ])
        card.add_field(
            name="Nodes",
            value=util.code_block(
                util.table(rows, ["NODE", "STATE", "PING", "LOAD", "VPS", "TYPES", "DRV"]),
                limit=1400),
            inline=False,
        )
        theme.add_field(card, "Totals",
                        f"servers `{overview['servers']}` • running `{overview['running']}` • "
                        f"forwards `{overview['forwards']}` • members `{overview['users']}`",
                        False)
        theme.add_field(card, "Checks",
                        f"`{overview['checks_run']}` run • last "
                        f"{util.discord_timestamp(overview['last_check'], 'R') if overview['last_check'] else 'never'}"
                        f" • {'simulated' if overview['simulated'] else 'live'}", False)
        offline = [node.name for node in cluster.offline_nodes]
        if offline:
            theme.add_field(card, "⚠️ Offline", util.human_list([util.inline(n) for n in offline]),
                            False)
        self.node_select.options = options_for([
            (node.name, f"{node.pill.split()[0]} {node.name}",
             f"{node.transport} • {node.servers} server(s)")
            for node in cluster.nodes
        ][:24]) if cluster.nodes else options_for([("", "No nodes configured", "")])
        self.node_select.disabled = not cluster.nodes
        return card

    @discord.ui.select(placeholder="Inspect a node", min_values=1, max_values=1, row=0)
    async def node_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Node management is for staff members.", title="Staff only")
            return
        name = str(select.values[0])
        if not name:
            return
        view = NodePanel(self.services, interaction.user.id, name)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="Check all", style=discord.ButtonStyle.primary, emoji="🩺", row=1)
    async def check_all(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Only staff can force a cluster health check.",
                       title="Staff only")
            return
        await defer_status(interaction)
        statuses = await self.cluster.check_all()
        await self.refresh()
        lines = [f"{NodeStatus(status).pill} `{name}`" for name, status in statuses.items()]
        await respond(interaction, embed=theme.success(
            "Health check finished", "\n".join(lines[:20]) or "No nodes configured.",
            theme=self.theme), ephemeral=True)

    @discord.ui.button(label="Local IP", style=discord.ButtonStyle.secondary, emoji="📍", row=1)
    async def local_ip(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        """Show the bot host's own addresses — the "get ip local" answer for the bot."""
        if not await self.guard_interaction(interaction):
            return
        primary = await util.run_blocking(resolve_local_ip)
        tailscale = await util.run_blocking(tailscale_addresses)
        card = theme.embed(
            "📍 Bot host addresses",
            "These are the addresses **this bot process** answers on. Nodes reach it "
            "through the first Tailscale address.",
            "network", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Local IP", util.inline(primary), True)
        theme.add_field(card, "Tailscale IPs",
                        util.inline(", ".join(tailscale) if tailscale else "none — is "
                                                                         "`tailscale up` running?"),
                        True)
        theme.add_field(card, "Hostname", util.inline(_hostname()), True)
        theme.add_field(card, "Nodes in .env",
                        "\n".join(f"`{node.name}` → {util.inline(node.host)}"
                                  f"{' 🔒' if node.is_tailscale else ''}"
                                  for node in self.cluster.nodes) or "none", False)
        await respond(interaction, embed=card, ephemeral=True)

    @discord.ui.button(label="Orphan scan", style=discord.ButtonStyle.secondary, emoji="🧹",
                       row=1)
    async def orphan_scan(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Only staff can scan for orphans.", title="Staff only")
            return
        await defer_status(interaction)
        found = await self.services.nodes.orphans()
        if not found:
            await respond(interaction, embed=theme.success(
                "No orphans", "Every instance on every online node is tracked in the "
                              "database, and every tracked server exists.", theme=self.theme),
                ephemeral=True)
            return
        lines = [
            f"{'👻 untracked' if not row.get('tracked') else '🗄️ missing on node'} "
            f"`{row['name']}` on `{row.get('node', '?')}`"
            for row in found[:20]
        ]
        view = OrphanPanel(self.services, interaction.user.id, found)
        await respond(interaction, embed=theme.warning(
            f"{len(found)} orphan(s) found", "\n".join(lines), theme=self.theme),
            view=view, ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


def _hostname() -> str:
    import socket

    with contextlib.suppress(Exception):
        return socket.gethostname()
    return "unknown"


class OrphanPanel(BaseView):
    """Clean up instances that exist on a node but not in the database (or the reverse)."""

    def __init__(self, services: Any, author_id: int, rows: Sequence[Dict[str, Any]], *,
                 timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.rows = list(rows)
        self.select.options = options_for([
            (str(index), f"{row['name']}", "untracked" if not row.get("tracked") else "missing")
            for index, row in enumerate(self.rows)
        ][:24])

    async def render(self) -> discord.Embed:
        card = theme.warning(
            f"🧹 {len(self.rows)} orphan(s)",
            "An **untracked** instance exists on a node with no owner in the database.\n"
            "A **missing** server is in the database but not on its node.",
            theme=self.theme,
        )
        card.add_field(name="Instances", value=util.code_block(
            util.table([[row["name"], row.get("type", "lxc"), row.get("state", "?"),
                         "untracked" if not row.get("tracked") else "missing"]
                        for row in self.rows[:15]],
                       ["NAME", "TYPE", "STATE", "KIND"]), limit=900), inline=False)
        return card

    @discord.ui.select(placeholder="Pick an orphan to delete", min_values=1, max_values=1, row=0)
    async def select(self, interaction: discord.Interaction,
                     select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Only staff can delete orphans.", title="Staff only")
            return
        raw = str(select.values[0])
        if not raw.isdigit() or int(raw) >= len(self.rows):
            return
        row = self.rows[int(raw)]
        confirmed = await confirm_action(
            interaction, self.services,
            title=f"Delete `{row['name']}`?",
            detail="This destroys the instance on the node. It cannot be undone.",
            confirm_label="Delete orphan", emoji="🧹",
        )
        if not confirmed:
            return
        await defer_status(interaction)
        result = await self.services.nodes.clean_orphan(
            str(row.get("node") or ""), str(row["name"]), actor=interaction.user)
        if result.ok:
            self.rows.pop(int(raw))
        await respond(interaction, embed=(
            theme.success("Orphan removed", f"`{row['name']}` is gone.", theme=self.theme)
            if result.ok else
            theme.error("Could not remove", result.detail, theme=self.theme)), ephemeral=True)
        await self.refresh()

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


# ═════════════════════════════════════════════════════════════════════════════
# Staff: one node
# ═════════════════════════════════════════════════════════════════════════════


class NodePanel(BaseView):
    """Everything about one node, with staff actions."""

    def __init__(self, services: Any, author_id: int, node_name: str, *,
                 timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.node_name = node_name
        self.cluster = services.cluster
        self.servers: List[Dict[str, Any]] = []

    @property
    def node(self) -> Optional[Node]:
        return self.cluster.get(self.node_name)

    async def render(self) -> discord.Embed:
        node = self.node
        if node is None:
            return theme.error("Unknown node", f"`{self.node_name}` is not in the cluster.",
                               theme=self.theme)
        data = await util.run_blocking(self.services.nodes.stats, node.name) \
            if node.healthy else {"node": node.as_dict(), "load": node.load.as_dict(),
                                 "servers": [], "capacity": None}
        rows = await util.run_blocking(self.services.repo.all_servers, node=node.name)
        self.servers = rows
        load = node.load

        card = theme.embed(
            f"{node.pill} `{node.name}`",
            f"-# {node.transport}\n"
            f"-# {'🔒 Tailscale — no public IPv4 needed' if node.is_tailscale else '⚠️ not a Tailscale address'}",
            "node" if node.healthy else "danger", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Capabilities",
                        f"{node.spec.types_label} • driver `{node.driver}` • "
                        f"group `{node.group}`" + (f" • region `{node.region}`" if node.region else ""),
                        False)
        if node.healthy:
            card.add_field(name="CPU", value=theme.meter(load.cpu / 100), inline=True)
            card.add_field(name="Memory",
                           value=f"{theme.meter(load.ram / 100)}\n-# "
                                 f"{util.mb_to_text(load.ram_used_mb)} / "
                                 f"{util.mb_to_text(load.ram_total_mb)}", inline=True)
            card.add_field(name="Disk",
                           value=f"{theme.meter(load.disk / 100)}\n-# "
                                 f"{load.disk_used_gb:.0f} / {load.disk_total_gb:.0f} GB",
                           inline=True)
            theme.add_field(card, "Uptime", util.format_duration(load.uptime_seconds), True)
            theme.add_field(card, "Ping", f"{node.latency_ms:.0f} ms", True)
            theme.add_field(card, "Network",
                            f"⬇️ {util.format_bytes(load.net_in)}/s\n"
                            f"⬆️ {util.format_bytes(load.net_out)}/s", True)
        else:
            theme.add_field(card, "Unreachable",
                            f"{node.note or 'No reply'}\n-# {node.failures} failed check(s), "
                            f"last {util.discord_timestamp(node.checked_at, 'R') if node.checked_at else 'never'}",
                            False)

        theme.add_field(card, "Servers",
                        f"{len(rows)} running here"
                        + (f" • capacity {node.capacity_left} left" if node.max_servers else ""),
                        True)
        theme.add_field(card, "By type",
                        f"📦 LXC {sum(1 for r in rows if r.get('type') == 'lxc')} • "
                        f"🖥️ KVM {sum(1 for r in rows if r.get('type') == 'kvm')}", True)
        if rows:
            lines = [f"{theme.pill(r.get('state'))} `{r['name']}` "
                     f"-# <@{r['user_id']}>" for r in rows[:10]]
            theme.add_field(card, "Instances", "\n".join(lines), False)
            if len(rows) > 10:
                theme.add_field(card, "…", f"and {len(rows) - 10} more", False)
        self.maintenance.label = ("End maintenance" if self.services.nodes.is_maintenance(node.name)
                                  else "Maintenance")
        return card

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.primary, emoji="🔄", row=1)
    async def refresh_button(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.refresh()
        await respond(interaction, embed=theme.success("Refreshed", "", theme=self.theme),
                      ephemeral=True)

    @discord.ui.button(label="Health check", style=discord.ButtonStyle.secondary, emoji="🩺",
                       row=1)
    async def health(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Only staff can force a node health check.",
                       title="Staff only")
            return
        await defer_status(interaction)
        statuses = await self.services.nodes.check(self.node_name)
        status = next(iter(statuses.values()), NodeStatus.UNKNOWN)
        await self.refresh()
        await respond(interaction, embed=theme.info(
            f"`{self.node_name}` check", f"{NodeStatus(status).pill}\n-# "
            f"{self.node.note if self.node else ''}", theme=self.theme), ephemeral=True)

    @discord.ui.button(label="Servers", style=discord.ButtonStyle.secondary, emoji="📦", row=1)
    async def servers_button(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Only staff can list every server on a node.",
                       title="Staff only")
            return
        await defer_status(interaction)
        try:
            rows = await self.services.nodes.servers_on(self.node_name)
        except PermissionDenied as exc:
            await respond(interaction, embed=theme.error(exc.title, exc.message,
                                                         theme=self.theme), ephemeral=True)
            return
        if not rows:
            await respond(interaction, embed=theme.info(
                "Empty node", f"`{self.node_name}` has no instances.", theme=self.theme),
                ephemeral=True)
            return
        pages: List[discord.Embed] = []
        per_page = 10
        for start in range(0, len(rows), per_page):
            chunk = rows[start:start + per_page]
            page = theme.embed(f"📦 `{self.node_name}` • instances",
                               f"-# {len(rows)} total, page {start // per_page + 1} of "
                               f"{-(-len(rows) // per_page)}",
                               "node", theme=self.theme, thumbnail=False)
            page.add_field(name="instances", value=util.code_block(util.table(
                [[r["name"], r.get("type", "lxc").upper(), str(r.get("state", "?")).upper(),
                  r.get("owner") or "—", r.get("ipv4") or "—",
                  "yes" if r.get("tracked") else "ORPHAN"] for r in chunk],
                ["NAME", "TYPE", "STATE", "OWNER", "IP", "DB"]), limit=900), inline=False)
            pages.append(page)
        paginator = Paginator(self.services, interaction.user.id, pages=pages, lock=False)
        await respond(interaction, embed=paginator.current, view=paginator, ephemeral=True)

    @discord.ui.button(label="Maintenance", style=discord.ButtonStyle.secondary, emoji="🚧",
                       row=1)
    async def maintenance(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Only staff can put a node in maintenance.",
                       title="Staff only")
            return
        enable = not self.services.nodes.is_maintenance(self.node_name)
        result = await self.services.nodes.maintenance(self.node_name, enable=enable,
                                                       actor=interaction.user)
        self.maintenance.label = "End maintenance" if enable else "Maintenance"
        await self.refresh()
        await respond(interaction, embed=theme.success(
            "Maintenance", result.message, theme=self.theme), ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


__all__ = ["ClusterPanel", "NodePanel", "OrphanPanel", "StatusBoard"]
