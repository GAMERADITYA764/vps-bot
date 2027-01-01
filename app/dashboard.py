"""
Dashboard keeper
================

Owns the **one** persistent dashboard message that lives in the channel named by
``DASHBOARD_CHANNEL_ID``.

Why a separate module instead of letting the view do it
-------------------------------------------------------
A channel-resident panel has problems a normal command panel does not:

* it must survive a bot restart (so the channel id and message id are stored in
  the database, not in memory),
* it must come back if somebody deletes it,
* it must not be posted twice when two shards or two ``!dashboard`` calls race,
* and it should react **immediately** when a node flips online/offline instead of
  waiting for the next timer tick.

:class:`DashboardService` handles all four.  The rendering itself stays in
:class:`app.views.dashboard.DashboardPanel`.

It also exposes :meth:`snapshot`, the same data as a plain dict, which the web
dashboard (``/api/cluster``) and the log channel use — one source of truth for
"how is the cluster doing right now".
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Dict, List, Optional

import discord

from . import theme, util
from .cluster import Node, NodeStatus
from .views.dashboard import DashboardPanel

LOGGER = logging.getLogger("dashboard")

CHANNEL_KEY = "dashboard.channel_id"
MESSAGE_KEY = "dashboard.message_id"


class DashboardService:
    """Keeps a single live dashboard message alive in one channel."""

    def __init__(self, bot: Any, services: Any) -> None:
        self.bot = bot
        self.services = services
        self.config = services.config
        self.panel: Optional[DashboardPanel] = None
        self.message: Optional[discord.Message] = None
        self.channel: Optional[discord.TextChannel] = None
        self._watchdog: Optional[asyncio.Task] = None
        self._install_lock = asyncio.Lock()
        self._stopping = False
        self.posts = 0
        self.repairs = 0

    # ── configuration ────────────────────────────────────────────────────────
    @property
    def enabled(self) -> bool:
        return bool(self.config.dashboard_enabled)

    @property
    def channel_id(self) -> int:
        stored = self.services.repo.setting(CHANNEL_KEY)
        try:
            value = int(stored or 0)
        except (TypeError, ValueError):
            value = 0
        return value or int(self.config.dashboard_channel_id or 0)

    @property
    def message_id(self) -> int:
        stored = self.services.repo.setting(MESSAGE_KEY)
        try:
            return int(stored or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def refresh(self) -> int:
        return max(5, int(self.config.dashboard_refresh or 20))

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def start(self) -> bool:
        """Restore the saved dashboard, or install a fresh one."""
        if not self.enabled:
            LOGGER.info("dashboard disabled (DASHBOARD_ENABLED=false)")
            return False
        self._stopping = False
        # React to node state changes instantly instead of on the next tick.
        self.services.cluster.on_status_change(self._on_status_change)
        restored = await self.restore()
        if not restored:
            restored = await self.install()
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = asyncio.create_task(self._watch(), name="dashboard-watchdog")
        return restored

    async def stop(self) -> None:
        """Stop refreshing.  The message itself is left in the channel."""
        self._stopping = True
        if self._watchdog is not None:
            self._watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._watchdog
            self._watchdog = None
        if self.panel is not None:
            with contextlib.suppress(Exception):
                await self.panel.close(disable=False)
            self.panel = None
        self.message = None

    async def restore(self) -> bool:
        """Re-attach to the message saved before the last restart."""
        channel = await self._resolve_channel()
        if channel is None:
            return False
        message_id = self.message_id
        if not message_id:
            return False
        try:
            message = await channel.fetch_message(message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            LOGGER.info("saved dashboard message %s is gone (%s)", message_id, exc)
            return False
        self.channel = channel
        self.message = message
        self.panel = DashboardPanel(self.services, self.bot, interval=self.refresh)
        self.panel.message = message
        # Re-attach the buttons: a message that survived a restart has no live
        # view object, so its buttons would be dead without this.
        self.bot.add_view(self.panel, message_id=message_id)
        with contextlib.suppress(Exception):
            await self.panel.refresh()
        await self.panel.start()
        LOGGER.info("dashboard restored in #%s (message %s)", channel, message_id)
        return True

    async def install(self, channel: Optional[discord.abc.Messageable] = None, *,
                      force: bool = False) -> bool:
        """Post a fresh dashboard, removing any previous one first."""
        async with self._install_lock:
            target = channel or await self._resolve_channel()
            if target is None:
                LOGGER.warning("no dashboard channel — set DASHBOARD_CHANNEL_ID in .env")
                return False
            if force:
                await self._delete_existing()
            await self.stop_panel_only()
            self.channel = target
            self.panel = DashboardPanel(self.services, self.bot, interval=self.refresh)
            card = await self.panel.render()
            try:
                self.message = await target.send(embed=card, view=self.panel)
            except (discord.Forbidden, discord.HTTPException) as exc:
                LOGGER.error("could not post the dashboard in #%s: %s", target, exc)
                self.panel = None
                self.message = None
                return False
            self.panel.message = self.message
            self.posts += 1
            await util.run_blocking(self.services.repo.set_setting, CHANNEL_KEY,
                                    str(getattr(target, "id", 0)))
            await util.run_blocking(self.services.repo.set_setting, MESSAGE_KEY,
                                    str(self.message.id))
            with contextlib.suppress(discord.Forbidden, discord.HTTPException, Exception):
                await self.message.pin(reason="Live cluster dashboard")
            with contextlib.suppress(Exception):
                await self.panel.start()
            LOGGER.info("dashboard posted in #%s (message %s)", target, self.message.id)
            return True

    async def relocate(self, channel: discord.abc.Messageable) -> bool:
        """Move the dashboard to another channel (``!dashboard here``)."""
        await self._delete_existing()
        return await self.install(channel, force=False)

    async def refresh_now(self) -> None:
        """Force an immediate re-render (used after a node change or a deploy)."""
        if self.panel is not None:
            with contextlib.suppress(Exception):
                await self.panel.refresh()

    # ── internals ────────────────────────────────────────────────────────────
    async def _resolve_channel(self) -> Optional[discord.TextChannel]:
        channel_id = self.channel_id
        if not channel_id:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            with contextlib.suppress(discord.HTTPException, Exception):
                channel = await self.bot.fetch_channel(channel_id)
        if channel is None:
            LOGGER.warning("dashboard channel %s is not reachable "
                           "(missing ID, or the bot cannot see it)", channel_id)
            return None
        return channel

    async def _delete_existing(self) -> None:
        channel = await self._resolve_channel()
        message_id = self.message_id
        if channel is None or not message_id:
            return
        with contextlib.suppress(discord.NotFound, discord.Forbidden, discord.HTTPException,
                                    Exception):
            old = await channel.fetch_message(message_id)
            await old.delete()
        await util.run_blocking(self.services.repo.set_setting, MESSAGE_KEY, "0")

    async def stop_panel_only(self) -> None:
        if self.panel is not None:
            with contextlib.suppress(Exception):
                await self.panel.close(disable=False)
            self.panel = None
        self.message = None

    async def _watch(self) -> None:
        """Re-post the dashboard if it disappears, and prune expired tokens."""
        interval = max(30, self.refresh * 3)
        while not self._stopping:
            await asyncio.sleep(interval)
            if self._stopping:
                break
            with contextlib.suppress(Exception):
                await self._tick_maintenance()

    async def _tick_maintenance(self) -> None:
        # 1. the dashboard message itself (only when a channel is configured)
        if self.enabled and self.channel_id:
            alive = False
            if self.panel is not None and self.message is not None:
                channel = self.message.channel
                try:
                    await channel.fetch_message(self.message.id)
                    alive = True
                except discord.NotFound:
                    alive = False
                except (discord.Forbidden, discord.HTTPException, Exception):
                    # Transient network/rate-limit error: assume still alive so we never duplicate.
                    alive = True
            if not alive:
                self.repairs += 1
                LOGGER.info("dashboard message missing — re-posting (repair %s)", self.repairs)
                await self.install(force=True)
                return
        # 2. housekeeping that belongs on a slow timer rather than its own loop
        with contextlib.suppress(Exception):
            web = getattr(self.services, "web_console", None)
            if web is not None:
                await web.purge()
        with contextlib.suppress(Exception):
            await util.run_blocking(self.services.repo.db.prune_backups, 5)

    async def _on_status_change(self, node: Node, status: NodeStatus) -> None:
        """A node flipped state: refresh the board and tell the log channel."""
        with contextlib.suppress(Exception):
            await self.refresh_now()
        channel_id = int(self.config.log_channel_id or 0)
        if not channel_id:
            return
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            with contextlib.suppress(discord.HTTPException, Exception):
                channel = await self.bot.fetch_channel(channel_id)
        if channel is None:
            return
        if status in (NodeStatus.ONLINE, NodeStatus.DEGRADED):
            card = theme.success(
                f"🖧 `{node.name}` is back",
                f"{node.pill} • latency `{node.latency_ms:.0f} ms` • "
                f"{node.servers} server(s)\n\n-# {self.services.cluster.health_line()}",
                theme=self.services.theme,
            )
        else:
            card = theme.error(
                f"🖧 `{node.name}` went offline",
                f"{node.pill} • {node.failures} failed check(s) in a row\n"
                f"-# {node.note or 'no reason reported'}\n\n"
                f"Servers on it are unreachable until it returns. "
                f"-# {self.services.cluster.health_line()}",
                theme=self.services.theme,
            )
        with contextlib.suppress(discord.Forbidden, discord.HTTPException, Exception):
            await channel.send(embed=card)

    # ── data for the web dashboard / log channel ─────────────────────────────
    async def snapshot(self) -> Dict[str, Any]:
        """The dashboard as plain data (used by ``/api/cluster`` and alerts)."""
        overview = await util.run_blocking(self.services.nodes.overview)
        all_servers = await util.run_blocking(self.services.repo.all_servers)
        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for srv in all_servers:
            nkey = str(srv.get("node") or "")
            by_node.setdefault(nkey, []).append({
                "name": str(srv.get("name") or ""),
                "kind": str(srv.get("kind") or "lxc"),
                "status": str(srv.get("status") or "unknown"),
                "os": str(srv.get("os") or ""),
                "ram_mb": int(srv.get("ram_mb") or 0),
                "vcpu": int(srv.get("vcpu") or 0),
                "disk_gb": int(srv.get("disk_gb") or 0),
            })
        cluster = self.services.cluster
        nodes: List[Dict[str, Any]] = []
        for node in cluster.nodes:
            nodes.append({
                "name": node.name,
                "host": node.host,
                "status": node.status.value,
                "online": node.online,
                "usable": node.usable,
                "latency_ms": round(node.latency_ms, 1),
                "driver": node.driver,
                "region": node.region,
                "group": node.group,
                "types": [t.value for t in node.types],
                "tailscale": node.is_tailscale,
                "servers": node.servers,
                "lxc": node.lxc_servers,
                "kvm": node.kvm_servers,
                "max_servers": node.max_servers,
                "capacity_left": node.capacity_left if node.max_servers else None,
                "maintenance": self.services.nodes.is_maintenance(node.name),
                "cpu": round(float(node.load.cpu or 0), 1),
                "ram": round(float(node.load.ram or 0), 1),
                "ram_used_mb": int(node.load.ram_used_mb or 0),
                "ram_total_mb": int(node.load.ram_total_mb or 0),
                "disk": round(float(node.load.disk or 0), 1),
                "disk_used_gb": round(float(node.load.disk_used_gb or 0), 1),
                "disk_total_gb": round(float(node.load.disk_total_gb or 0), 1),
                "net_in": round(float(node.load.net_in or 0), 1),
                "net_out": round(float(node.load.net_out or 0), 1),
                "uptime": util.format_duration(node.load.uptime_seconds),
                "checked_at": node.checked_at.isoformat() if node.checked_at else None,
                "note": node.note,
                "active_servers": by_node.get(node.name, []),
            })
        history = await util.run_blocking(self.services.repo.history, "cluster", limit=48)
        return {
            "branding": {
                "name": self.config.branding.name,
                "tagline": self.config.branding.tagline,
                "version": self.config.branding.version,
                "credit": self.config.branding.credit,
                "developer": self.config.branding.developer,
                "website": self.config.branding.website,
                "support_url": self.config.branding.support_url,
                "colours": {key: f"#{value:06X}"
                            for key, value in theme.Theme(self.config).colours.items()},
            },
            "mode": {"value": self.config.mode.value, "label": self.config.mode.label,
                     "emoji": self.config.mode.emoji},
            "maintenance_mode": bool(self.config.maintenance_mode),
            "maintenance_reason": self.config.maintenance_reason,
            "nodes": nodes,
            "totals": {
                "online": int(overview.get("online", 0)),
                "nodes": int(overview.get("total_nodes", 0)),
                "servers": int(overview.get("servers", 0)),
                "running": int(overview.get("running", 0)),
                "suspended": int(overview.get("suspended", 0)),
                "users": int(overview.get("users", 0)),
                "forwards": int(overview.get("forwards", 0)),
                "capacity": cluster.total_capacity,
            },
            "load": {
                "cpu": float(overview.get("average_cpu", 0) or 0),
                "ram": float(overview.get("average_ram", 0) or 0),
                "disk": float(overview.get("average_disk", 0) or 0),
            },
            "tailscale_coverage": float(overview.get("tailscale_coverage", 0) or 0),
            "simulated": bool(overview.get("simulated")),
            "checks_run": int(overview.get("checks_run", 0) or 0),
            "last_check": overview.get("last_check"),
            "health_line": overview.get("health_line") or cluster.health_line(),
            "bot": {
                "uptime_seconds": (util.utcnow() - self.services.started_at).total_seconds(),
                "gateway_ms": round(float(getattr(self.bot, "latency", 0) or 0) * 1000, 1),
                "guilds": len(getattr(self.bot, "guilds", []) or []),
                "users": len(getattr(self.bot, "users", []) or []),
                "commands": len(getattr(self.bot, "commands", []) or []),
            },
            "history": [{"ts": row.get("ts"), "cpu": row.get("cpu"), "ram": row.get("ram"),
                         "disk": row.get("disk")} for row in history],
            "dashboard": {"posts": self.posts, "repairs": self.repairs,
                          "refresh": self.refresh, "channel_id": self.channel_id,
                          "message_id": self.message_id},
            "generated_at": util.utcnow().isoformat(timespec="seconds"),
        }


__all__ = ["DashboardService", "CHANNEL_KEY", "MESSAGE_KEY"]
