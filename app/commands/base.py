"""
Cog base
========

Shared plumbing for every cog: a common error reply, a "resolve the server the
user means" helper, panel launching, and the mode/staff decorators that decide
whether a command exists at all.

Commands stay short on purpose.  The pattern everywhere is:

.. code-block:: python

    @commands.command(name="start")
    async def start(self, ctx, *, server=None):
        target = await self.server(ctx, server)          # resolve + permission check
        await self.busy(ctx, f"Starting `{target.name}`…")  # spinner card
        result = await self.services.servers.power(target.row, "start", actor=ctx.author)
        await self.finish(ctx, result, f"Started `{target.name}`")

Anything longer belongs in :mod:`app.services` or a view.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme, util
from ..config import Config, HostingMode, Virtualisation
from ..models import NodeResult
from ..security import PermissionDenied, RateLimited, ServerContext
from ..views.base import LivePanel, ProgressPanel, respond, safe_edit

LOGGER = logging.getLogger("commands")


# ═════════════════════════════════════════════════════════════════════════════
# Decorators
# ═════════════════════════════════════════════════════════════════════════════


def modes(*allowed: str) -> Callable:
    """Tag a command as belonging to specific operating modes.

    Commands tagged this way are **removed from the bot** when another mode is
    configured, so they do not appear in help, in ``!help`` or in the slash
    tree.  Untagged commands exist in every mode.
    """
    names = tuple(mode.lower() for mode in allowed)

    def decorator(func: Callable) -> Callable:
        existing = getattr(func, "__modes__", ())
        func.__modes__ = tuple(dict.fromkeys(existing + names))
        return func

    return decorator


def staff() -> Callable:
    """Require a staff member (owner, ``ADMIN_IDS`` or the staff role)."""

    async def predicate(ctx: commands.Context) -> bool:
        base: HostingCog = ctx.cog  # type: ignore[assignment]
        if not base.services.guard.is_staff(ctx.author):
            raise PermissionDenied(
                "This command is for staff members of the hosting.",
                title="🔒 Staff only",
            )
        return True

    return commands.check(predicate)


def owner() -> Callable:
    """Require the hosting owner (``BOT_OWNER_ID``)."""

    async def predicate(ctx: commands.Context) -> bool:
        base: HostingCog = ctx.cog  # type: ignore[assignment]
        if not base.services.guard.is_owner(ctx.author):
            raise PermissionDenied("Only the hosting owner can run this command.",
                                   title="👑 Owner only")
        return True

    return commands.check(predicate)


def throttle(policy: str = "command", cost: float = 1.0) -> Callable:
    """Apply a rate limit before the command body runs."""

    async def predicate(ctx: commands.Context) -> bool:
        base: HostingCog = ctx.cog  # type: ignore[assignment]
        base.services.guard.throttle(ctx.author, policy, cost=cost)
        return True

    return commands.check(predicate)


def feature(flag: str) -> Callable:
    """Require a plan feature flag (``snapshots``, ``resize`` …)."""

    async def predicate(ctx: commands.Context) -> bool:
        base: HostingCog = ctx.cog  # type: ignore[assignment]
        base.services.guard.require_feature(ctx.author, flag)
        return True

    return commands.check(predicate)


# ═════════════════════════════════════════════════════════════════════════════
# Cog base
# ═════════════════════════════════════════════════════════════════════════════


class HostingCog(commands.Cog):
    """Base class for every cog in this bot."""

    #: Which operating modes this whole cog belongs to (empty = all).
    cog_modes: Tuple[str, ...] = ()

    def __init__(self, bot: Any) -> None:
        self.bot = bot

    # ── shortcuts ────────────────────────────────────────────────────────────
    @property
    def services(self) -> Any:
        return self.bot.services

    @property
    def config(self) -> Config:
        return self.bot.services.config

    @property
    def theme(self) -> theme.Theme:
        return self.bot.theme

    @property
    def prefix(self) -> str:
        return self.config.prefix

    # ── replies ──────────────────────────────────────────────────────────────
    async def say(self, ctx: commands.Context, card: discord.Embed, *,
                  ephemeral: bool = False, view: Optional[discord.ui.View] = None
                  ) -> Optional[discord.Message]:
        """Reply to a command, honouring slash/prefix differences."""
        if ctx.interaction is not None:
            return await respond(ctx.interaction, embed=card, view=view, ephemeral=ephemeral)
        if ephemeral and ctx.guild is not None:
            # Prefix commands cannot be ephemeral; delete the reply after a while
            # so a public channel does not keep private information around.
            message = await ctx.reply(embed=card, view=view, mention_author=False)
            asyncio.get_running_loop().create_task(_delete_later(message, 60))
            return message
        return await ctx.reply(embed=card, view=view, mention_author=False)

    async def ok(self, ctx: commands.Context, title: str, body: str = "",
                 **kwargs: Any) -> Optional[discord.Message]:
        return await self.say(ctx, theme.success(title, body, theme=self.theme, **kwargs))

    async def fail(self, ctx: commands.Context, title: str, body: str = "",
                   **kwargs: Any) -> Optional[discord.Message]:
        return await self.say(ctx, theme.error(title, body, theme=self.theme, **kwargs),
                              ephemeral=True)

    async def note(self, ctx: commands.Context, title: str, body: str = "",
                   **kwargs: Any) -> Optional[discord.Message]:
        return await self.say(ctx, theme.info(title, body, theme=self.theme, **kwargs))

    async def busy(self, ctx: commands.Context, title: str = "Working",
                   subtitle: str = "Hang tight, this only takes a moment…"
                   ) -> Optional[discord.Message]:
        """Send an animated "still working" card and return it for editing."""
        if ctx.interaction is not None:
            with contextlib.suppress(Exception):
                await ctx.interaction.response.defer(ephemeral=False)
            return await respond(ctx.interaction, embed=theme.loading(title, subtitle,
                                                                     theme=self.theme))
        return await ctx.reply(embed=theme.loading(title, subtitle, theme=self.theme),
                               mention_author=False)

    async def done(self, message: Optional[discord.Message], card: discord.Embed) -> None:
        await safe_edit(message, embed=card)

    async def result(self, ctx: commands.Context, message: Optional[discord.Message],
                     result: NodeResult, *, success_title: str,
                     failure_title: str = "") -> None:
        """Edit a spinner card into a success/error card for a :class:`NodeResult`."""
        card = (theme.success(success_title, result.message, theme=self.theme)
                if result.ok else
                theme.error(failure_title or f"{success_title} failed", result.detail,
                            theme=self.theme))
        if message is None:
            await self.say(ctx, card, ephemeral=not result.ok)
        else:
            await self.done(message, card)

    # ── server resolution ────────────────────────────────────────────────────
    async def server(self, ctx: commands.Context, name: Optional[str] = None, *,
                     index: Optional[int] = None, destructive: bool = False,
                     feature_flag: str = "", allow_staff_any: bool = True
                     ) -> ServerContext:
        """Resolve and permission-check the server a command refers to.

        ``name`` may be an exact name, ``#2``, a number, or a partial match when
        the user owns only one server.  Staff may address any server by name.
        """
        services = self.services
        guard = services.guard
        guard.throttle(ctx.author)
        if allow_staff_any and name and guard.is_staff(ctx.author):
            context = await util.run_blocking(guard.context, name)
            if context is not None:
                return context
        try:
            context = await util.run_blocking(guard.resolve, ctx.author, name, index=index)
        except PermissionDenied:
            raise
        if context is None:
            raise PermissionDenied("That server does not exist.", title="Not found")
        guard.can_control(ctx.author, context, destructive=destructive,
                          feature=feature_flag)
        return context

    async def servers_of(self, ctx: commands.Context) -> List[Dict[str, Any]]:
        rows = await util.run_blocking(self.services.repo.servers_of, ctx.author.id)
        if not rows:
            raise PermissionDenied(
                f"You do not have a server yet. Run `{self.prefix}deploy` (or press "
                f"**Deploy**) to create one in about a minute.",
                title="No servers",
            )
        return rows

    async def node(self, ctx: commands.Context, name: str = "") -> Any:
        node = self.services.cluster.get(name)
        if node is None:
            available = util.human_list([util.inline(n.name) for n in self.services.cluster.nodes])
            raise PermissionDenied(
                f"`{name}` is not a node in this cluster. Configured nodes: {available or 'none'}",
                title="Unknown node",
            )
        return node

    # ── panels ───────────────────────────────────────────────────────────────
    async def run_slash(self, interaction: discord.Interaction, command: Any,
                        *args: Any, ephemeral: bool = False, **kwargs: Any) -> None:
        """Defer immediately to satisfy Discord's 3-second rule, then invoke."""
        if not interaction.response.is_done():
            with contextlib.suppress(discord.InteractionResponded, discord.HTTPException):
                await interaction.response.defer(ephemeral=ephemeral)
        ctx = await self.bot.get_context(interaction)
        await command.callback(self, ctx, *args, **kwargs)

    async def panel(self, ctx: commands.Context, view: Any, *,
                    ephemeral: bool = False) -> None:
        """Render a view and attach it, remembering its message for refreshes."""
        card = await view.render()
        if ctx.interaction is not None:
            view.message = await respond(ctx.interaction, embed=card, view=view,
                                         ephemeral=ephemeral)
            if isinstance(view, LivePanel) and not ephemeral and view.message is not None:
                with contextlib.suppress(Exception):
                    await view.start()
            return
        message = await ctx.reply(embed=card, view=view, mention_author=False)
        view.message = message
        # Live panels (status board, live graphs) need their refresh loop started
        # after the message exists so the first edit has a target.
        if isinstance(view, LivePanel):
            with contextlib.suppress(Exception):
                await view.start()

    async def progress(self, ctx: commands.Context, title: str,
                       steps: Sequence[str], *, subtitle: str = "",
                       colour: Any = "brand") -> ProgressPanel:
        panel = ProgressPanel(self.services, ctx.interaction, title, steps,
                              subtitle=subtitle, colour=colour, channel=ctx.channel)
        if ctx.interaction is None:
            panel.message = await ctx.reply(embed=panel.render(), mention_author=False)
        return await panel.start()

    # ── entitlement helpers ──────────────────────────────────────────────────
    def entitlement(self, ctx: commands.Context) -> Any:
        return self.services.entitlements.for_user(ctx.author.id,
                                                   username=ctx.author.display_name)

    def is_staff(self, ctx: commands.Context) -> bool:
        return self.services.guard.is_staff(ctx.author)

    # ── error handling ───────────────────────────────────────────────────────
    async def cog_app_command_error(self, interaction: discord.Interaction,
                                    error: Exception) -> None:
        """Same friendly errors for the slash mirrors of the prefix commands."""
        error = getattr(error, "original", error)
        title, body = "Something went wrong", ""
        if isinstance(error, PermissionDenied):
            title, body = error.title, error.message
        elif isinstance(error, RateLimited):
            title, body = "Slow down", error.message
        elif isinstance(error, app_commands.CommandOnCooldown):
            title, body = "Slow down", f"Try again in {util.format_duration(error.retry_after)}."
        elif isinstance(error, app_commands.MissingPermissions):
            title, body = "Not allowed", str(error)
        else:
            LOGGER.error("Slash command failed: %s", error, exc_info=error)
            body = ("That did not work and the error was logged. Try again in a moment, and "
                    "tell the staff team if it keeps happening.")
        card = theme.error(title, body, theme=self.theme)
        with contextlib.suppress(discord.HTTPException, Exception):
            if interaction.response.is_done():
                await interaction.followup.send(embed=card, ephemeral=True)
            else:
                await interaction.response.send_message(embed=card, ephemeral=True)

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        """Uniform, friendly errors for every command in the cog."""
        error = getattr(error, "original", error)
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, PermissionDenied):
            await self.fail(ctx, error.title, error.message)
            return
        if isinstance(error, RateLimited):
            await self.fail(ctx, "Slow down", error.message)
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await self.fail(ctx, "Missing argument",
                            f"`{error.param.name}` is required.\n\n"
                            f"Run `{self.prefix}help {ctx.command.name if ctx.command else ''}` "
                            f"for the usage.")
            return
        if isinstance(error, commands.BadArgument):
            await self.fail(ctx, "Invalid argument", str(error))
            return
        if isinstance(error, commands.CommandOnCooldown):
            await self.fail(ctx, "Slow down",
                            f"Try again in {util.format_duration(error.retry_after)}.")
            return
        if isinstance(error, (commands.NoPrivateMessage, commands.PrivateMessageOnly)):
            await self.fail(ctx, "Wrong channel", str(error))
            return
        if isinstance(error, commands.CheckFailure) and str(error):
            await self.fail(ctx, "Not allowed", str(error))
            return
        if isinstance(error, commands.NotOwner):
            await self.fail(ctx, "👑 Owner only", str(error))
            return
        LOGGER.error("Command %s failed: %s", ctx.command, error, exc_info=error)
        await self.fail(
            ctx, "Something went wrong",
            "That did not work and the error was logged. Try again in a moment, and "
            "tell the staff team if it keeps happening.",
        )


async def _delete_later(message: discord.Message, delay: float) -> None:
    await asyncio.sleep(delay)
    with contextlib.suppress(discord.HTTPException, Exception):
        await message.delete()


def kind_from_text(text: Any, default: Virtualisation = Virtualisation.LXC) -> Virtualisation:
    """Parse ``lxc`` / ``kvm`` / ``vm`` / ``container`` from user input."""
    value = str(text or "").strip().lower()
    if value in ("kvm", "vm", "qemu", "virtual", "virtualisation", "virtualization"):
        return Virtualisation.KVM
    if value in ("lxc", "container", "ct", "lxd", "incus"):
        return Virtualisation.LXC
    return default


__all__ = [
    "HostingCog", "feature", "kind_from_text", "modes", "owner", "staff", "throttle",
]
