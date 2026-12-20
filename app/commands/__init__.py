"""
Command layer
=============

Cogs, plus the loader that decides **which commands exist at all**.

The rule the whole bot follows is: an inactive operating mode must not be
visible anywhere — not in ``!help``, not in ``!commands``, not in the slash
tree, and not as a prefix command somebody could guess.  So mode filtering
happens here, at load time, rather than as a runtime check that answers
"you cannot use this":

* a cog may declare ``cog_modes = ("invite",)`` — the whole cog is skipped,
* a single command may carry ``@modes("paid")`` — only that command is dropped,
* ``plans.py`` holds three alternative cogs (``InviteCog`` / ``PaidCog`` /
  ``FreeCog``) and exactly one of them is chosen by ``OPERATING_MODE``.

Everything else — servers, ports, cluster, admin — exists in every mode.

Loading order matters only for the help registry, which is built afterwards from
the commands that actually survived.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord.ext import commands

from ..config import HostingMode

LOGGER = logging.getLogger("commands")

#: module → cog class, or → {mode: cog class} when a module offers alternatives.
COG_TABLE: Dict[str, Any] = {
    "core": "CoreCog",
    "servers": "ServerCog",
    "ports": "PortCog",
    "plans": {"invite": "InviteCog", "paid": "PaidCog", "free": "FreeCog"},
    "system": "SystemCog",
    "admin": "AdminCog",
}

LOAD_ORDER: Tuple[str, ...] = ("core", "servers", "ports", "plans", "system", "admin")


def prune_cog(cog: Any, mode: HostingMode) -> List[str]:
    """Drop every command in ``cog`` that belongs to another operating mode.

    Returns the names that were removed, purely so the startup log can show what
    a member of this hosting will *not* see.
    """
    removed: List[str] = []
    keep_commands = []
    for command in getattr(cog, "__cog_commands__", ()) or ():
        allowed = getattr(getattr(command, "callback", None), "__modes__", ())
        if allowed and mode.value not in allowed:
            removed.append(command.name)
            continue
        keep_commands.append(command)
    try:
        cog.__cog_commands__ = tuple(keep_commands)
    except AttributeError:  # pragma: no cover - defensive
        pass

    keep_apps = []
    for app_command in getattr(cog, "__cog_app_commands__", ()) or ():
        allowed = getattr(getattr(app_command, "callback", None), "__modes__", ())
        if allowed and mode.value not in allowed:
            removed.append(f"/{app_command.name}")
            continue
        keep_apps.append(app_command)
    try:
        cog.__cog_app_commands__ = tuple(keep_apps)
    except AttributeError:  # pragma: no cover - defensive
        pass
    return removed


def cog_for(module_name: str, mode: HostingMode) -> Optional[str]:
    """The class name to load from ``module_name`` for this mode."""
    entry = COG_TABLE.get(module_name)
    if entry is None:
        return None
    if isinstance(entry, dict):
        return entry.get(mode.value)
    return entry


async def load_cogs(bot: Any) -> Dict[str, Any]:
    """Instantiate, mode-prune and register every cog.  Returns a load report."""
    mode: HostingMode = bot.services.config.mode
    loaded: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    hidden: List[str] = []

    for module_name in LOAD_ORDER:
        class_name = cog_for(module_name, mode)
        if class_name is None:
            skipped.append({"module": module_name, "reason": f"not used in {mode.value} mode"})
            continue
        module = importlib.import_module(f"{__name__}.{module_name}")
        cog_class = getattr(module, class_name)
        cog_modes = tuple(getattr(cog_class, "cog_modes", ()) or ())
        if cog_modes and mode.value not in cog_modes:
            skipped.append({"module": module_name, "reason": f"cog is for {cog_modes}"})
            continue
        cog = cog_class(bot)
        removed = prune_cog(cog, mode)
        hidden.extend(removed)
        await bot.add_cog(cog)
        prefix_count = len([c for c in cog.get_commands()])
        app_count = len(getattr(cog, "__cog_app_commands__", ()) or ())
        loaded.append({
            "module": module_name,
            "cog": cog_class.__name__,
            "commands": prefix_count,
            "slash": app_count,
            "removed": removed,
        })
        LOGGER.info("loaded %s (%s): %s prefix command(s), %s slash command(s)%s",
                    module_name, cog_class.__name__, prefix_count, app_count,
                    f", hid {'/'.join(removed)}" if removed else "")

    return {"mode": mode.value, "loaded": loaded, "skipped": skipped, "hidden": hidden}


def command_names(bot: Any) -> List[str]:
    """Every prefix command name that survived mode filtering."""
    return sorted({command.name for command in bot.commands})


def visible_for(bot: Any, member: Any) -> List[str]:
    """Command names this member is allowed to see (staff commands hidden)."""
    staff = bot.services.guard.is_staff(member)
    out = []
    for command in bot.commands:
        if command.hidden:
            continue
        if getattr(command.callback, "__staff__", False) and not staff:
            continue
        out.append(command.name)
    return sorted(out)


async def sync_slash(bot: Any) -> Tuple[int, str]:
    """Push the slash tree to Discord.

    A ``GUILD_ID`` in ``.env`` scopes the sync to that guild, which applies
    instantly — handy while configuring.  Without it the tree is synced globally,
    which Discord can take up to an hour to propagate.
    """
    guild_id = int(bot.services.config.guild_id or 0)
    try:
        if guild_id:
            guild = discord.Object(id=guild_id)
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            return len(synced), f"guild {guild_id}"
        synced = await bot.tree.sync()
        return len(synced), "global"
    except (discord.HTTPException, discord.errors.MissingApplicationID) as exc:
        LOGGER.error("slash sync failed: %s", exc)
        return 0, f"failed: {exc}"


__all__ = [
    "COG_TABLE", "LOAD_ORDER", "cog_for", "command_names", "load_cogs", "prune_cog",
    "sync_slash", "visible_for",
]
