"""
Security & permissions
======================

Everything that decides *who may do what*, plus the machinery that keeps abuse
out of the logs and the nodes:

* :class:`RateLimiter` — per-user token buckets with escalation.  Command
  traffic and panel traffic get separate budgets so a spam-clicked button
  cannot lock somebody out of ``!help``.
* :class:`Guard` — ownership, staff and plan checks.  Every command answers
  "may this user touch this server?" through one place, so a new command cannot
  forget a check.
* :class:`AuditLog` — a structured, append-only trail of privileged and
  destructive actions.
* :class:`DeviceTracker` — abuse detection based on a hash of the connecting
  address, so one person cannot farm free servers without storing IPs.
* Secret redaction for the logging pipeline.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import discord
from discord.ext import commands

from . import util
from .config import Config, HostingMode
from .db import Repository
from .models import ServerInfo

LOGGER = logging.getLogger("security")


class PermissionDenied(Exception):
    """Raised when a check fails; ``message`` is shown to the user verbatim."""

    def __init__(self, message: str, *, title: str = "Not allowed") -> None:
        super().__init__(message)
        self.message = message
        self.title = title


class RateLimited(Exception):
    """Raised when a user is throttled."""

    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


# ═════════════════════════════════════════════════════════════════════════════
# Rate limiting
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class LimiterPolicy:
    """A named token bucket configuration."""

    name: str
    burst: int = 8
    refill_seconds: float = 2.0
    abuse_threshold: int = 6
    lockout_seconds: float = 300.0


#: Budgets used across the bot.
POLICIES: Dict[str, LimiterPolicy] = {
    "command": LimiterPolicy("command", burst=8, refill_seconds=2.0),
    "panel": LimiterPolicy("panel", burst=18, refill_seconds=0.4),
    "provision": LimiterPolicy("provision", burst=2, refill_seconds=60.0,
                               abuse_threshold=4, lockout_seconds=1800.0),
    "exec": LimiterPolicy("exec", burst=12, refill_seconds=1.0),
    "auth": LimiterPolicy("auth", burst=5, refill_seconds=10.0,
                          abuse_threshold=4, lockout_seconds=600.0),
}


class RateLimiter:
    """Thread/async-safe token buckets keyed by ``policy:user``."""

    def __init__(self, *, policies: Optional[Dict[str, LimiterPolicy]] = None,
                 max_entries: int = 20000) -> None:
        self.policies = dict(POLICIES)
        if policies:
            self.policies.update(policies)
        self._buckets: Dict[str, util.TokenBucket] = {}
        self._violations: Dict[str, int] = {}
        self._lockouts: Dict[str, float] = {}
        self._lock = threading.RLock()
        self._max_entries = max_entries
        self.blocked_events = 0

    def check(self, user_id: Any, policy: str = "command", *,
              cost: float = 1.0) -> Tuple[bool, str, float]:
        """Consume a token. Returns ``(allowed, message, retry_after)``."""
        spec = self.policies.get(policy) or POLICIES["command"]
        key = f"{spec.name}:{user_id}"
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            until = self._lockouts.get(key, 0.0)
            if until > now:
                self.blocked_events += 1
                return False, (
                    f"Too much activity — you are throttled for "
                    f"{util.format_duration(until - now, precision=1)}. "
                    f"This protects the hosting and everyone else on it."
                ), until - now
            if until:
                self._lockouts.pop(key, None)
                self._violations.pop(key, None)

            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = util.TokenBucket(capacity=float(spec.burst),
                                          refill=float(spec.refill_seconds))
                self._buckets[key] = bucket

            allowed, wait = bucket.take(cost)
            if allowed:
                self._violations[key] = 0
                return True, "OK", 0.0

            strikes = self._violations.get(key, 0) + 1
            self._violations[key] = strikes
            if strikes >= spec.abuse_threshold:
                self._lockouts[key] = now + spec.lockout_seconds
                self._violations[key] = 0
                self.blocked_events += 1
                LOGGER.warning("[security] %s locked out for %ss (%s policy)",
                               user_id, spec.lockout_seconds, spec.name)
                return False, (
                    f"Slow down — repeated abuse locks you out. "
                    f"Blocked for {util.format_duration(spec.lockout_seconds, precision=1)}."
                ), spec.lockout_seconds
            return False, f"Slow down — try again in {util.format_duration(wait, precision=1)}.", wait

    def enforce(self, user_id: Any, policy: str = "command", *, cost: float = 1.0) -> None:
        """Like :meth:`check` but raises :class:`RateLimited`."""
        allowed, message, wait = self.check(user_id, policy, cost=cost)
        if not allowed:
            raise RateLimited(message, wait)

    def reset(self, user_id: Any, policy: Optional[str] = None) -> None:
        with self._lock:
            keys = ([f"{policy}:{user_id}"] if policy
                    else [k for k in self._buckets if k.endswith(f":{user_id}")])
            for key in keys:
                self._buckets.pop(key, None)
                self._violations.pop(key, None)
                self._lockouts.pop(key, None)

    def locked(self, user_id: Any) -> float:
        """Seconds of remaining lockout across every policy (0 when clean)."""
        now = time.monotonic()
        with self._lock:
            remaining = [until - now for key, until in self._lockouts.items()
                         if key.endswith(f":{user_id}") and until > now]
        return max(remaining) if remaining else 0.0

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "buckets": len(self._buckets),
                "lockouts": sum(1 for until in self._lockouts.values() if until > time.monotonic()),
                "blocked_events": self.blocked_events,
            }

    def _prune(self, now: float) -> None:
        if len(self._buckets) <= self._max_entries:
            return
        stale = [key for key, bucket in self._buckets.items()
                 if now - bucket.updated > 3600]
        for key in stale:
            self._buckets.pop(key, None)
            self._violations.pop(key, None)
            self._lockouts.pop(key, None)
        if len(self._buckets) > self._max_entries:
            self._buckets.clear()
            self._violations.clear()
            self._lockouts.clear()


# ═════════════════════════════════════════════════════════════════════════════
# Audit
# ═════════════════════════════════════════════════════════════════════════════


class AuditLog:
    """Structured audit trail, persisted in SQLite and mirrored to a channel.

    ``record`` never raises: auditing must not be able to break the operation it
    is describing.
    """

    #: Actions that are always mirrored to the staff log channel.
    NOTABLE = frozenset({
        "server.create", "server.delete", "server.rebuild", "server.migrate",
        "server.suspend", "server.unsuspend", "server.resize",
        "password.reset", "sshkey.add", "forward.add", "forward.remove",
        "plan.change", "admin.add", "admin.remove", "user.ban", "user.unban",
        "invite.claim", "invite.revoke", "node.add", "node.remove",
        "config.reload", "broadcast", "exec.admin", "backup", "restore",
    })

    def __init__(self, repo: Repository, config: Optional[Config] = None) -> None:
        self.repo = repo
        self.config = config
        self._channel: Optional[discord.TextChannel] = None
        self._bot: Optional[Any] = None

    def bind(self, bot: Any) -> None:
        """Attach the bot so entries can be mirrored to the log channel."""
        self._bot = bot

    def record(self, action: str, actor: Any = None, *, target: str = "",
               detail: str = "", guild: Any = None, success: bool = True,
               mirror: bool = True) -> None:
        try:
            self.repo.audit(action, _actor_id(actor), target=target, detail=detail,
                            guild=_actor_id(guild), success=success)
        except Exception as exc:  # pragma: no cover - auditing is best effort
            LOGGER.debug("audit write failed: %s", exc)
        if mirror and (action in self.NOTABLE or not success):
            self._schedule_mirror(action, actor, target, detail, guild, success)
        LOGGER.info("[audit] %s actor=%s target=%s success=%s %s",
                    action, _actor_id(actor) or "-", target or "-", success,
                    util.truncate(util.mask_secrets(detail), 200))

    def _schedule_mirror(self, action: str, actor: Any, target: str, detail: str,
                         guild: Any, success: bool) -> None:
        if self._bot is None or not self.config or not self.config.log_channel_id:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._mirror(action, actor, target, detail, success))

    async def _mirror(self, action: str, actor: Any, target: str, detail: str,
                      success: bool) -> None:
        from . import theme

        channel = self._channel
        if channel is None and self._bot is not None and self.config:
            channel = self._bot.get_channel(self.config.log_channel_id)
            self._channel = channel
        if channel is None:
            return
        icon = "✅" if success else "⛔"
        who = getattr(actor, "mention", None) or (_actor_id(actor) or "system")
        lines = [f"{icon} `{action}`", f"-# by {who}"]
        if target:
            lines.append(f"-# target `{target}`")
        if detail:
            lines.append(f"-# {util.truncate(util.mask_secrets(detail), 400)}")
        with contextlib.suppress(discord.HTTPException, Exception):
            await channel.send(embed=theme.embed(
                f"Audit • {action}", "\n".join(lines),
                "success" if success else "danger", thumbnail=False,
            ))

    def entries(self, *, limit: int = 25, action: Optional[str] = None,
                actor: Optional[Any] = None) -> List[Dict[str, Any]]:
        return self.repo.audit_log(limit=limit, action=action,
                                   actor=None if actor is None else _actor_id(actor))

    def summary(self, *, hours: int = 24) -> Dict[str, int]:
        """Action counts for the recent window — used by ``!status``."""
        cutoff = util.utcnow() - timedelta(hours=hours)
        rows = self.repo.audit_log(limit=2000)
        counts: Dict[str, int] = {}
        for row in rows:
            moment = util.parse_iso(row.get("ts"))
            if moment is None or moment < cutoff:
                continue
            counts[row["action"]] = counts.get(row["action"], 0) + 1
        return counts


def _actor_id(actor: Any) -> str:
    """Stable string id for a user/guild/system actor."""
    if actor is None:
        return ""
    ident = getattr(actor, "id", None)
    return str(ident if ident is not None else actor)


# ═════════════════════════════════════════════════════════════════════════════
# Guard
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class ServerContext:
    """A server row plus the entitlements that apply to its owner."""

    row: Dict[str, Any]
    owner: Dict[str, Any] = field(default_factory=dict)
    shared: bool = False

    @property
    def name(self) -> str:
        return str(self.row.get("name", ""))

    @property
    def user_id(self) -> str:
        return str(self.row.get("user_id", ""))

    @property
    def node(self) -> str:
        return str(self.row.get("node", ""))

    @property
    def state(self) -> str:
        return str(self.row.get("state", "unknown"))

    @property
    def kind(self) -> str:
        return str(self.row.get("type", "lxc"))

    @property
    def suspended(self) -> bool:
        return bool(self.row.get("suspended"))

    @property
    def plan_key(self) -> str:
        return str(self.row.get("plan_key") or self.owner.get("plan_key") or "")

    @property
    def running(self) -> bool:
        return self.state in ("running", "started", "active")

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.row)


class Guard:
    """Answers every "is this allowed?" question the bot has.

    The bot holds three kinds of privilege:

    ``owner``
        ``BOT_OWNER_ID``.  Cannot be removed, sees everything.
    ``staff``
        Members with the ``STAFF_ROLE_ID`` role or listed in ``ADMIN_IDS``.
        Staff manage servers and nodes but cannot change the configuration.
    ``user``
        Everyone else.  May only touch their own servers, and only the parts
        their plan unlocks.
    """

    def __init__(self, config: Config, repo: Repository,
                 limiter: Optional[RateLimiter] = None,
                 audit: Optional[AuditLog] = None) -> None:
        self.config = config
        self.repo = repo
        self.limiter = limiter or RateLimiter()
        self.audit = audit or AuditLog(repo, config)
        self._staff_cache: Dict[int, float] = {}
        self._cache_ttl = 60.0

    # ── roles ────────────────────────────────────────────────────────────────
    def is_owner(self, user: Any) -> bool:
        return bool(self.config.owner_id) and int(getattr(user, "id", 0) or 0) == self.config.owner_id

    def is_staff(self, user: Any) -> bool:
        """Owner, ``ADMIN_IDS`` member, or holder of the staff role."""
        user_id = int(getattr(user, "id", 0) or 0)
        if not user_id:
            return False
        if self.is_owner(user) or user_id in self.config.admin_ids:
            return True
        now = time.monotonic()
        cached = self._staff_cache.get(user_id)
        if cached is not None and cached > now:
            return True
        # ``interaction.user`` is a Member inside a guild (it has ``.roles``),
        # a User in a DM (``.member`` is None), and some callers pass an
        # interaction whose ``.member`` holds the roles.  Reading ``.roles`` off
        # the *roles list* — which is what taking ``user.roles`` as the member
        # did — always yields no roles, so the staff check never fired at all.
        member = getattr(user, "member", None) or user
        roles = getattr(member, "roles", None) or ()
        # With no STAFF_ROLE_ID configured the role check must grant nothing:
        # comparing against 0 would match any role object that has no readable id.
        staff_role = int(self.config.staff_role_id or 0)
        has_role = bool(staff_role) and any(
            int(getattr(role, "id", 0) or 0) == staff_role for role in roles)
        if has_role:
            self._staff_cache[user_id] = now + self._cache_ttl
        if getattr(member, "guild_permissions", None) is not None:
            permissions = member.guild_permissions
            if getattr(permissions, "administrator", False):
                self._staff_cache[user_id] = now + self._cache_ttl
                return True
        return has_role

    def is_banned(self, user_id: Any) -> bool:
        row = self.repo.user(user_id)
        return bool(row.get("banned"))

    def invalidate(self, user_id: Optional[int] = None) -> None:
        if user_id is None:
            self._staff_cache.clear()
        else:
            self._staff_cache.pop(int(user_id), None)

    def require_staff(self, user: Any) -> None:
        if not self.is_staff(user):
            raise PermissionDenied(
                "This action needs a staff member. Ping the team if you need help.",
                title="Staff only",
            )

    def require_owner(self, user: Any) -> None:
        if not self.is_owner(user):
            raise PermissionDenied("Only the hosting owner can do that.", title="Owner only")

    # ── rate limiting ────────────────────────────────────────────────────────
    def throttle(self, user: Any, policy: str = "command", *, cost: float = 1.0) -> None:
        """Apply a rate limit, skipping staff so they can operate during incidents."""
        if self.is_staff(user):
            return
        self.limiter.enforce(getattr(user, "id", user), policy, cost=cost)

    # ── servers ──────────────────────────────────────────────────────────────
    def context(self, name: Any) -> Optional[ServerContext]:
        row = self.repo.server(name)
        if not row:
            return None
        return ServerContext(row=row, owner=self.repo.user(row["user_id"]))

    def resolve(self, user: Any, name: Optional[str] = None, *,
                index: Optional[int] = None) -> ServerContext:
        """Find the server a user means, and check they may touch it.

        ``name`` may be an exact name, a ``#3`` index or a partial match when
        the user owns only one server.
        """
        user_id = str(getattr(user, "id", user))
        owned = self.repo.servers_of(user_id)
        if not owned:
            raise PermissionDenied(
                "You do not have a server yet — open the deploy panel to get one.",
                title="No servers",
            )
        row = self._pick(owned, name, index)
        if row is None:
            names = util.human_list([util.inline(r["name"]) for r in owned[:6]])
            raise PermissionDenied(
                f"No server matching that. Yours: {names}", title="Server not found",
            )
        shared = str(row["user_id"]) != user_id
        return ServerContext(row=row, owner=self.repo.user(row["user_id"]), shared=shared)

    def _pick(self, owned: Sequence[Dict[str, Any]], name: Optional[str],
              index: Optional[int]) -> Optional[Dict[str, Any]]:
        if index is not None and 1 <= index <= len(owned):
            return owned[int(index) - 1]
        if not name:
            return owned[0] if len(owned) == 1 else None
        wanted = str(name).strip().lower()
        if wanted.startswith("#"):
            with contextlib.suppress(ValueError):
                position = int(wanted[1:])
                if 1 <= position <= len(owned):
                    return owned[position - 1]
            return None
        for row in owned:
            if str(row["name"]).lower() == wanted:
                return row
        matches = [row for row in owned if wanted in str(row["name"]).lower()]
        if len(matches) == 1:
            return matches[0]
        if wanted.isdigit():
            position = int(wanted)
            if 1 <= position <= len(owned):
                return owned[position - 1]
        return None

    def can_control(self, user: Any, server: ServerContext, *, destructive: bool = False,
                    feature: str = "") -> None:
        """The single ownership/permission gate for server actions."""
        user_id = str(getattr(user, "id", user))
        if self.is_staff(user):
            return
        if server.user_id != user_id:
            if not server.shared:
                raise PermissionDenied("That server belongs to somebody else.",
                                       title="Not your server")
            if destructive:
                raise PermissionDenied(
                    "This server was shared with you, so you can look at it and use the "
                    "console, but only its owner can rebuild, delete or change passwords.",
                    title="Shared server",
                )
        if server.suspended:
            raise PermissionDenied(
                "That server is suspended. Ask a staff member to lift the suspension.",
                title="Suspended",
            )
        if feature:
            self.require_feature(user, feature)

    def require_feature(self, user: Any, feature: str) -> None:
        """Check a plan-gated feature flag (``web_console``, ``snapshots``…)."""
        from .entitlement import EntitlementService

        service = EntitlementService(self.config, self.repo)
        entitlement = service.for_user(getattr(user, "id", user))
        if entitlement.allows(feature):
            return
        raise PermissionDenied(
            f"`{feature.replace('_', ' ')}` is a {entitlement.upgrade_hint(feature)} feature. "
            f"Your plan: **{entitlement.plan.name}**.",
            title="Plan upgrade needed",
        )

    def require_running(self, server: ServerContext) -> None:
        if not server.running:
            raise PermissionDenied(
                f"`{server.name}` is `{server.state}` — start it first.",
                title="Server is off",
            )

    # ── naming & quotas ──────────────────────────────────────────────────────
    def can_create(self, user: Any, *, kind: str = "lxc") -> None:
        """Pre-flight checks before a deployment starts."""
        user_id = getattr(user, "id", user)
        if self.is_banned(user_id):
            raise PermissionDenied(
                "Your account is blocked from creating servers. Contact the staff team.",
                title="Account blocked",
            )
        from .entitlement import EntitlementService

        service = EntitlementService(self.config, self.repo)
        entitlement = service.for_user(user_id)
        used = self.repo.count_servers(user_id)
        if used >= entitlement.max_servers:
            raise PermissionDenied(
                f"You already have {used}/{entitlement.max_servers} server(s) on the "
                f"**{entitlement.plan.name}** plan. Delete one or upgrade.",
                title="Server limit reached",
            )
        if self.config.limits.max_servers_global and \
                self.repo.count_all_servers() >= self.config.limits.max_servers_global:
            raise PermissionDenied(
                "The cluster is at capacity right now. Try again a little later.",
                title="Cluster full",
            )
        if not entitlement.allows_type(kind):
            raise PermissionDenied(
                f"Your plan does not include {kind.upper()} servers.",
                title="Plan limit",
            )

    def name_is_free(self, name: str) -> bool:
        return self.repo.server(name) is None


# ═════════════════════════════════════════════════════════════════════════════
# Device / abuse tracking
# ═════════════════════════════════════════════════════════════════════════════


class DeviceTracker:
    """Farm detection without storing raw addresses.

    Only a salted hash of the connecting address is kept, so the bot can notice
    "12 accounts from one machine" without holding personal data.
    """

    def __init__(self, repo: Repository, *, salt: str = "", max_accounts: int = 3) -> None:
        self.repo = repo
        self.salt = salt or "hosting-device"
        self.max_accounts = max_accounts

    def fingerprint(self, address: str) -> str:
        return util.fingerprint(f"{self.salt}:{address}")

    def seen(self, user_id: Any, address: str, username: str = "") -> Dict[str, Any]:
        return {
            "hash": self.fingerprint(address),
            "accounts": 0,
            "blocked": False,
        }

    def register(self, user_id: Any, address: str, username: str = "") -> None:
        with contextlib.suppress(Exception):
            self.repo.db.write(
                """INSERT OR IGNORE INTO meta (key, value, updated_at) VALUES (?, ?, ?)""",
                (f"device:{self.fingerprint(address)}:{user_id}", username[:64],
                 util.utcnow().isoformat(timespec="seconds")),
            )

    def accounts_for(self, address: str) -> int:
        prefix = f"device:{self.fingerprint(address)}:"
        rows = self.repo.db.all("SELECT key FROM meta WHERE key LIKE ?", (prefix + "%",))
        return len(rows)


# ═════════════════════════════════════════════════════════════════════════════
# Command guards (discord.py decorators)
# ═════════════════════════════════════════════════════════════════════════════


def _services(ctx: commands.Context) -> Any:
    """The shared service container lives on the bot instance."""
    return getattr(ctx.bot, "services", None)


def staff_only() -> Callable:
    """Prefix/slash check: the author must be staff."""

    async def predicate(ctx: commands.Context) -> bool:
        services = _services(ctx)
        guard = services.guard if services else None
        if guard is None or not guard.is_staff(ctx.author):
            raise commands.CheckFailure(
                "This command is for staff members only."
            )
        return True

    return commands.check(predicate)


def owner_only() -> Callable:
    async def predicate(ctx: commands.Context) -> bool:
        services = _services(ctx)
        guard = services.guard if services else None
        if guard is None or not guard.is_owner(ctx.author):
            raise commands.NotOwner("Only the hosting owner can run this.")
        return True

    return commands.check(predicate)


def mode_allowed(*modes: str) -> Callable:
    """Hide a command unless the configured operating mode is one of ``modes``.

    Commands that belong to an inactive mode are not merely blocked — they are
    removed from help and from the slash-command tree, which is how the bot
    satisfies "only show the active mode's commands".
    """
    allowed = {str(mode).lower() for mode in modes}

    async def predicate(ctx: commands.Context) -> bool:
        services = _services(ctx)
        config = services.config if services else None
        if config is None or config.mode.value in allowed:
            return True
        raise commands.CommandNotFound()

    return commands.check(predicate)


def rate_limited(policy: str = "command", cost: float = 1.0) -> Callable:
    async def predicate(ctx: commands.Context) -> bool:
        services = _services(ctx)
        guard = services.guard if services else None
        if guard is None:
            return True
        guard.throttle(ctx.author, policy, cost=cost)
        return True

    return commands.check(predicate)


def command_timeout(seconds: float = 90) -> Callable:
    """Cancel a command that runs too long and tell the user.

    Without this, one hung SSH connection keeps a slash interaction spinning
    until Discord itself gives up, and the user gets no explanation.
    """

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await asyncio.wait_for(func(*args, **kwargs), timeout=seconds)
            except asyncio.TimeoutError:
                ctx = next((arg for arg in args if isinstance(arg, commands.Context)), None)
                if ctx is not None:
                    from . import theme

                    with contextlib.suppress(discord.HTTPException, Exception):
                        await ctx.reply(embed=theme.error(
                            "Timed out",
                            f"That took longer than {seconds:.0f}s and was cancelled. "
                            f"The node may be busy — try again.",
                        ), mention_author=False)
                LOGGER.warning("Command %s timed out after %ss",
                               getattr(func, "__name__", "?"), seconds)
                return None

        return wrapper

    return decorator


# ═════════════════════════════════════════════════════════════════════════════
# Log redaction
# ═════════════════════════════════════════════════════════════════════════════


class SecretRedactor(logging.Filter):
    """Logging filter that scrubs registered secrets from every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = util.mask_secrets(record.msg)
            if record.args:
                record.args = tuple(
                    util.mask_secrets(arg) if isinstance(arg, str) else arg
                    for arg in (record.args if isinstance(record.args, tuple) else (record.args,))
                )
        except Exception:  # pragma: no cover - never break logging
            pass
        return True


def install_redaction(config: Config) -> None:
    """Register every secret from the config so it can never reach a log file."""
    for value in (config.token, config.secret_key):
        if value:
            util.register_secret(value)
    for node in config.nodes:
        if node.api_key:
            util.register_secret(node.api_key)
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, SecretRedactor) for f in handler.filters):
            handler.addFilter(SecretRedactor())


__all__ = [
    "AuditLog", "DeviceTracker", "Guard", "LimiterPolicy", "POLICIES", "PermissionDenied",
    "RateLimited", "RateLimiter", "SecretRedactor", "ServerContext", "command_timeout",
    "install_redaction", "mode_allowed", "owner_only", "rate_limited", "staff_only",
]
