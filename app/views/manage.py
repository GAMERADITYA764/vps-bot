"""
Manage panel
============

The control surface for a server.  One command (``!manage`` / ``/manage``) opens
:class:`ManageView` and everything else is a button:

.. code-block:: text

    🟢 `gamer-aditya-vps1`   📦 LXC • node1
    ───────────────────────────────────────
    [▶ Start] [⏹ Stop] [🔄 Restart] [📊 Stats] [📟 Console]
    [♻ Reinstall] [🔑 Password] [🌐 Web SSH] [🔌 Ports] [👥 Share]
    [⚙️ Advanced ▾] [📈 Live] [🔄 Refresh] [✖ Close]

Sub-panels (ports, password, share, advanced) are **ephemeral** so a busy
channel does not fill up with cards, while the main panel stays public and
refreshes in place.  Destructive buttons (reinstall, delete) go through
:class:`~app.views.base.ConfirmView` first.

Every callback runs the same three guards in :meth:`BaseView.guard_interaction`:
ownership, staff override and the panel rate limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import discord

from .. import theme, util
from ..config import Virtualisation
from ..models import Forward, ServerBlueprint, os_label
from ..security import PermissionDenied
from .base import (
    BaseView,
    LivePanel,
    Paginator,
    ProgressPanel,
    confirm_action,
    deny,
    options_for,
    respond,
    safe_edit,
)
from .deploy import RebuildView

LOGGER = logging.getLogger("views.manage")


def _kind(server: Dict[str, Any]) -> Virtualisation:
    return Virtualisation(str(server.get("type", "lxc")).lower())


async def _server_row(services: Any, name: str) -> Optional[Dict[str, Any]]:
    return await util.run_blocking(services.repo.server, name)


# ═════════════════════════════════════════════════════════════════════════════
# Main panel
# ═════════════════════════════════════════════════════════════════════════════


class ManageView(BaseView):
    """The per-server control panel."""

    def __init__(self, services: Any, author_id: int, servers: Sequence[Dict[str, Any]],
                 *, index: int = 0, timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.servers: List[Dict[str, Any]] = list(servers)
        self.index = max(0, min(int(index), max(0, len(self.servers) - 1)))
        self.server: Dict[str, Any] = self.servers[self.index] if self.servers else {}
        self.entitlement = services.entitlements.for_user(author_id)
        self._sync_children()

    # ── state ────────────────────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return str(self.server.get("name", ""))

    @property
    def kind(self) -> Virtualisation:
        return _kind(self.server)

    @property
    def running(self) -> bool:
        return str(self.server.get("state", "")).lower() in ("running", "started", "active")

    @property
    def suspended(self) -> bool:
        return bool(self.server.get("suspended"))

    async def reload(self) -> None:
        """Re-read every server row so the panel reflects reality."""
        rows = await util.run_blocking(
            self.services.repo.servers_of, self.author_id
        )
        if rows:
            current = self.name
            self.servers = rows
            positions = [i for i, row in enumerate(rows) if row["name"] == current]
            self.index = positions[0] if positions else min(self.index, len(rows) - 1)
            self.server = rows[self.index]
        self._sync_children()

    def _sync_children(self) -> None:
        has = bool(self.server)
        running = self.running
        suspended = self.suspended
        entitlement = self.entitlement

        self.server_select.options = options_for([
            (row["name"],
             f"{theme.pill(row.get('state')).split()[0]} {row['name']}",
             f"{str(row.get('type', 'lxc')).upper()} • "
             f"{util.mb_to_text(row.get('ram_mb'))} • {row.get('node')}")
            for row in self.servers
        ][:24], default=self.name if has else None)
        self.server_select.placeholder = (
            "Switch server" if len(self.servers) > 1 else "Your server"
        )
        self.server_select.disabled = len(self.servers) <= 1

        self.start.disabled = not has or running
        self.stop.disabled = not has or not running
        self.restart.disabled = not has or not running
        self.stats.disabled = not has
        self.console.disabled = not has
        self.reinstall.disabled = not has or suspended
        self.password.disabled = not has or suspended
        self.web_console.disabled = not has or suspended or not entitlement.allows("web_console")
        self.ports.disabled = not has or suspended
        self.share.disabled = not has
        self.advanced.disabled = not has
        self.live.disabled = not has or not entitlement.allows("live_graphs")
        self.execute.disabled = not has or not running or suspended

    # ── rendering ────────────────────────────────────────────────────────────
    async def render(self) -> Optional[discord.Embed]:
        if not self.server:
            return theme.info(
                "No servers yet",
                "You do not have a server to manage.\n\n"
                f"Press **Deploy** below or run `{self.config.prefix}deploy` to create one.",
                theme=self.theme,
            )
        server = self.server
        forwards = await util.run_blocking(self.services.repo.forwards_for, self.name)
        node = self.services.cluster.get(server.get("node", ""))
        kind = self.kind

        card = theme.embed(
            f"{theme.pill(server.get('state'))} `{self.name}`",
            f"{theme.type_label(kind)} • {os_label(server.get('os'))} • "
            f"node `{server.get('node')}`"
            + ("\n-# ⚠️ **Suspended** — ask a staff member to restore it." if self.suspended else ""),
            "success" if self.running else ("warning" if self.suspended else "dark"),
            theme=self.theme,
        )
        theme.add_field(card, "Specifications",
                        f"💾 {util.mb_to_text(server.get('ram_mb'))} RAM • "
                        f"⚙️ {server.get('vcpu')} vCPU • "
                        f"🗄️ {server.get('disk_gb')} GB disk", True)
        theme.add_field(card, "Node",
                        (f"🖧 `{node.name}` {node.pill.split()[0]}" if node
                         else f"🖧 `{server.get('node')}`") +
                        (f"\n-# `{node.host}` • {node.load.score:.0f}% load" if node else ""),
                        True)
        theme.add_field(card, "Lifetime", theme.expiry_line(server.get("expires_at")), False)

        if forwards:
            host = node.host if node else str(server.get("node"))
            lines = [f"`{row['host_port']}` → `{row['guest_port']}` ({row['protocol']})"
                     for row in forwards[:8]]
            theme.add_field(card, f"🔌 Port forwards ({len(forwards)})",
                            "\n".join(lines) +
                            (f"\n-# connect to `{host}:<host port>`" if host else ""), False)
        else:
            theme.add_field(card, "🔌 Port forwards",
                            "None yet — press **Ports** to open one.", False)

        if server.get("ipv4"):
            theme.add_field(card, "Address on node", util.inline(server["ipv4"]), True)
        if server.get("ssh_port"):
            theme.add_field(card, "SSH", f"`ssh -p {server['ssh_port']} "
                                         f"{server.get('ssh_user') or 'root'}@"
                                         f"{node.host if node else server.get('node')}`", False)
        shared = [str(item) for item in (server.get("shared_with") or [])]
        if shared:
            theme.add_field(card, "👥 Shared with", f"{len(shared)} user(s)", True)

        entitlement = self.entitlement
        card.add_field(
            name=f"Plan • {entitlement.plan.name}",
            value=util.truncate(
                f"servers `{entitlement.server_quota_line}` • "
                f"ports `{entitlement.port_quota_line}`", 1024),
            inline=True,
        )
        locked = [label for flag, label in (
            ("web_console", "🌐 Web SSH"), ("live_graphs", "📈 Live"),
            ("snapshots", "📸 Snapshots"), ("resize", "🎚️ Resize"),
            ("migrate", "🚚 Migrate"),
        ) if not entitlement.allows(flag)]
        if locked:
            card.add_field(name="Locked on your plan",
                           value=util.truncate(" • ".join(locked), 1024), inline=False)
        if len(self.servers) > 1:
            card.set_footer(
                text=util.truncate(
                    f"{self.theme.footer} • server {self.index + 1} of {len(self.servers)}",
                    2048),
                icon_url=self.theme.icon or None,
            )
        return card

    # ── server switching ─────────────────────────────────────────────────────
    @discord.ui.select(placeholder="Your server", min_values=1, max_values=1, row=0)
    async def server_select(self, interaction: discord.Interaction,
                            select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        wanted = str(select.values[0])
        for position, row in enumerate(self.servers):
            if row["name"] == wanted:
                self.index = position
                self.server = row
                break
        self._sync_children()
        await self.refresh(interaction)

    # ── power ────────────────────────────────────────────────────────────────
    @discord.ui.button(label="Start", style=discord.ButtonStyle.success, emoji="▶", row=1)
    async def start(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        await self._power(interaction, "start")

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.secondary, emoji="⏹", row=1)
    async def stop(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        await self._power(interaction, "stop")

    @discord.ui.button(label="Restart", style=discord.ButtonStyle.primary, emoji="🔄", row=1)
    async def restart(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        await self._power(interaction, "restart")

    async def _power(self, interaction: discord.Interaction, action: str) -> None:
        if not await self.guard_interaction(interaction):
            return
        if self.suspended:
            await deny(interaction, "That server is suspended — ask a staff member first.",
                       title="Suspended")
            return
        await defer(interaction)
        spinner = await self._working(f"{action.title()}ing `{self.name}`…")
        result = await self.services.servers.power(self.server, action, actor=interaction.user)
        await self.reload()
        self._sync_children()
        card = (theme.success(f"{action.title()} • `{self.name}`", result.message,
                              theme=self.theme)
                if result.ok else
                theme.error(f"{action.title()} failed", result.detail, theme=self.theme))
        await self._finish_working(spinner, card)
        await self.refresh()

    # ── information ──────────────────────────────────────────────────────────
    @discord.ui.button(label="Stats", style=discord.ButtonStyle.secondary, emoji="📊", row=1)
    async def stats(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        info = await self.services.servers.info(self.server)
        card = theme.embed(
            f"📊 `{self.name}` • live statistics",
            f"{theme.pill(info.state)} • {theme.type_label(self.kind)} • "
            f"up {util.format_duration(info.uptime_seconds)}",
            "info", theme=self.theme, thumbnail=False,
        )
        card.add_field(name="CPU", value=theme.meter(info.cpu / 100), inline=False)
        card.add_field(name="Memory",
                       value=f"{theme.meter(info.ram_percent)}\n-# "
                             f"{util.mb_to_text(info.ram_used_mb)} of "
                             f"{util.mb_to_text(info.ram_total_mb)}", inline=False)
        card.add_field(name="Disk",
                       value=f"{theme.meter(info.disk_percent)}\n-# "
                             f"{info.disk_used_gb:.1f} GB of {info.disk_total_gb:.0f} GB",
                       inline=False)
        theme.add_field(card, "Network",
                        f"⬇️ {util.format_bytes(info.net_in)}/s • "
                        f"⬆️ {util.format_bytes(info.net_out)}/s", True)
        theme.add_field(card, "Address", util.inline(info.ipv4 or "—"), True)
        theme.add_field(card, "Processes", util.inline(info.processes or "—"), True)
        await respond(interaction, embed=card, ephemeral=True)

    @discord.ui.button(label="Console", style=discord.ButtonStyle.secondary, emoji="📟", row=1)
    async def console(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        result = await self.services.servers.console(self.server)
        if not result.ok:
            await respond(interaction, embed=theme.error("Console", result.detail,
                                                         theme=self.theme), ephemeral=True)
            return
        body = result.stdout or "(empty)"
        chunks = util.chunk_lines(body.splitlines(), char_limit=850, max_lines=20)
        pages = [
            theme.embed(f"📟 `{self.name}` • console", None, "dark", theme=self.theme,
                        thumbnail=False)
            for _ in chunks
        ]
        for page, chunk in zip(pages, chunks):
            page.add_field(name="output", value=util.code_block(chunk, limit=850),
                           inline=False)
        if len(pages) == 1:
            await respond(interaction, embed=pages[0], ephemeral=True)
            return
        paginator = Paginator(self.services, interaction.user.id, pages=pages,
                              lock=False, timeout=600)
        await respond(interaction, embed=paginator.current, view=paginator, ephemeral=True)

    @discord.ui.button(label="Execute", style=discord.ButtonStyle.secondary, emoji="⌨️", row=1)
    async def execute(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(ExecModal(self))

    # ── lifecycle ────────────────────────────────────────────────────────────
    @discord.ui.button(label="Reinstall", style=discord.ButtonStyle.danger, emoji="♻", row=2)
    async def reinstall(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        try:
            self.services.guard.can_control(interaction.user,
                                            self.services.guard.context(self.name),
                                            destructive=True)
        except PermissionDenied as exc:
            await deny(interaction, exc.message, title=exc.title)
            return
        view = RebuildView(self.services, interaction.user.id, dict(self.server), parent=self)
        await respond(interaction, embed=await view.render(), view=view)
        with contextlib.suppress(Exception):
            view.message = await interaction.original_response()

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, emoji="🗑️", row=2)
    async def delete(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if self.suspended and not self.services.guard.is_staff(interaction.user):
            await deny(interaction, "Suspended servers are deleted by staff only.",
                       title="Suspended")
            return
        confirmed = await confirm_action(
            interaction, self.services,
            title=f"Delete `{self.name}`?",
            detail=(
                "This **destroys the server and every file on it**. It cannot be undone.\n\n"
                f"• {util.mb_to_text(self.server.get('ram_mb'))} RAM • "
                f"{self.server.get('vcpu')} vCPU • {self.server.get('disk_gb')} GB disk\n"
                f"• node `{self.server.get('node')}` • "
                f"{len(await util.run_blocking(self.services.repo.forwards_for, self.name))} "
                f"port forward(s)\n\n"
                "Your server slot is freed as soon as it is gone."
            ),
            confirm_label="Delete forever",
            emoji="🗑️",
        )
        if not confirmed:
            return
        await defer(interaction)
        result = await self.services.servers.delete(self.server, actor=interaction.user,
                                                    reason="deleted by owner from the panel")
        await self.reload()
        self._sync_children()
        if result.ok:
            card = theme.success("Server deleted",
                                 f"`{self.name}` is gone. {result.message}",
                                 theme=self.theme)
        else:
            card = theme.error("Delete failed", result.detail, theme=self.theme)
        await self.refresh()
        await respond(interaction, embed=card, ephemeral=True)
        if not self.servers:
            await self.close(note="You have no servers left — run `!deploy` to make one.")

    @discord.ui.button(label="Password", style=discord.ButtonStyle.secondary, emoji="🔑", row=2)
    async def password(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        view = PasswordView(self.services, interaction.user.id, dict(self.server), parent=self)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="Web SSH", style=discord.ButtonStyle.secondary, emoji="🌐", row=2)
    async def web_console(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("web_console"):
            await deny(interaction,
                       "The browser terminal is a premium feature on your plan.",
                       title="Plan upgrade needed")
            return
        web = getattr(self.services, "web_console", None)
        if web is None or not web.enabled:
            await deny(interaction,
                       "The browser console is switched off. Set WEB_CONSOLE_ENABLED=true "
                       "in .env to turn it on.", title="Console disabled")
            return
        link = await web.issue(self.server, user_id=interaction.user.id)
        if not link:
            await deny(interaction, "Could not create a console link right now.",
                       title="Console error")
            return
        await respond(interaction, embed=theme.embed(
            f"🌐 Browser terminal • `{self.name}`",
            f"{link['url']}\n\n"
            f"-# The link expires in {link['expires_in']} minutes and works "
            f"{link['max_uses']} times.\n"
            + (f"-# PIN `{link['pin']}` — you will be asked for it once." if link.get("pin") else ""),
            "vault", theme=self.theme, thumbnail=False,
        ), ephemeral=True)

    @discord.ui.button(label="Ports", style=discord.ButtonStyle.secondary, emoji="🔌", row=2)
    async def ports(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        view = PortsView(self.services, interaction.user.id, dict(self.server), parent=self)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="Share", style=discord.ButtonStyle.secondary, emoji="👥", row=2)
    async def share(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        view = ShareView(self.services, interaction.user.id, dict(self.server), parent=self)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="Advanced", style=discord.ButtonStyle.secondary, emoji="⚙️", row=2)
    async def advanced(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        view = AdvancedView(self.services, interaction.user.id, dict(self.server), parent=self)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="Live", style=discord.ButtonStyle.secondary, emoji="📈", row=3)
    async def live(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("live_graphs"):
            await deny(interaction, "Live graphs are a premium feature on your plan.",
                       title="Plan upgrade needed")
            return
        panel = LiveServerPanel(self.services, interaction.user.id, dict(self.server))
        await panel.start(interaction)

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.primary, emoji="🔄", row=3)
    async def refresh_button(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.reload()
        await self.refresh()
        await respond(interaction, embed=theme.success("Refreshed", "", theme=self.theme),
                      ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=3)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()

    # ── helpers ──────────────────────────────────────────────────────────────
    async def _working(self, title: str) -> Optional[discord.Message]:
        """Send a spinner card on the panel message's channel."""
        if self.message is None:
            return None
        with contextlib.suppress(Exception):
            return await self.message.channel.send(embed=theme.loading(title, theme=self.theme))
        return None

    async def _finish_working(self, spinner: Optional[discord.Message],
                              card: discord.Embed) -> None:
        if spinner is not None:
            await safe_edit(spinner, embed=card)


