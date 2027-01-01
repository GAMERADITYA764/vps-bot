"""
View primitives
===============

The shared building blocks every panel is made of:

:class:`BaseView`
    Author-locked, rate-limited, self-disabling.  A panel that times out edits
    its own message to remove the buttons, so a stale card in a busy channel can
    never be clicked by a stranger hours later.
:class:`ConfirmView`
    The "are you sure?" gate for destructive actions, with a countdown.
:class:`Paginator`
    Prev/next/jump navigation for long lists, keeping the page in the embed
    footer so a screenshot still makes sense.
:class:`ProgressPanel`
    The animated multi-step card used by deployments and rebuilds: a row per
    step with a state icon, an overall bar, elapsed time and an ETA.
:class:`LivePanel`
    A card that refreshes itself on a timer (stats, node health).

Interaction replies follow one rule throughout: **the panel is public, the
detail is ephemeral**.  Credentials, PINs and command output never appear in the
channel.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import discord

from .. import theme, util
from ..config import Config

LOGGER = logging.getLogger("views")

#: How long an idle panel keeps its buttons (seconds).
DEFAULT_TIMEOUT = 600
#: Discord allows 25 select options; keep a margin for the "refresh" entry.
MAX_SELECT_OPTIONS = 25


# ═════════════════════════════════════════════════════════════════════════════
# Safe message editing
# ═════════════════════════════════════════════════════════════════════════════


async def safe_edit(message: Optional[discord.Message], **kwargs: Any) -> bool:
    """Edit a message, swallowing the races that are normal for live panels.

    A panel can be edited after its message was deleted, after the bot lost
    access to the channel, or twice in the same instant.  None of those should
    raise into a command callback.
    """
    if message is None:
        return False
    try:
        await message.edit(**kwargs)
        return True
    except discord.NotFound:
        LOGGER.debug("panel message vanished; dropping the edit")
        return False
    except (discord.Forbidden, discord.HTTPException) as exc:
        LOGGER.debug("could not edit panel message: %s", exc)
        return False


async def safe_delete(message: Optional[discord.Message]) -> bool:
    if message is None:
        return False
    try:
        await message.delete()
        return True
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return False


async def respond(interaction: discord.Interaction, *, embed: Optional[discord.Embed] = None,
                  content: Optional[str] = None, view: Optional[discord.ui.View] = None,
                  ephemeral: bool = False) -> Optional[discord.Message]:
    """Reply to an interaction whether or not it was already acknowledged."""
    embed_arg: Any = discord.utils.MISSING if embed is None else embed
    view_arg: Any = discord.utils.MISSING if view is None else view
    try:
        if interaction.response.is_done():
            return await interaction.followup.send(
                content=content, embed=embed_arg, view=view_arg, ephemeral=ephemeral
            )
        await interaction.response.send_message(
            content=content, embed=embed_arg, view=view_arg, ephemeral=ephemeral
        )
        if not ephemeral:
            with contextlib.suppress(Exception):
                return await interaction.original_response()
        return None
    except (discord.InteractionResponded, discord.HTTPException) as exc:
        LOGGER.debug("interaction reply failed: %s", exc)
        return None


async def defer(interaction: discord.Interaction, *, ephemeral: bool = False) -> bool:
    """Acknowledge an interaction that is about to take a while."""
    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=ephemeral)
        return True
    except (discord.InteractionResponded, discord.HTTPException) as exc:
        LOGGER.debug("defer failed: %s", exc)
        return False


async def deny(interaction: discord.Interaction, message: str, *,
               title: str = "Not allowed") -> None:
    """A short ephemeral refusal — the standard answer for a locked panel."""
    await respond(interaction, embed=theme.error(title, message), ephemeral=True)


# ═════════════════════════════════════════════════════════════════════════════
# Base view
# ═════════════════════════════════════════════════════════════════════════════


class BaseView(discord.ui.View):
    """Author-locked, rate-limited, self-disabling panel.

    Subclasses set :attr:`lock_to_author` to ``False`` for panels everybody may
    use (help, plans, public status).
    """

    lock_to_author: bool = True
    #: Disable the buttons when the panel times out.
    disable_on_timeout: bool = True

    def __init__(self, services: Any, author_id: Optional[int] = None, *,
                 timeout: Optional[int] = DEFAULT_TIMEOUT) -> None:
        super().__init__(timeout=timeout)
        self.services = services
        self.author_id = int(author_id) if author_id else None
        self.message: Optional[discord.Message] = None
        self._closed = False

    # ── context ──────────────────────────────────────────────────────────────
    @property
    def config(self) -> Config:
        return self.services.config

    @property
    def theme(self) -> theme.Theme:
        return getattr(self.services, "theme", theme.DEFAULT_THEME)

    async def on_timeout(self) -> None:
        if self.disable_on_timeout:
            await self.close(note="This panel expired — run the command again.")

    async def start(self, interaction: discord.Interaction) -> None:
        """Remember the message this view is attached to."""
        with contextlib.suppress(Exception):
            self.message = await interaction.original_response()

    async def start_from_interaction(self, interaction: discord.Interaction,
                                     *, ephemeral: bool = False) -> None:
        """Render this view and send it in response to a button/slash interaction."""
        render_fn = getattr(self, "render", None)
        embed = await render_fn() if callable(render_fn) else None
        self.message = await respond(interaction, embed=embed, view=self, ephemeral=ephemeral)

    async def close(self, *, note: str = "", disable: bool = True) -> None:
        """Disable every child and (optionally) stamp the message as closed."""
        if self._closed:
            return
        self._closed = True
        if disable:
            for child in self.children:
                with contextlib.suppress(Exception):
                    child.disabled = True
        if self.message is not None:
            kwargs: Dict[str, Any] = {"view": self if disable else None}
            if note:
                kwargs["embed"] = theme.warning("Panel closed", note, theme=self.theme)
            await safe_edit(self.message, **kwargs)
        self.stop()

    # ── guards ───────────────────────────────────────────────────────────────
    def owner_of(self, interaction: discord.Interaction) -> bool:
        """Is this interaction from the panel's owner (or staff)?"""
        if not self.lock_to_author or self.author_id is None:
            return True
        if int(interaction.user.id) == self.author_id:
            return True
        return bool(self.services.guard.is_staff(interaction.user))

    async def guard_interaction(self, interaction: discord.Interaction, *,
                                policy: str = "panel") -> bool:
        """Shared pre-flight for every callback: lock + rate limit.

        Returns ``False`` (after replying) when the interaction must be ignored.
        """
        if not self.owner_of(interaction):
            await deny(interaction, "This panel belongs to somebody else.",
                       title="Not your panel")
            return False
        try:
            self.services.guard.throttle(interaction.user, policy)
        except Exception as exc:  # RateLimited
            await deny(interaction, str(exc), title="Slow down")
            return False
        return True

    async def refresh(self, interaction: Optional[discord.Interaction] = None) -> None:
        """Re-render the panel in place. Subclasses override :meth:`render`."""
        embed = await self.render()
        if embed is None:
            return
        if self.message is not None:
            await safe_edit(self.message, embed=embed, view=self)
        elif interaction is not None:
            await respond(interaction, embed=embed, view=self)

    async def render(self) -> Optional[discord.Embed]:
        """Build the panel's embed. ``None`` means "leave it alone"."""
        return None


