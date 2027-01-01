"""
The bot
=======

:class:`HostingBot` is the only object that knows about *everything*: it owns the
service container, the theme, the help registry, the dashboard keeper, the web
console and the background loops.  Cogs and views reach the rest of the system
through it, which is why they stay short.

Startup order (``setup_hook``)
------------------------------
1. attach the resolved theme to the services so views can render immediately,
2. load the cogs — :func:`app.commands.load_cogs` drops every command that
   belongs to an inactive operating mode,
3. build the help registry from the commands that survived,
4. start the :class:`~app.cluster.ClusterManager` health loop,
5. post or restore the live dashboard,
6. start the optional web console / dashboard HTTP server,
7. start the maintenance loops (expiry, invite bonus, presence rotation),
8. sync the slash tree (guild-scoped when ``GUILD_ID`` is set, so it is instant).

Shutdown is symmetric: dashboard → web console → cluster → database.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import platform
import sys
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands, tasks

from . import theme, util
from .commands import load_cogs, sync_slash
from .config import Config, HostingMode
from .dashboard import DashboardService
from .services import Services
from .views.help import REGISTRY, HelpRegistry, build_default_registry

LOGGER = logging.getLogger("bot")

#: Presence rotation shown in the member list. ``{prefix}``, ``{servers}``,
#: ``{nodes}`` and ``{host}`` are filled in on every rotation.
PRESENCE_LINES: List[Dict[str, Any]] = [
    {"type": discord.ActivityType.playing, "text": "{host} • LXC + KVM"},
    {"type": discord.ActivityType.watching, "text": "{nodes} node(s) • {servers} VPS live"},
    {"type": discord.ActivityType.playing, "text": "{prefix}deploy • {prefix}help"},
    {"type": discord.ActivityType.watching, "text": "🛡️ Secure Agent Mesh"},
]


def make_intents(config: Config) -> discord.Intents:
    """The smallest intent set that still supports every feature.

    ``message_content`` is required because the bot is prefix-driven;
    ``members`` is required to see the staff role and to track invites.  Both
    are privileged and must be enabled in the developer portal — ``main.py``
    says so loudly when Discord rejects the connection.
    """
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    intents.guilds = True
    intents.invites = config.mode is HostingMode.INVITE
    return intents


def make_prefix(config: Config) -> Any:
    """Prefix callable: the configured prefix, or a mention."""
    prefix = config.prefix or "!"

    async def resolve(bot: commands.Bot, message: discord.Message) -> List[str]:
        mentions = [f"<@{bot.user.id}> ", f"<@!{bot.user.id}> "] if bot.user else []
        return mentions + [prefix, prefix.lower(), prefix.upper()]

    return resolve


class HostingBot(commands.Bot):
    """The hosting control bot."""

    def __init__(self, config: Config, *, services: Optional[Services] = None) -> None:
        super().__init__(
            command_prefix=make_prefix(config),
            intents=make_intents(config),
            help_command=None,          # replaced by the registry-driven panel
            case_insensitive=True,
            max_messages=512,
            activity=discord.Activity(type=discord.ActivityType.watching,
                                      name=f"{config.prefix}help • starting…"),
        )
        self.config = config
        self.services = services or Services(config)
        self.theme = self.services.theme
        self.help_registry: HelpRegistry = REGISTRY
        self.dashboard = DashboardService(self, self.services)
        self.web_console: Any = None
        self.load_report: Dict[str, Any] = {}
        self._invite_cache: Dict[int, Dict[str, int]] = {}
        self._started_at = util.utcnow()

    # ── helpers used across the codebase ─────────────────────────────────────
    def build_help_registry(self, config: Optional[Config] = None) -> HelpRegistry:
        """(Re)build the help registry for a configuration."""
        registry = build_default_registry(config or self.config)
        # Keep the process-wide default in step so views that fall back to
        # ``help.REGISTRY`` (a panel restored after a restart) show the same set.
        REGISTRY.replace_with(registry)
        return registry

    @property
    def mode(self) -> HostingMode:
        return self.config.mode

    async def reload_mode_cogs(self) -> Dict[str, Any]:
        """Swap mode-specific cogs live when OPERATING_MODE changes."""
        from .commands import reload_mode_cogs

        report = await reload_mode_cogs(self)
        self._last_mode = self.config.mode
        return report

    def uptime(self) -> str:
        return util.format_duration((util.utcnow() - self._started_at).total_seconds())

    async def log_channel(self) -> Optional[discord.TextChannel]:
        channel_id = int(self.config.log_channel_id or 0)
        if not channel_id:
            return None
        channel = self.get_channel(channel_id)
        if channel is None:
            with contextlib.suppress(discord.HTTPException, Exception):
                channel = await self.fetch_channel(channel_id)
        return channel

    async def announce(self, card: discord.Embed) -> None:
        """Send a card to the staff log channel, if one is configured."""
        channel = await self.log_channel()
        if channel is None:
            return
        with contextlib.suppress(discord.Forbidden, discord.HTTPException, Exception):
            await channel.send(embed=card)

    # ── startup ──────────────────────────────────────────────────────────────
    async def setup_hook(self) -> None:
        self.services.theme = theme.Theme(self.config)
        self.theme = self.services.theme

        # 1. commands, filtered by the active operating mode
        self.load_report = await load_cogs(self)
        self._last_mode = self.config.mode

        def _on_config_reload(cfg: Config) -> None:
            if cfg.mode != getattr(self, "_last_mode", cfg.mode):
                self._last_mode = cfg.mode
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.reload_mode_cogs())
                except RuntimeError:
                    pass

        self.config.on_reload(_on_config_reload)

        # 2. help registry built from what survived
        self.help_registry = self.build_help_registry(self.config)

        # 3. cluster health loop (simulated by default)
        self.services.start()

        # 4. web console / dashboard HTTP server (optional)
        await self._start_web()

        # 5. background maintenance
        self.expiry_loop.start()
        self.invite_loop.start()
        self.presence_loop.start()
        self.snapshot_loop.start()

        # 6. slash commands — only once Discord knows which application we are
        if self.application_id:
            count, scope = await sync_slash(self)
            LOGGER.info("synced %s slash command(s) (%s)", count, scope)
        else:
            LOGGER.info("slash sync skipped (no application id — offline assembly)")

        # 7. the live dashboard, last, so it renders with everything running
        await self.dashboard.start()

        LOGGER.info(
            "%s v%s ready • %s mode • %s node(s) • %s prefix command(s) • "
            "%s hidden by mode",
            self.config.branding.name, self.config.branding.version, self.config.mode.label,
            len(self.services.cluster),
            sum(entry["commands"] for entry in self.load_report.get("loaded", [])),
            len(self.load_report.get("hidden", [])),
        )

    async def _start_web(self) -> None:
        """Start the web console and web dashboard when either is enabled."""
        if not (self.config.web_console_enabled or self.config.dashboard_web):
            return
        try:
            from .webconsole import WebConsole
        except ImportError as exc:  # pragma: no cover - aiohttp missing
            LOGGER.warning("web layer unavailable (%s) — Discord-only mode", exc)
            return
        console = WebConsole(self.services, self.config)
        console.dashboard = self.dashboard
        self.web_console = console
        self.services.web_console = console
        started = await console.start()
        if started:
            LOGGER.info("web console + dashboard on %s", console.base_url)

    # ── events ───────────────────────────────────────────────────────────────
    async def on_ready(self) -> None:
        config = self.config
        cluster = self.services.cluster
        LOGGER.info("─" * 62)
        LOGGER.info(" %s v%s", config.branding.name, config.branding.version)
        LOGGER.info(" %s", config.branding.credit)
        LOGGER.info(" logged in as %s (%s)", self.user, self.user.id if self.user else "?")
        LOGGER.info(" mode %s • prefix %r • %s guild(s)", config.mode.label, config.prefix,
                    len(self.guilds))
        LOGGER.info(" cluster %s", cluster.health_line())
        LOGGER.info(" commands %s prefix / %s slash", len(self.commands),
                    len(self.tree.get_commands()))
        LOGGER.info(" python %s • discord.py %s • %s", platform.python_version(),
                    discord.__version__, sys.platform)
        LOGGER.info("─" * 62)
        if not getattr(self, "_emojis_synced", False):
            self._emojis_synced = True
            try:
                from .emojis import sync_application_emojis
                await sync_application_emojis(self, config)
                self.theme.emojis.update(config.branding.emojis)
            except Exception as exc:
                LOGGER.warning("Emoji sync skipped: %s", exc)
        await self.announce(theme.embed(
            f"🟢 {config.branding.name} is online",
            f"-# v{config.branding.version}\n"
            f"-# {cluster.health_line()}",
            "success", theme=self.theme))

    async def on_command_error(self, ctx: commands.Context, error: Exception) -> None:
        """Fallback for errors no cog handled (unknown command, global checks)."""
        if isinstance(error, commands.CommandNotFound):
            suggestion = self._suggest(str(ctx.invoked_with or ""))
            if suggestion:
                with contextlib.suppress(discord.HTTPException, Exception):
                    await ctx.reply(embed=theme.info(
                        f"Unknown command `{ctx.prefix}{ctx.invoked_with}`",
                        f"Did you mean `{ctx.prefix}{suggestion}`?\n\n"
                        f"-# Press **Help** on the dashboard, or run "
                        f"`{ctx.prefix}help` to browse every command.",
                        theme=self.theme), mention_author=False)
            return
        if isinstance(error, commands.CommandInvokeError):
            error = error.original
        cog = ctx.cog
        if cog is not None and hasattr(cog, "cog_command_error"):
            return  # already handled by the cog
        LOGGER.error("unhandled error in %s: %s", ctx.command, error, exc_info=error)
        with contextlib.suppress(discord.HTTPException, Exception):
            await ctx.reply(embed=theme.error(
                "Something went wrong",
                "That did not work and the error was logged. Tell the staff team if it "
                "keeps happening.", theme=self.theme), mention_author=False)

    def _suggest(self, name: str) -> str:
        """Nearest known command name, or "" when nothing is close."""
        name = (name or "").lower().lstrip(self.config.prefix)
        if not name:
            return ""
        candidates = [command.name for command in self.commands if not command.hidden]
        exact = [item for item in candidates if item.startswith(name[:3])]
        if exact:
            return min(exact, key=lambda item: abs(len(item) - len(name)))
        return ""

    # ── guild events (invite tracking disabled; handled by external bot) ─────
    def _invite_tracking_enabled(self) -> bool:
        return False

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self.announce(theme.success(
            "Joined a guild", f"**{guild.name}** ({guild.member_count} members)",
            theme=self.theme))

    async def on_member_join(self, member: discord.Member) -> None:
        if not self._invite_tracking_enabled():
            return
        guild = member.guild
        before = dict(self._invite_cache.get(guild.id, {}))
        await self._cache_invites(guild)
        after = self._invite_cache.get(guild.id, {})
        inviter_id = 0
        code = ""
        for key, uses in after.items():
            if before.get(key, 0) < uses:
                inviter_id, _, code = key.partition(":")
                break
        if not inviter_id:
            return
        credited = await util.run_blocking(
            self.services.invites.register_join, int(inviter_id), member.id,
            guild=guild, code=code)
        if not credited:
            return
        balance = await util.run_blocking(self.services.invites.balance, int(inviter_id))
        inviter = self.get_user(int(inviter_id))
        card = theme.success(
            "🎟️ Invite credited",
            f"{member.mention} joined through your invite.\n\n{balance.summary()}",
            theme=self.theme,
        )
        if inviter is not None:
            with contextlib.suppress(discord.Forbidden, discord.HTTPException, Exception):
                await inviter.send(embed=card)
        progress = await util.run_blocking(self.services.invites.progress, int(inviter_id))
        ready = [plan.name for plan, _missing, claimable in progress if claimable]
        if ready:
            await self.announce(theme.info(
                f"🎟️ {inviter or inviter_id} can now claim",
                util.human_list([util.inline(item) for item in ready], limit=5),
                theme=self.theme))

    async def on_member_remove(self, member: discord.Member) -> None:
        if not self._invite_tracking_enabled():
            return
        guild = member.guild
        inviter = await util.run_blocking(self.services.repo.inviter_of, member.id)
        if not inviter:
            return
        await util.run_blocking(self.services.invites.register_leave, int(inviter), member.id)
        await self.announce(theme.warning(
            "🎟️ Invite taken back",
            f"{member.display_name} left; <@{inviter}> lost one invite.", theme=self.theme))
        await self._cache_invites(guild)

    async def _cache_invites(self, guild: discord.Guild) -> None:
        """Snapshot ``{inviter_id:code → uses}`` so a join can be attributed."""
        if not self._invite_tracking_enabled():
            return
        try:
            invites = await guild.invites()
        except (discord.Forbidden, discord.HTTPException) as exc:
            LOGGER.debug("cannot read invites in %s: %s", guild, exc)
            return
        cache: Dict[str, int] = {}
        for invite in invites:
            if invite.inviter is None:
                continue
            cache[f"{invite.inviter.id}:{invite.code}"] = int(invite.uses or 0)
        self._invite_cache[guild.id] = cache

    # ── background loops ─────────────────────────────────────────────────────
    async def _wait_ready(self) -> bool:
        """Wait for the gateway, tolerating an offline assembly.

        ``--selftest`` builds the bot without ever logging in, and
        :meth:`discord.Client.wait_until_ready` raises in that case.  A loop that
        cannot be ready idles for a day instead of killing its task with an
        unretrieved exception.
        """
        try:
            await self.wait_until_ready()
            return True
        except RuntimeError:
            return False

    @tasks.loop(hours=1)
    async def expiry_loop(self) -> None:
        """Warn, suspend and eventually wipe expired servers."""
        report = await self.services.servers.expiry_pass(notify=self._notify_expiry)
        touched = sum(len(report[key]) for key in ("warning", "suspended", "wiped"))
        if touched:
            LOGGER.info("expiry pass: %s", {k: len(v) for k, v in report.items()})
            await self.announce(theme.embed(
                "🧹 Expiry pass",
                f"⚠️ warned {len(report['warning'])} • "
                f"🟡 suspended {len(report['suspended'])} • "
                f"🗑️ wiped {len(report['wiped'])}",
                "info", theme=self.theme))
        with contextlib.suppress(Exception):
            await self.sync_member_vps_roles()
        with contextlib.suppress(Exception):
            await self.dashboard.refresh_now()

    async def sync_member_vps_roles(self) -> None:
        """Auto-grant and auto-remove Discord roles based on active vs expired VPS."""
        any_role = int(self.config.vps_user_role_id or 0)
        free_role = int(self.config.free_vps_role_id or 0)
        paid_role = int(self.config.paid_vps_role_id or 0)
        if not (any_role or free_role or paid_role):
            return
        rows = await util.run_blocking(self.services.repo.all_servers)
        now = util.utcnow()
        active_any: set[int] = set()
        active_free: set[int] = set()
        active_paid: set[int] = set()
        for srv in rows:
            status = str(srv.get("status") or "").lower()
            if status in ("deleted", "expired", "suspended"):
                continue
            exp = util.parse_iso(srv.get("expires_at"))
            if exp is not None and exp <= now:
                continue
            uid = int(srv.get("user_id") or 0)
            if not uid:
                continue
            active_any.add(uid)
            plan_key = str(srv.get("plan_key") or "").lower()
            if plan_key.startswith("paid_"):
                active_paid.add(uid)
            else:
                active_free.add(uid)

        role_targets = [
            (any_role, active_any),
            (free_role, active_free),
            (paid_role, active_paid),
        ]
        for guild in list(self.guilds):
            for role_id, keepers in role_targets:
                if not role_id:
                    continue
                role = guild.get_role(role_id)
                if role is None:
                    continue
                for member in list(role.members):
                    if member.id not in keepers:
                        with contextlib.suppress(discord.Forbidden, discord.HTTPException):
                            await member.remove_roles(role, reason="VPS expired or removed")
                for uid in keepers:
                    member = guild.get_member(uid)
                    if member is not None and role not in member.roles:
                        with contextlib.suppress(discord.Forbidden, discord.HTTPException):
                            await member.add_roles(role, reason="Active VPS role")

    @expiry_loop.before_loop
    async def _before_expiry(self) -> None:
        if not await self._wait_ready():
            await asyncio.sleep(86400)
            return
        await asyncio.sleep(120)

    async def _notify_expiry(self, server: Dict[str, Any], kind: str) -> None:
        """DM the owner about an expiry event; also tell the staff channel."""
        user = self.get_user(int(server.get("user_id", 0) or 0))
        if user is None:
            with contextlib.suppress(discord.HTTPException, Exception):
                user = await self.fetch_user(int(server.get("user_id", 0) or 0))
        cards = {
            "warning": theme.warning(
                f"⚠️ `{server['name']}` expires soon",
                f"It stops {theme.expiry_line(server.get('expires_at'))}.\n\n"
                f"Renew it in time to keep your data.", theme=self.theme),
            "suspended": theme.warning(
                f"🟡 `{server['name']}` was suspended",
                "Its plan expired, so it is stopped and cannot be started.\n\n"
                "Renew or claim a new plan to bring it back.", theme=self.theme),
            "wiped": theme.error(
                f"🗑️ `{server['name']}` was deleted",
                "It stayed expired past the grace period, so it and its data were removed "
                "to free the node.", theme=self.theme),
        }
        card = cards.get(kind)
        if card is None:
            return
        if user is not None:
            with contextlib.suppress(discord.Forbidden, discord.HTTPException, Exception):
                await user.send(embed=card)
        await self.announce(card)

    @tasks.loop(hours=6)
    async def invite_loop(self) -> None:
        """Credit stay bonuses and prune expired console tokens."""
        if self.config.mode is HostingMode.INVITE and self.config.invite_bonus_per_stay_hours:
            pairs = []
            for guild in self.guilds:
                for member in guild.members:
                    if member.bot:
                        continue
                    pairs.append((member, member.joined_at))
            awarded = await util.run_blocking(self.services.invites.award_stay_bonus, pairs)
            if awarded:
                LOGGER.info("stay bonuses credited: %s member(s)", len(awarded))
        with contextlib.suppress(Exception):
            if self.web_console is not None:
                await self.web_console.purge()
        with contextlib.suppress(Exception):
            self.services.repo.db.backup()
            self.services.repo.db.prune_backups(5)

    @invite_loop.before_loop
    async def _before_invites(self) -> None:
        if not await self._wait_ready():
            await asyncio.sleep(86400)
            return
        await asyncio.sleep(300)

    @tasks.loop(seconds=20)
    async def presence_loop(self) -> None:
        """Rotate the member-list presence quickly with live cluster numbers."""
        if self.user is None:
            return
        index = int((util.utcnow().timestamp() // 20) % len(PRESENCE_LINES))
        entry = PRESENCE_LINES[index]
        cluster = self.services.cluster
        text = entry["text"].format(
            prefix=self.config.prefix,
            servers=cluster.total_servers,
            nodes=len(cluster),
            online=cluster.online_count,
            host=self.config.branding.name,
        )
        with contextlib.suppress(discord.HTTPException, Exception):
            await self.change_presence(activity=discord.Activity(
                type=entry["type"], name=util.truncate(text, 120)))

    @presence_loop.before_loop
    async def _before_presence(self) -> None:
        if not await self._wait_ready():
            await asyncio.sleep(86400)
            return

    @tasks.loop(minutes=5)
    async def snapshot_loop(self) -> None:
        """Record a cluster usage sample so ``!graph`` and the dashboard have history."""
        cluster = self.services.cluster
        try:
            await util.run_blocking(
                self.services.repo.snapshot, "cluster",
                cpu=cluster.average_load("cpu"), ram=cluster.average_load("ram"),
                disk=cluster.average_load("disk"),
            )
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.debug("cluster snapshot failed: %s", exc)

    @snapshot_loop.before_loop
    async def _before_snapshot(self) -> None:
        if not await self._wait_ready():
            await asyncio.sleep(86400)
            return

    # ── shutdown ─────────────────────────────────────────────────────────────
    async def close(self) -> None:
        LOGGER.info("shutting down…")
        for loop in (self.expiry_loop, self.invite_loop, self.presence_loop,
                     self.snapshot_loop):
            with contextlib.suppress(Exception):
                loop.stop()
        with contextlib.suppress(Exception):
            await self.dashboard.stop()
        if self.web_console is not None:
            with contextlib.suppress(Exception):
                await self.web_console.stop()
        with contextlib.suppress(Exception):
            self.services.audit.record("bot.stop", None, detail=self.uptime())
        with contextlib.suppress(Exception):
            await self.services.stop()
        await super().close()


__all__ = ["HostingBot", "PRESENCE_LINES", "make_intents", "make_prefix"]