def theme_code(text: str) -> str:
    return util.code_block(text, limit=850)


# ═════════════════════════════════════════════════════════════════════════════
# Ports
# ═════════════════════════════════════════════════════════════════════════════


class PortsView(BaseView):
    """Port-forwarding panel for one server."""

    def __init__(self, services: Any, author_id: int, server: Dict[str, Any], *,
                 parent: Optional[BaseView] = None, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.server = server
        self.parent = parent
        self.forwards: List[Forward] = []
        self.entitlement = services.entitlements.for_user(author_id)

    @property
    def name(self) -> str:
        return str(self.server["name"])

    async def render(self) -> discord.Embed:
        self.forwards = [
            Forward.from_row(row)
            for row in await util.run_blocking(self.services.repo.forwards_for, self.name)
        ]
        used = len(self.forwards)
        quota = self.entitlement.ports
        node = self.services.cluster.get(self.server.get("node", ""))
        card = theme.embed(
            f"🔌 Port forwards • `{self.name}`",
            f"{theme.quota(used, quota, noun='forward')}\n\n"
            f"-# A forward maps a port on **{node.host if node else 'the node'}** to a port "
            f"inside your server. Both TCP and UDP are opened.",
            "network", theme=self.theme, thumbnail=False,
        )
        self._sync_options()
        if not self.forwards:
            theme.add_field(card, "No forwards yet",
                            "Press **Add forward** and type the port your app listens on "
                            "(for example `25565` for Minecraft or `80` for a website).",
                            False)
        else:
            lines = [
                f"`{index}.` host `{forward.host_port}` → guest `{forward.guest_port}` "
                f"({forward.protocol})"
                for index, forward in enumerate(self.forwards, start=1)
            ]
            theme.add_field(card, "Forwards", "\n".join(lines[:20]), False)
            if node:
                theme.add_field(card, "Connect with",
                                util.code_block(
                                    "\n".join(f"{node.host}:{f.host_port}"
                                              for f in self.forwards[:6]), limit=300),
                                False)
        theme.add_field(card, "Note", "Port 22 (SSH) is forwarded automatically when the "
                                      "server is created.", False)
        return card

    def _sync_options(self) -> None:
        self.remove_select.options = options_for([
            (str(forward.id), f"host {forward.host_port} → {forward.guest_port}",
             forward.protocol)
            for forward in self.forwards
        ][:24]) if self.forwards else options_for([("", "No forwards to remove", "")])
        self.remove_select.disabled = not self.forwards
        self.add_button.disabled = len(self.forwards) >= self.entitlement.ports
        self.add_button.label = (
            "Add forward" if len(self.forwards) < self.entitlement.ports else "Quota reached"
        )

    @discord.ui.select(placeholder="Pick a forward to remove", min_values=1, max_values=1, row=0)
    async def remove_select(self, interaction: discord.Interaction,
                            select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        raw = str(select.values[0])
        if not raw.isdigit():
            await deny(interaction, "There is nothing to remove yet.", title="No forwards")
            return
        result = await self.services.ports.remove(int(raw), actor=interaction.user)
        card = (theme.success("Forward removed", f"Host port `{result.data.get('host_port')}` "
                                                 f"is free again.", theme=self.theme)
                if result.ok else
                theme.error("Could not remove", result.detail, theme=self.theme))
        await self.refresh()
        await respond(interaction, embed=card, view=self, ephemeral=True)

    @discord.ui.button(label="Add forward", style=discord.ButtonStyle.success, emoji="➕", row=1)
    async def add_button(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if len(self.forwards) >= self.entitlement.ports:
            await deny(interaction,
                       f"Your plan allows {self.entitlement.ports} forward(s) and all of them "
                       f"are used. Remove one, or upgrade.", title="Quota reached")
            return
        await interaction.response.send_modal(PortModal(self))

    @discord.ui.button(label="Re-create all", style=discord.ButtonStyle.secondary,
                       emoji="🔁", row=1)
    async def rebuild_button(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        made = await self.services.ports.rebuild_for(self.server, actor=interaction.user)
        card = (theme.success("Forwards re-created", "\n".join(f"`{item}`" for item in made),
                              theme=self.theme)
                if made else
                theme.info("Nothing to do", "This server has no stored forwards.",
                           theme=self.theme))
        await respond(interaction, embed=card, ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


class PortModal(discord.ui.Modal):
    """Ask for a guest port (and optionally the protocol)."""

    def __init__(self, view: PortsView) -> None:
        super().__init__(title=f"Forward a port • {view.name}", timeout=300)
        self.view = view
        self.port = discord.ui.TextInput(
            label="Port inside your server",
            placeholder="25565", required=True, max_length=5,
        )
        self.protocol = discord.ui.TextInput(
            label="Protocol (tcp, udp or both)",
            placeholder="both", required=False, max_length=4, default="both",
        )
        self.add_item(self.port)
        self.add_item(self.protocol)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        view = self.view
        raw = str(self.port.value or "").strip()
        protocol = str(self.protocol.value or "both").strip().lower() or "both"
        if not raw.isdigit():
            await deny(interaction, "The port has to be a number, for example `25565`.",
                       title="Invalid port")
            return
        if protocol not in ("tcp", "udp", "both"):
            await deny(interaction, "Protocol must be `tcp`, `udp` or `both`.",
                       title="Invalid protocol")
            return
        config = view.services.config
        verdict = util.validate_port(int(raw), low=config.limits.min_port,
                                     high=config.limits.max_port)
        if not verdict.ok:
            await deny(interaction, verdict.message, title="Invalid port")
            return
        await defer(interaction, ephemeral=True)
        result = await view.services.ports.add(view.server, int(raw), protocol=protocol,
                                               user_id=interaction.user.id)
        if result.ok:
            node = view.services.cluster.get(view.server.get("node", ""))
            host = node.host if node else view.server.get("node")
            card = theme.success(
                "Port forwarded",
                f"`{host}:{result.data.get('host_port')}` → `{view.name}:{raw}` "
                f"({protocol})\n\n-# Give people `{host}:{result.data.get('host_port')}`.",
                theme=view.theme,
            )
        else:
            card = theme.error("Could not forward", result.detail, theme=view.theme)
        await view.refresh()
        await respond(interaction, embed=card, view=view.view if False else view, ephemeral=True)


# ═════════════════════════════════════════════════════════════════════════════
# Password & SSH keys
# ═════════════════════════════════════════════════════════════════════════════


class PasswordView(BaseView):
    """Rotate the root password or install an SSH key."""

    def __init__(self, services: Any, author_id: int, server: Dict[str, Any], *,
                 parent: Optional[BaseView] = None, timeout: int = 300) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.server = server
        self.parent = parent
        self.entitlement = services.entitlements.for_user(author_id)

    async def render(self) -> discord.Embed:
        card = theme.embed(
            f"🔑 Credentials • `{self.server['name']}`",
            "Passwords are stored encrypted and are only ever sent to **you** by DM.\n\n"
            "-# Rotating the password takes a few seconds and does not restart the server.",
            "vault", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "SSH user", util.inline(self.server.get("ssh_user") or "root"), True)
        theme.add_field(card, "SSH port", util.inline(self.server.get("ssh_port") or 22), True)
        theme.add_field(card, "Last change",
                        util.discord_timestamp(self.server.get("updated_at"), "R"), True)
        self.key_button.disabled = not self.entitlement.allows("ssh_keys")
        self.key_button.label = "Add SSH key" if self.entitlement.allows("ssh_keys") \
            else "SSH keys (premium)"
        return card

    @discord.ui.button(label="Regenerate password", style=discord.ButtonStyle.primary,
                       emoji="🎲", row=1)
    async def regenerate(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self._rotate(interaction, "")

    @discord.ui.button(label="Set my own", style=discord.ButtonStyle.secondary,
                       emoji="✍️", row=1)
    async def set_own(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(PasswordModal(self))

    @discord.ui.button(label="Add SSH key", style=discord.ButtonStyle.secondary,
                       emoji="🗝️", row=1)
    async def key_button(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("ssh_keys"):
            await deny(interaction, "SSH key management is a premium feature on your plan.",
                       title="Plan upgrade needed")
            return
        await interaction.response.send_modal(SshKeyModal(self))

    @discord.ui.button(label="Send to DM", style=discord.ButtonStyle.secondary,
                       emoji="📨", row=1)
    async def send_dm(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        credentials = self.services.servers._credentials(self.server)
        if not credentials.password:
            await respond(interaction, embed=theme.error(
                "No password stored", "Rotate the password first.", theme=self.theme),
                ephemeral=True)
            return
        from .deploy import _send_credentials

        sent = await _send_credentials(self.services, interaction.user, self.server,
                                       credentials, subject="Your server credentials")
        await respond(interaction, embed=(
            theme.success("Sent", "Your login details are in your DMs.", theme=self.theme)
            if sent else
            theme.error("Could not DM you",
                        "Your DMs are closed. Enable them for this server and try again.",
                        theme=self.theme)), ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()

    async def _rotate(self, interaction: discord.Interaction, password: str) -> None:
        await defer(interaction, ephemeral=True)
        try:
            outcome = await self.services.servers.set_password(
                self.server, password=password, actor=interaction.user)
        except PermissionDenied as exc:
            await respond(interaction, embed=theme.error(exc.title, exc.message,
                                                         theme=self.theme), ephemeral=True)
            return
        from .deploy import _send_credentials

        sent = await _send_credentials(self.services, interaction.user, self.server,
                                       outcome["credentials"], subject="New password")
        await respond(interaction, embed=theme.success(
            "Password updated",
            ("The new password is in your DMs." if sent else
             "Your DMs are closed, so here it is — copy it now, it is shown once:\n"
             f"`{outcome['credentials'].password}`"),
            theme=self.theme), ephemeral=True)
        self.server = await _server_row(self.services, self.server["name"]) or self.server


class PasswordModal(discord.ui.Modal):
    def __init__(self, view: PasswordView) -> None:
        super().__init__(title="Set a new password", timeout=300)
        self.view = view
        self.password = discord.ui.TextInput(
            label="New root password",
            placeholder="At least 10 characters, letters and digits",
            required=True, min_length=10, max_length=64,
        )
        self.add_item(self.password)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        verdict = util.validate_password(str(self.password.value or ""))
        if not verdict.ok:
            await deny(interaction, verdict.message, title="Weak password")
            return
        await self.view._rotate(interaction, str(self.password.value))


class SshKeyModal(discord.ui.Modal):
    def __init__(self, view: PasswordView) -> None:
        super().__init__(title="Install an SSH public key", timeout=300)
        self.view = view
        self.key = discord.ui.TextInput(
            label="Public key (id_ed25519.pub / id_rsa.pub)",
            placeholder="ssh-ed25519 AAAA… you@example",
            required=True, min_length=20, max_length=4000,
            style=discord.TextStyle.paragraph,
        )
        self.user = discord.ui.TextInput(
            label="User inside the server", placeholder="root",
            required=False, max_length=32, default="root",
        )
        self.add_item(self.key)
        self.add_item(self.user)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        view = self.view
        await defer(interaction, ephemeral=True)
        result = await view.services.servers.add_ssh_key(
            view.server, str(self.key.value or "").strip(),
            user=str(self.user.value or "root").strip() or "root",
            actor=interaction.user,
        )
        card = (theme.success("SSH key installed",
                              f"You can now log in as `{self.user.value or 'root'}` "
                              f"without a password.", theme=view.theme)
                if result.ok else
                theme.error("Could not install", result.detail, theme=view.theme))
        await respond(interaction, embed=card, ephemeral=True)


# ═════════════════════════════════════════════════════════════════════════════
# Sharing
# ═════════════════════════════════════════════════════════════════════════════


class ShareView(BaseView):
    """Let a friend see and operate a server (but not destroy it)."""

    def __init__(self, services: Any, author_id: int, server: Dict[str, Any], *,
                 parent: Optional[BaseView] = None, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.server = server
        self.parent = parent

    async def render(self) -> discord.Embed:
        shared = [str(item) for item in (self.server.get("shared_with") or [])]
        card = theme.embed(
            f"👥 Sharing • `{self.server['name']}`",
            "Shared users can start/stop the server, read its stats and use the "
            "console. They **cannot** reinstall, delete it or change the password.",
            "info", theme=self.theme, thumbnail=False,
        )
        if shared:
            lines = [f"<@{item}> — `{item}`" for item in shared[:20]]
            theme.add_field(card, f"Shared with ({len(shared)})", "\n".join(lines), False)
        else:
            theme.add_field(card, "Not shared", "Nobody else has access.", False)
        self.revoke_select.options = options_for(
            [(item, f"Remove {item}", "") for item in shared]
        ) if shared else options_for([("", "Nobody to remove", "")])
        self.revoke_select.disabled = not shared
        return card

    @discord.ui.button(label="Share with…", style=discord.ButtonStyle.success, emoji="➕", row=1)
    async def add(self, interaction: discord.Interaction,
                  button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(ShareModal(self))

    @discord.ui.select(placeholder="Revoke access", min_values=1, max_values=1, row=0)
    async def revoke_select(self, interaction: discord.Interaction,
                            select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        target = str(select.values[0])
        if not target.isdigit():
            await deny(interaction, "There is nobody to remove.", title="Not shared")
            return
        shared = await util.run_blocking(
            self.services.repo.share_server, self.server["name"], target, revoke=True)
        self.server["shared_with"] = shared
        self.services.audit.record("server.unshare", interaction.user,
                                   target=self.server["name"], detail=target)
        await respond(interaction, embed=theme.success(
            "Access revoked", f"<@{target}> can no longer manage this server.",
            theme=self.theme), ephemeral=True)
        await self.refresh()

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


class ShareModal(discord.ui.Modal):
    def __init__(self, view: ShareView) -> None:
        super().__init__(title="Share this server", timeout=300)
        self.view = view
        self.who = discord.ui.TextInput(
            label="Mention or user ID",
            placeholder="@friend or 123456789012345678",
            required=True, max_length=64,
        )
        self.add_item(self.who)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        raw = str(self.who.value or "").strip()
        user_id = "".join(ch for ch in raw if ch.isdigit())
        if not user_id or len(user_id) < 15:
            await deny(interaction, "Mention the user (@name) or paste their 18-digit ID.",
                       title="Who?")
            return
        if user_id == str(interaction.user.id):
            await deny(interaction, "You already own this server.", title="That's you")
            return
        view = self.view
        shared = await util.run_blocking(
            view.services.repo.share_server, view.server["name"], user_id)
        view.server["shared_with"] = shared
        view.services.audit.record("server.share", interaction.user,
                                   target=view.server["name"], detail=user_id)
        guild = interaction.guild
        member = None
        if guild is not None:
            with contextlib.suppress(Exception):
                member = await guild.fetch_member(int(user_id))
        if member is not None:
            with contextlib.suppress(Exception):
                await member.send(embed=theme.info(
                    f"Shared with you • `{view.server['name']}`",
                    f"{interaction.user.mention} gave you access to their server.\n\n"
                    f"Run `{view.config.prefix}manage` to open it.",
                    theme=view.theme))
        await respond(interaction, embed=theme.success(
            "Shared", f"<@{user_id}> can now manage `{view.server['name']}` "
                      f"(except destructive actions).", theme=view.theme), ephemeral=True)
        await view.refresh()


# ═════════════════════════════════════════════════════════════════════════════
# Advanced
# ═════════════════════════════════════════════════════════════════════════════


class AdvancedView(BaseView):
    """Maintenance and premium tools for one server."""

    def __init__(self, services: Any, author_id: int, server: Dict[str, Any], *,
                 parent: Optional[BaseView] = None, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.server = server
        self.parent = parent
        self.entitlement = services.entitlements.for_user(author_id)

    @property
    def name(self) -> str:
        return str(self.server["name"])

    async def render(self) -> discord.Embed:
        card = theme.embed(
            f"⚙️ Advanced • `{self.name}`",
            "Maintenance tools. Premium tools are marked ✨ and are disabled on "
            "your plan.",
            "dark", theme=self.theme, thumbnail=False,
        )
        entitlement = self.entitlement
        rows = [
            ("🔄 Re-apply hardening", "always"),
            ("🔁 Re-create port forwards", "always"),
            ("🧾 Processes", "always"),
            ("🌐 Network info", "always"),
            ("📜 System logs", "always"),
            ("📍 Local IP on node", "always"),
            ("✨ Snapshot", "snapshots"),
            ("✨ Resize", "resize"),
            ("✨ Migrate to another node", "migrate"),
        ]
        theme.add_field(card, "Available here", "\n".join(
            f"{'✅' if flag == 'always' or entitlement.allows(flag) else '🔒'} {label}"
            for label, flag in rows), False)
        snapshots = list((self.server.get("meta") or {}).get("snapshots") or [])
        self.snapshot_select.options = options_for(
            [(item, item, "saved snapshot") for item in snapshots[-20:]]
        ) if snapshots else options_for([("", "No snapshots yet", "")])
        self.snapshot_select.disabled = not snapshots or not entitlement.allows("snapshots")
        self.snapshot.disabled = not entitlement.allows("snapshots")
        self.resize.disabled = not entitlement.allows("resize")
        self.migrate.disabled = not entitlement.allows("migrate")
        if self.services.guard.config.is_staff_id(self.author_id or 0):
            theme.add_field(card, "Staff tools",
                            "Suspend, unsuspend, whitelist and expiration are on the "
                            f"`{self.config.prefix}admin` panel.", False)
        return card

    @discord.ui.button(label="Harden", style=discord.ButtonStyle.secondary, emoji="🛡️", row=1)
    async def harden(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        node = self.services.cluster.get(self.server.get("node", ""))
        if node is None or not node.healthy:
            await respond(interaction, embed=theme.error(
                "Node offline", "That node is not reachable right now.", theme=self.theme),
                ephemeral=True)
            return
        driver = self.services.cluster.driver_for(node)
        blueprint = ServerBlueprint.from_row(self.server)
        if _kind(self.server) is Virtualisation.LXC and hasattr(driver, "_harden"):
            binary = await driver.lxc_binary() if hasattr(driver, "lxc_binary") else "lxc"
            await driver._harden(binary, blueprint)
            card = theme.success(
                "Hardening re-applied",
                "The unprivileged profile, syscall filters, device limits and process "
                "cap were written to the container again.", theme=self.theme)
        else:
            card = theme.info("Nothing to do",
                              "The hardening profile applies to LXC servers only. "
                              "KVM guests are isolated by the hypervisor.",
                              theme=self.theme)
        self.services.audit.record("server.harden", interaction.user, target=self.name)
        await respond(interaction, embed=card, ephemeral=True)

    @discord.ui.button(label="Forwards", style=discord.ButtonStyle.secondary, emoji="🔁", row=1)
    async def forwards(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        made = await self.services.ports.rebuild_for(self.server, actor=interaction.user)
        await respond(interaction, embed=(
            theme.success("Forwards re-created", "\n".join(f"`{item}`" for item in made),
                          theme=self.theme) if made else
            theme.info("Nothing to do", "This server has no stored forwards.",
                       theme=self.theme)), ephemeral=True)

    @discord.ui.button(label="Processes", style=discord.ButtonStyle.secondary, emoji="🧾", row=1)
    async def processes(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        node = self.services.cluster.get(self.server.get("node", ""))
        if node is None or not node.healthy:
            await respond(interaction, embed=theme.error("Node offline", "", theme=self.theme),
                          ephemeral=True)
            return
        driver = self.services.cluster.driver_for(node)
        result = await driver.processes(self.name, _kind(self.server))
        await respond(interaction, embed=theme.embed(
            f"🧾 Processes • `{self.name}`",
            theme.code(result.stdout or result.detail, language=""),
            "dark", theme=self.theme, thumbnail=False), ephemeral=True)

    @discord.ui.button(label="Network", style=discord.ButtonStyle.secondary, emoji="🌐", row=1)
    async def network(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        result = await self.services.servers.execute(self.server,
                                                     "ip -brief addr; echo '---'; ip route",
                                                     actor=interaction.user)
        await respond(interaction, embed=theme.embed(
            f"🌐 Network • `{self.name}`",
            theme.code(result.stdout or result.detail),
            "network", theme=self.theme, thumbnail=False), ephemeral=True)

    @discord.ui.button(label="Logs", style=discord.ButtonStyle.secondary, emoji="📜", row=1)
    async def logs(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        node = self.services.cluster.get(self.server.get("node", ""))
        if node is None or not node.healthy:
            await respond(interaction, embed=theme.error("Node offline", "", theme=self.theme),
                          ephemeral=True)
            return
        driver = self.services.cluster.driver_for(node)
        result = await driver.logs(self.name, _kind(self.server), lines=40)
        await respond(interaction, embed=theme.embed(
            f"📜 System logs • `{self.name}`",
            theme.code(result.stdout or result.detail),
            "dark", theme=self.theme, thumbnail=False), ephemeral=True)

    @discord.ui.button(label="Local IP", style=discord.ButtonStyle.secondary, emoji="📍", row=1)
    async def local_ip(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        result = await self.services.servers.local_ip(self.server)
        data = result.data or {}
        card = theme.embed(
            f"📍 Addresses • `{self.name}`",
            ("The address the **node** uses to reach your server, and the node's own "
             "Tailscale address." if result.ok else result.detail),
            "network" if result.ok else "danger", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Server (local on node)",
                        util.inline(data.get("guest_ip") or "—"), True)
        theme.add_field(card, "Node address", util.inline(data.get("node_ip") or "—"), True)
        theme.add_field(card, "Node local IP",
                        util.inline(data.get("node_local_ip") or "—"), True)
        theme.add_field(card, "Transport",
                        "🔒 Tailscale (no public IPv4 needed)"
                        if data.get("node_tailscale") else "LAN / public", True)
        await respond(interaction, embed=card, ephemeral=True)

    @discord.ui.button(label="Snapshot", style=discord.ButtonStyle.secondary, emoji="📸", row=2)
    async def snapshot(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("snapshots"):
            await deny(interaction, "Snapshots are a premium feature on your plan.",
                       title="Plan upgrade needed")
            return
        await interaction.response.send_modal(SnapshotModal(self))

    @discord.ui.select(placeholder="Restore a snapshot", min_values=1, max_values=1, row=2)
    async def snapshot_select(self, interaction: discord.Interaction,
                              select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        label = str(select.values[0])
        if not label:
            await deny(interaction, "There are no snapshots to restore.", title="None saved")
            return
        confirmed = await confirm_action(
            interaction, self.services,
            title=f"Restore `{label}`?",
            detail=f"`{self.name}` will be rolled back to that snapshot. "
                   f"Everything written since then is lost.",
            confirm_label="Restore", emoji="⏪",
        )
        if not confirmed:
            return
        await defer(interaction, ephemeral=True)
        result = await self.services.servers.restore(self.server, label, actor=interaction.user)
        await respond(interaction, embed=(
            theme.success("Snapshot restored", result.message, theme=self.theme)
            if result.ok else
            theme.error("Restore failed", result.detail, theme=self.theme)), ephemeral=True)

    @discord.ui.button(label="Resize", style=discord.ButtonStyle.secondary, emoji="🎚️", row=2)
    async def resize(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("resize"):
            await deny(interaction, "Resizing is a premium feature on your plan.",
                       title="Plan upgrade needed")
            return
        await interaction.response.send_modal(ResizeModal(self))

    @discord.ui.button(label="Migrate", style=discord.ButtonStyle.secondary, emoji="🚚", row=2)
    async def migrate(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("migrate"):
            await deny(interaction, "Migration is a premium feature on your plan.",
                       title="Plan upgrade needed")
            return
        view = MigrateView(self.services, interaction.user.id, dict(self.server), parent=self)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=3)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


class SnapshotModal(discord.ui.Modal):
    def __init__(self, view: AdvancedView) -> None:
        super().__init__(title="Create a snapshot", timeout=300)
        self.view = view
        self.label = discord.ui.TextInput(
            label="Snapshot label", placeholder="before-upgrade",
            required=False, max_length=24,
        )
        self.add_item(self.label)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        view = self.view
        await defer(interaction, ephemeral=True)
        result = await view.services.servers.snapshot(
            view.server, str(self.label.value or "").strip(), actor=interaction.user)
        if result.ok:
            view.server = await _server_row(view.services, view.name) or view.server
        await respond(interaction, embed=(
            theme.success("Snapshot created", result.message, theme=view.theme)
            if result.ok else
            theme.error("Snapshot failed", result.detail, theme=view.theme)), ephemeral=True)
        await view.refresh()


class ResizeModal(discord.ui.Modal):
    def __init__(self, view: AdvancedView) -> None:
        super().__init__(title=f"Resize • {view.name}", timeout=300)
        self.view = view
        entitlement = view.entitlement
        self.ram = discord.ui.TextInput(
            label=f"RAM in MB (max {entitlement.ram_mb})",
            default=str(view.server.get("ram_mb", 1024)), required=False, max_length=7)
        self.vcpu = discord.ui.TextInput(
            label=f"vCPU (max {entitlement.vcpu})",
            default=str(view.server.get("vcpu", 1)), required=False, max_length=4)
        self.disk = discord.ui.TextInput(
            label=f"Disk in GB (max {entitlement.disk_gb})",
            default=str(view.server.get("disk_gb", 10)), required=False, max_length=7)
        for child in (self.ram, self.vcpu, self.disk):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        view = self.view
        try:
            ram_mb = int(str(self.ram.value or 0) or 0)
            vcpu = int(str(self.vcpu.value or 0) or 0)
            disk_gb = int(str(self.disk.value or 0) or 0)
        except ValueError:
            await deny(interaction, "Enter whole numbers only.", title="Invalid specs")
            return
        await defer(interaction, ephemeral=True)
        result = await view.services.servers.resize(
            view.server, ram_mb=ram_mb, vcpu=vcpu, disk_gb=disk_gb, actor=interaction.user)
        if result.ok:
            view.server = await _server_row(view.services, view.name) or view.server
        await respond(interaction, embed=(
            theme.success("Resized", result.message, theme=view.theme)
            if result.ok else
            theme.error("Resize failed", result.detail, theme=view.theme)), ephemeral=True)
        await view.refresh()


class MigrateView(BaseView):
    """Pick a destination node and move the server there."""

    def __init__(self, services: Any, author_id: int, server: Dict[str, Any], *,
                 parent: Optional[BaseView] = None, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.server = server
        self.parent = parent
        self.target = ""

    async def render(self) -> discord.Embed:
        kind = _kind(self.server)
        card = theme.warning(
            f"🚚 Migrate `{self.server['name']}`",
            "The server is **rebuilt on another node**. Files are not copied: this "
            "gives you a clean install of the same size on healthier hardware.",
            theme=self.theme,
        )
        theme.add_field(card, "Current node", util.inline(self.server.get("node")), True)
        theme.add_field(card, "Destination", util.inline(self.target or "—"), True)
        options = [
            (node.name, f"{node.pill.split()[0]} {node.name}",
             f"{node.load.score:.0f}% load • {node.region or 'no region'}")
            for node in self.services.cluster.candidates(kind)
            if node.name != self.server.get("node")
        ]
        self.node_select.options = options_for(options) if options else \
            options_for([("", "No other node available", "")])
        self.node_select.disabled = not options
        self.go.disabled = not self.target
        return card

    @discord.ui.select(placeholder="Choose a destination node", min_values=1, max_values=1, row=0)
    async def node_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.target = str(select.values[0])
        await self.refresh(interaction)

    @discord.ui.button(label="Migrate now", style=discord.ButtonStyle.danger, emoji="🚚", row=1)
    async def go(self, interaction: discord.Interaction,
                 button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction, policy="provision"):
            return
        if not self.target:
            await deny(interaction, "Pick a destination node first.", title="No node")
            return
        confirmed = await confirm_action(
            interaction, self.services,
            title=f"Move `{self.server['name']}` to `{self.target}`?",
            detail="The server is destroyed on the old node and rebuilt on the new one. "
                   "**Files are not copied.** Port forwards are re-created automatically.",
            confirm_label="Migrate", emoji="🚚",
        )
        if not confirmed:
            return
        panel = ProgressPanel(
            self.services, interaction, f"Migrating `{self.server['name']}`",
            ["Snapshot the configuration", "Build on the destination node",
             "Destroy the old instance", "Re-create port forwards", "First health check"],
            subtitle=f"→ `{self.target}`", colour="node",
        )
        await panel.start()
        await panel.step(1, "running")
        result = await self.services.servers.migrate(self.server, self.target,
                                                     actor=interaction.user)
        await panel.step(1, "done" if result.ok else "failed", result.detail[:80])
        await panel.finish(embed=(
            theme.success("Migration complete",
                          f"`{self.server['name']}` now lives on `{self.target}`.",
                          theme=self.theme)
            if result.ok else
            theme.error("Migration failed", result.detail, theme=self.theme)))

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


# ═════════════════════════════════════════════════════════════════════════════
# Exec modal
# ═════════════════════════════════════════════════════════════════════════════


class ExecModal(discord.ui.Modal):
    """Run one command inside the server and show the output."""

    def __init__(self, view: ManageView) -> None:
        super().__init__(title=f"Run a command • {view.name}", timeout=300)
        self.view = view
        self.command = discord.ui.TextInput(
            label="Command",
            placeholder="apt update && apt upgrade -y",
            required=True, max_length=1800,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.command)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        view = self.view
        command = str(self.command.value or "").strip()
        await defer(interaction, ephemeral=True)
        result = await view.services.servers.execute(view.server, command,
                                                     actor=interaction.user)
        body = result.stdout or result.stderr or result.detail
        card = theme.embed(
            f"⌨️ `{util.truncate(command, 60)}`",
            theme.code(body, limit=1200) if body.strip() else "*(no output)*",
            "success" if result.ok else "danger", theme=view.theme, thumbnail=False,
        )
        theme.add_field(card, "Exit code", util.inline(result.code), True)
        theme.add_field(card, "Took", util.inline(util.format_duration(result.seconds)), True)
        await respond(interaction, embed=card, ephemeral=True)


# ═════════════════════════════════════════════════════════════════════════════
# Live panel
# ═════════════════════════════════════════════════════════════════════════════


class LiveServerPanel(LivePanel):
    """Auto-refreshing statistics with a usage sparkline."""

    def __init__(self, services: Any, author_id: int, server: Dict[str, Any], *,
                 interval: float = 20.0, timeout: int = 900) -> None:
        super().__init__(services, author_id, interval=interval, lock=True, timeout=timeout)
        self.server = server
        self.history: List[Dict[str, float]] = []

    @property
    def name(self) -> str:
        return str(self.server["name"])

    async def render(self) -> discord.Embed:
        info = await self.services.servers.info(self.server)
        scope = f"server:{self.name}"
        await util.run_blocking(
            self.services.repo.snapshot, scope,
            cpu=info.cpu, ram=info.ram_percent, disk=info.disk_percent,
            net_in=info.net_in, net_out=info.net_out,
        )
        rows = await util.run_blocking(self.services.repo.history, scope, limit=40)
        card = theme.embed(
            f"📈 `{self.name}` • live",
            f"{theme.pill(info.state)} • refreshing every {self.interval:.0f}s • "
            f"tick {self.ticks}",
            "info", theme=self.theme, thumbnail=False,
        )
        if rows:
            cpu = [float(row.get("cpu") or 0) for row in rows]
            ram = [float(row.get("ram") or 0) for row in rows]
            net = [float(row.get("net_out") or 0) for row in rows]
            card.add_field(name="CPU load",
                           value=f"{theme.trend(cpu)} `{cpu[-1]:.0f}%`", inline=False)
            card.add_field(name="Memory",
                           value=f"{theme.trend(ram)} `{ram[-1]:.0f}%`", inline=False)
            card.add_field(name="Network out",
                           value=f"{theme.trend(net)} `{util.format_bytes(net[-1])}/s`",
                           inline=False)
            card.add_field(name="Disk",
                           value=theme.meter(info.disk_percent), inline=False)
        else:
            card.add_field(name="CPU", value=theme.meter(info.cpu / 100), inline=False)
            card.add_field(name="Memory", value=theme.meter(info.ram_percent), inline=False)
        theme.add_field(card, "Uptime", util.format_duration(info.uptime_seconds), True)
        theme.add_field(card, "Address", util.inline(info.ipv4 or "—"), True)
        return card


__all__ = [
    "AdvancedView", "ExecModal", "LiveServerPanel", "ManageView", "MigrateView",
    "PasswordModal", "PasswordView", "PortModal", "PortsView", "ResizeModal", "ShareModal",
    "ShareView", "SnapshotModal", "SshKeyModal",
]