# ═════════════════════════════════════════════════════════════════════════════
# Confirm
# ═════════════════════════════════════════════════════════════════════════════


class ConfirmView(BaseView):
    """A destructive-action gate.

    The caller awaits :meth:`wait_for` and gets ``True`` / ``False`` / ``None``
    (timed out).  The confirm button states exactly what will happen, which is
    the single most effective guard against an accidental delete.
    """

    disable_on_timeout = False

    def __init__(self, services: Any, author_id: int, *, title: str, detail: str,
                 confirm_label: str = "Confirm", cancel_label: str = "Cancel",
                 confirm_style: discord.ButtonStyle = discord.ButtonStyle.danger,
                 emoji: str = "⚠️", timeout: int = 120,
                 on_confirm: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.title = title
        self.detail = detail
        self.result: Optional[bool] = None
        self.on_confirm = on_confirm
        self._event = asyncio.Event()
        # discord.py binds each decorated callback to the item itself, so
        # ``self.confirm`` *is* the Button — there is no ``.button`` layer.
        self.confirm.style = confirm_style
        self.confirm.label = util.truncate(confirm_label, 78)
        self.confirm.emoji = emoji
        self.cancel.label = util.truncate(cancel_label, 78)

    def embed(self) -> discord.Embed:
        return theme.warning(self.title, self.detail, theme=self.theme)

    async def wait_for(self) -> Optional[bool]:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._event.wait(), timeout=float(self.timeout or 120))
        return self.result

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger, emoji="⚠️")
    async def confirm(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.result = True
        self._event.set()
        for child in self.children:
            child.disabled = True
        await respond(interaction, embed=theme.success(
            "Confirmed", self.title, theme=self.theme), ephemeral=True)
        await safe_edit(self.message, view=self)
        if self.on_confirm is not None:
            with contextlib.suppress(Exception):
                await self.on_confirm()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="↩️")
    async def cancel(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.result = False
        self._event.set()
        for child in self.children:
            child.disabled = True
        await respond(interaction, embed=theme.info("Cancelled", "Nothing was changed.",
                                                    theme=self.theme), ephemeral=True)
        await safe_edit(self.message, view=self)
        self.stop()


async def confirm_action(interaction: discord.Interaction, services: Any, *,
                         title: str, detail: str, confirm_label: str = "Confirm",
                         emoji: str = "⚠️",
                         style: discord.ButtonStyle = discord.ButtonStyle.danger,
                         timeout: int = 120) -> bool:
    """Show a confirmation card in the channel and wait for the answer."""
    view = ConfirmView(services, interaction.user.id, title=title, detail=detail,
                       confirm_label=confirm_label, emoji=emoji, confirm_style=style,
                       timeout=timeout)
    message = await respond(interaction, embed=view.embed(), view=view)
    view.message = message
    result = await view.wait_for()
    if result is None:
        await safe_edit(message, embed=theme.info(
            "Timed out", "No answer, so nothing was changed.", theme=view.theme), view=None)
        return False
    return bool(result)


# ═════════════════════════════════════════════════════════════════════════════
# Paginator
# ═════════════════════════════════════════════════════════════════════════════


class Paginator(BaseView):
    """Navigate a list of embed pages or a list of rendered lines.

    Pass either ``pages`` (a list of embeds) or ``items`` plus a ``renderer``
    that turns a slice of items into an embed.
    """

    def __init__(self, services: Any, author_id: Optional[int], *,
                 pages: Optional[Sequence[discord.Embed]] = None,
                 items: Optional[Sequence[Any]] = None,
                 renderer: Optional[Callable[[Sequence[Any], int, int], discord.Embed]] = None,
                 per_page: int = 8, title: str = "", lock: bool = True,
                 timeout: int = DEFAULT_TIMEOUT) -> None:
        super().__init__(services, author_id if lock else None, timeout=timeout)
        self.lock_to_author = lock
        self.pages: List[discord.Embed] = list(pages or [])
        self.items: List[Any] = list(items or [])
        self.renderer = renderer
        self.per_page = max(1, int(per_page))
        self.title = title
        self.index = 0
        if not self.pages and self.items and renderer:
            self.pages = self._render_pages()
        self._sync_buttons()

    def _render_pages(self) -> List[discord.Embed]:
        total = self.page_count
        pages = []
        for number in range(total):
            start = number * self.per_page
            chunk = self.items[start:start + self.per_page]
            pages.append(self.renderer(chunk, number + 1, total))  # type: ignore[misc]
        return pages

    @property
    def page_count(self) -> int:
        if self.pages:
            return len(self.pages)
        return max(1, -(-len(self.items) // self.per_page))

    @property
    def current(self) -> discord.Embed:
        if not self.pages:
            return theme.info(self.title or "Nothing to show", "This list is empty.",
                              theme=self.theme)
        page = self.pages[min(self.index, len(self.pages) - 1)]
        with contextlib.suppress(Exception):
            page.set_footer(text=f"{theme.DEFAULT_THEME.footer if not self.services else self.services.config.branding.footer} • "
                                 f"page {self.index + 1}/{self.page_count}")
        return page

    def _sync_buttons(self) -> None:
        single = self.page_count <= 1
        self.first.disabled = self.previous.disabled = single or self.index == 0
        self.next.disabled = self.last.disabled = single or self.index >= self.page_count - 1
        self.counter.label = f"{self.index + 1} / {self.page_count}"
        self.counter.disabled = True

    async def _go(self, interaction: discord.Interaction, index: int) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.index = max(0, min(index, self.page_count - 1))
        self._sync_buttons()
        await respond(interaction, embed=self.current, view=self, ephemeral=False) \
            if self.message is None else await safe_edit(self.message, embed=self.current, view=self)
        if self.message is None:
            with contextlib.suppress(Exception):
                self.message = await interaction.original_response()

    @discord.ui.button(label="⏮", style=discord.ButtonStyle.secondary)
    async def first(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        await self._go(interaction, 0)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.primary)
    async def previous(self, interaction: discord.Interaction,
                       button: discord.ui.Button) -> None:
        await self._go(interaction, self.index - 1)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def counter(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        return None

    @discord.ui.button(label="▶", style=discord.ButtonStyle.primary)
    async def next(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        await self._go(interaction, self.index + 1)

    @discord.ui.button(label="⏭", style=discord.ButtonStyle.secondary)
    async def last(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        await self._go(interaction, self.page_count - 1)

    @discord.ui.button(label="✖", style=discord.ButtonStyle.danger)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


# ═════════════════════════════════════════════════════════════════════════════
# Progress panel
# ═════════════════════════════════════════════════════════════════════════════


class ProgressPanel:
    """The animated build card.

    Usage::

        panel = ProgressPanel(services, interaction, "Deploying your server", PROVISION_STEPS)
        await panel.start()
        await panel.step(0, "done", "gamer-vps1")
        ...
        await panel.finish(embed=success_embed)

    The panel edits its own message on a timer so the spinner, the elapsed time
    and the ETA stay alive while a deployment takes minutes.  Edits are
    throttled to roughly one per second, well inside Discord's rate limits, and
    a failed edit never aborts the work.
    """

    def __init__(self, services: Any, interaction: Optional[discord.Interaction],
                 title: str, steps: Sequence[str], *, subtitle: str = "",
                 colour: Any = "brand", interval: float = 1.2,
                 ephemeral: bool = False,
                 channel: Optional[discord.abc.Messageable] = None) -> None:
        self.services = services
        self.interaction = interaction
        #: Answer privately.  Dashboard actions use this so a public status
        #: channel is not flooded with one member's build progress.
        self.ephemeral = bool(ephemeral)
        self.channel = channel or (interaction.channel if interaction else None)
        self.title = title
        self.subtitle = subtitle
        self.colour = colour
        self.interval = max(0.6, float(interval))
        self.rows: List[Dict[str, str]] = [
            {"label": str(step), "state": "pending", "detail": ""} for step in steps
        ]
        self.message: Optional[discord.Message] = None
        self.watch = util.Stopwatch()
        self._frame = 0
        self._task: Optional[asyncio.Task] = None
        self._finished = False
        self.theme = getattr(services, "theme", theme.DEFAULT_THEME)

    # ── rendering ────────────────────────────────────────────────────────────
    def render(self) -> discord.Embed:
        done = sum(1 for row in self.rows if row["state"] in ("done", "skipped"))
        failed = sum(1 for row in self.rows if row["state"] == "failed")
        total = max(1, len(self.rows))
        pulse = theme.FRAME_PULSE[self._frame % len(theme.FRAME_PULSE)]
        lines: List[str] = []
        if self.subtitle:
            lines += [f"-# {self.subtitle}", ""]
        for row in self.rows:
            icon = theme.STEP_ICONS.get(row["state"], "◻️")
            if row["state"] == "running":
                icon = theme.FRAME_DOTS[self._frame % len(theme.FRAME_DOTS)]
            detail = f" — *{row['detail']}*" if row["detail"] else ""
            lines.append(f"{icon} {row['label']}{detail}")
        lines.append("")
        lines.append(theme.bar(done, total, width=14))

        elapsed = self.watch.elapsed
        footer = [f"elapsed {util.format_duration(elapsed)}"]
        remaining = util.eta(done, total, elapsed)
        if remaining > 1:
            footer.append(f"~{util.format_duration(remaining)} left")
        footer.append(f"{done}/{total} steps")
        if failed:
            footer.append(f"{failed} failed")

        card = theme.embed(f"{pulse} {self.title}", "\n".join(lines), self.colour,
                           theme=self.theme, thumbnail=False)
        card.set_footer(text=util.truncate(f"{self.theme.footer} • " + " • ".join(footer), 2048),
                        icon_url=self.theme.icon or None)
        return card

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def start(self) -> "ProgressPanel":
        card = self.render()
        if self.interaction is not None:
            self.message = await respond(self.interaction, embed=card,
                                         ephemeral=self.ephemeral)
        elif self.channel is not None:
            with contextlib.suppress(discord.HTTPException):
                self.message = await self.channel.send(embed=card)
        self._task = asyncio.create_task(self._tick(), name="progress-panel")
        return self

    async def _tick(self) -> None:
        while not self._finished:
            try:
                self._frame += 1
                await safe_edit(self.message, embed=self.render())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                LOGGER.debug("progress tick failed: %s", exc)
            await asyncio.sleep(self.interval)

    async def step(self, index: int, state: str = "running", detail: str = "") -> None:
        """Mark step ``index`` as running/done/failed/skipped."""
        if 0 <= index < len(self.rows):
            self.rows[index]["state"] = state
            if detail:
                self.rows[index]["detail"] = util.truncate(util.strip_control(detail), 90)
        await safe_edit(self.message, embed=self.render())

    async def note(self, subtitle: str) -> None:
        self.subtitle = util.truncate(subtitle, 200)
        await safe_edit(self.message, embed=self.render())

    async def finish(self, *, embed: Optional[discord.Embed] = None,
                     content: Optional[str] = None, delete: bool = False) -> None:
        """Stop animating and leave the final card in place."""
        self._finished = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        if delete:
            await safe_delete(self.message)
            return
        if embed is None:
            for row in self.rows:
                if row["state"] in ("pending", "running"):
                    row["state"] = "skipped"
            embed = self.render()
        await safe_edit(self.message, embed=embed, content=content)


# ═════════════════════════════════════════════════════════════════════════════
# Live panel
# ═════════════════════════════════════════════════════════════════════════════


class LivePanel(BaseView):
    """A card that re-renders itself every ``interval`` seconds.

    Used by the dashboard and the node status board.  The refresh task is
    cancelled as soon as the view is closed, times out or loses its message, so
    a channel full of stale dashboards cannot keep editing forever.
    """

    def __init__(self, services: Any, author_id: Optional[int], *,
                 interval: float = 20.0, lock: bool = False,
                 timeout: int = DEFAULT_TIMEOUT) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.lock_to_author = lock
        self.interval = max(5.0, float(interval))
        self._task: Optional[asyncio.Task] = None
        self.ticks = 0

    async def start(self, interaction: Optional[discord.Interaction] = None) -> None:
        if interaction is not None:
            await self.start_from_interaction(interaction)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="live-panel")

    async def start_from_interaction(self, interaction: discord.Interaction) -> None:
        embed = await self.render()
        self.message = await respond(interaction, embed=embed, view=self)

    async def _loop(self) -> None:
        while not self._closed:
            await asyncio.sleep(self.interval)
            if self._closed or self.message is None:
                break
            self.ticks += 1
            with contextlib.suppress(Exception):
                await self.refresh()

    async def close(self, *, note: str = "", disable: bool = True) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        await super().close(note=note, disable=disable)

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
    async def refresh_button(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.refresh(interaction)
        await respond(interaction, embed=theme.success("Refreshed", "", theme=self.theme),
                      ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖")
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


# ═════════════════════════════════════════════════════════════════════════════
# Select helpers
# ═════════════════════════════════════════════════════════════════════════════


def options_for(entries: Sequence[Tuple[str, str, str]], *,
                default: Optional[str] = None) -> List[discord.SelectOption]:
    """Build select options from ``(value, label, description)`` triples."""
    out: List[discord.SelectOption] = []
    for value, label, description in list(entries)[:MAX_SELECT_OPTIONS]:
        out.append(discord.SelectOption(
            label=util.truncate(label, 98) or value,
            value=util.truncate(value, 98),
            description=util.truncate(description, 98) or None,
            default=(value == default),
        ))
    return out or [discord.SelectOption(label="Nothing available", value="none")]


def split_rows(rows: Sequence[Any], per_page: int) -> List[List[Any]]:
    per_page = max(1, per_page)
    return [list(rows[i:i + per_page]) for i in range(0, len(rows), per_page)] or [[]]


__all__ = [
    "BaseView", "ConfirmView", "DEFAULT_TIMEOUT", "LivePanel", "MAX_SELECT_OPTIONS",
    "Paginator", "ProgressPanel", "confirm_action", "defer", "deny", "options_for",
    "respond", "safe_delete", "safe_edit", "split_rows",
]
