"""
Entitlements
============

One place answers "what may this user do?".  Everything else — the deploy
panel, the manage buttons, the port quota, the help command — asks here.

The active **mode** decides where entitlements come from:

``free``
    Everybody gets the specs and limits from ``.env`` (``FREE_RAM``,
    ``FREE_VCPU``, ``FREE_DISK``, ``FREE_PORTS``, ``MAX_VPS_PER_USER``,
    ``FREE_LIFETIME_DAYS``).  No admin approval, no invites, no payment.
``invite``
    Entitlements come from the plan a user redeemed with invites.  Six plans
    are declared in ``.env`` as ``INVITE_PLAN_1`` … ``INVITE_PLAN_6``; the
    baseline free plan is the fallback until they redeem something.
``paid``
    Entitlements come from the plan tied to an active order.  Five plans are
    declared as ``PAID_PLAN_1`` … ``PAID_PLAN_5``.

Plans of the inactive modes are never loaded into the UI: :attr:`Config.plans`
already returns only the active mode's list, and this module resolves a user's
plan from that list alone.

Free vs paid feature split
--------------------------
The split is expressed as **feature flags** on a plan, so it is data-driven
rather than hard-coded.  :data:`FREE_FEATURES` is what every plan gets;
:data:`PREMIUM_FEATURES` lists the flags that unlock the advanced management
tools, with the plan flag that grants each one.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import util
from .config import Config, HostingMode, Limits, Plan, Virtualisation
from .db import Repository

LOGGER = logging.getLogger("entitlement")

#: Available to every plan, in every mode.
FREE_FEATURES: Tuple[str, ...] = (
    "power",            # start / stop / restart
    "console",          # tail the server log
    "stats",            # live statistics
    "ports",            # port forwarding inside the quota
    "password",         # reset the root password
    "reinstall",        # rebuild with a new OS
    "rename",           # set a custom hostname
    "share",            # let a friend view/control the server
    "local_ip",         # look up the server's address on the node
    "processes",        # ps inside the server
    "network",          # ip / route / resolv.conf
    "logs",             # journalctl / syslog
    "renew",            # extend the lifetime
)

#: Feature flags that only some plans grant, with the label shown in help.
PREMIUM_FEATURES: Tuple[Tuple[str, str], ...] = (
    ("web_console", "Browser SSH terminal"),
    ("live_graphs", "Live usage graphs"),
    ("snapshots", "Snapshots & rollback"),
    ("backups", "On-demand backups"),
    ("ssh_keys", "SSH key management"),
    ("resize", "Resize RAM / vCPU / disk"),
    ("migrate", "Move to another node"),
    ("port_range", "Forward whole port ranges"),
    ("bulk_actions", "Act on every server at once"),
    ("priority_support", "Priority support queue"),
    ("ipv6", "Dedicated IPv6 address"),
    ("nested_virt", "Nested virtualisation (KVM)"),
    ("custom_hostname", "Custom hostname & MOTD"),
    ("suspend_instead_of_delete", "Suspend instead of delete"),
)

PREMIUM_LABELS: Dict[str, str] = dict(PREMIUM_FEATURES)


@dataclass
class Entitlement:
    """What one user is allowed to do, right now."""

    user_id: str
    plan: Plan
    mode: HostingMode
    max_servers: int
    ram_mb: int
    vcpu: int
    disk_gb: int
    ports: int
    lifetime_days: int
    features: Tuple[str, ...]
    allowed_types: Tuple[Virtualisation, ...]
    used_servers: int = 0
    used_ports: int = 0
    expires_at: Optional[datetime] = None
    reason: str = ""

    # ── quotas ───────────────────────────────────────────────────────────────
    @property
    def servers_left(self) -> int:
        return max(0, self.max_servers - self.used_servers)

    @property
    def ports_left(self) -> int:
        return max(0, self.ports - self.used_ports)

    @property
    def server_quota_line(self) -> str:
        return f"{self.used_servers}/{self.max_servers}"

    @property
    def port_quota_line(self) -> str:
        return f"{self.used_ports}/{self.ports}"

    @property
    def active(self) -> bool:
        """False when a paid/invite subscription has lapsed."""
        if self.expires_at is None:
            return True
        return self.expires_at > util.utcnow()

    @property
    def days_left(self) -> Optional[int]:
        if self.expires_at is None:
            return None
        return max(0, (self.expires_at - util.utcnow()).days)

    # ── capabilities ─────────────────────────────────────────────────────────
    def allows(self, feature: str) -> bool:
        return feature in self.features

    def allows_type(self, kind: Any) -> bool:
        value = kind if isinstance(kind, Virtualisation) else Virtualisation(str(kind).lower())
        return value in self.allowed_types

    def missing(self, features: Iterable[str]) -> List[str]:
        """Which of ``features`` this plan does *not* grant (for the upgrade card)."""
        return [f for f in features if f not in self.features]

    def upgrade_hint(self, feature: str) -> str:
        """The plan tier that unlocks ``feature`` — used in the denial message."""
        label = PREMIUM_LABELS.get(feature, feature.replace("_", " ").title())
        return f"**{label}** (premium)"

    def specs_line(self) -> str:
        return (f"{util.mb_to_text(self.ram_mb)} RAM • {self.vcpu} vCPU • "
                f"{self.disk_gb} GB disk • {self.ports} ports")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "plan": self.plan.name,
            "plan_key": self.plan.key,
            "mode": self.mode.value,
            "max_servers": self.max_servers,
            "servers_left": self.servers_left,
            "ram_mb": self.ram_mb,
            "vcpu": self.vcpu,
            "disk_gb": self.disk_gb,
            "ports": self.ports,
            "ports_left": self.ports_left,
            "lifetime_days": self.lifetime_days,
            "features": list(self.features),
            "types": [t.value for t in self.allowed_types],
            "active": self.active,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


class EntitlementService:
    """Resolves and mutates entitlements."""

    def __init__(self, config: Config, repo: Repository) -> None:
        self.config = config
        self.repo = repo
        self._cache: Dict[str, Tuple[float, Entitlement]] = {}
        self._ttl = 15.0

    # ── resolution ───────────────────────────────────────────────────────────
    def for_user(self, user_id: Any, *, username: str = "",
                 refresh: bool = False) -> Entitlement:
        """Build the entitlement for a user, using a short-lived cache."""
        key = str(user_id)
        if not refresh:
            cached = self._cache.get(key)
            if cached and cached[0] > time.monotonic():
                return cached[1]
        entitlement = self._resolve(key, username=username)
        self._cache[key] = (time.monotonic() + self._ttl, entitlement)
        return entitlement

    def invalidate(self, user_id: Any = None) -> None:
        if user_id is None:
            self._cache.clear()
        else:
            self._cache.pop(str(user_id), None)

    def _resolve(self, user_id: str, *, username: str = "") -> Entitlement:
        row = self.repo.user(user_id)
        if username and row.get("username") != username:
            self.repo.touch_user(user_id, username=username)
        mode = self.config.mode
        plan = self._plan_for(row)
        limits = self.config.limits

        # The plan carries the numbers; .env limits are the ceiling in free mode
        # and the safety net everywhere else.
        max_servers = int(plan.max_servers or 1)
        ram_mb = int(plan.ram_mb or limits.ram_mb)
        vcpu = int(plan.vcpu or limits.vcpu)
        disk_gb = int(plan.disk_gb or limits.disk_gb)
        ports = int(plan.ports if plan.ports else limits.ports)
        lifetime = int(plan.lifetime_days or 0)
        types = tuple(plan.allowed_types) or limits.allowed_types

        is_free_base = (
            mode is HostingMode.FREE
            or (mode is HostingMode.HYBRID and plan.key == self.config.fallback_plan.key and plan.price <= 0)
        )
        if is_free_base:
            # Free mode (and hybrid users without a paid upgrade) uses .env/DB limits.
            max_servers = int(row.get("max_servers") or limits.max_servers_per_user)
            ram_mb, vcpu, disk_gb = limits.ram_mb, limits.vcpu, limits.disk_gb
            ports = int(row.get("port_slots") or limits.ports)
            lifetime = limits.lifetime_days
            types = limits.allowed_types
            plan = self.config.fallback_plan
        else:
            # A user-specific override (an admin raised their quota) wins.
            if row.get("max_servers"):
                max_servers = int(row["max_servers"])
            if row.get("port_slots"):
                ports = int(row["port_slots"])

        features = tuple(dict.fromkeys(FREE_FEATURES + tuple(plan.extras)))
        if mode in (HostingMode.PAID, HostingMode.HYBRID) and plan.price > 0:
            # Any paid plan always unlocks the management tools, even if the
            # operator forgot to list the flags in PAID_PLAN_n.
            features = tuple(dict.fromkeys(features + _PAID_DEFAULTS))
        if self.config.limits.autosuspend_on_expiry:
            features = tuple(dict.fromkeys(features + ("suspend_instead_of_delete",)))

        expires_at = self._expiry_for(row, plan, mode)
        used_servers = self.repo.count_servers(user_id)
        used_ports = self.repo.count_forwards(user_id)

        reason = ""
        if expires_at is not None and expires_at <= util.utcnow():
            reason = f"Your **{plan.name}** plan expired " \
                     f"{util.discord_timestamp(expires_at, 'R')}."
            features = tuple(f for f in FREE_FEATURES if f in ("stats", "console"))

        return Entitlement(
            user_id=user_id,
            plan=plan,
            mode=mode,
            max_servers=max_servers,
            ram_mb=ram_mb,
            vcpu=vcpu,
            disk_gb=disk_gb,
            ports=ports,
            lifetime_days=lifetime,
            features=features,
            allowed_types=types,
            used_servers=used_servers,
            used_ports=used_ports,
            expires_at=expires_at,
            reason=reason,
        )

    def _plan_for(self, row: Dict[str, Any]) -> Plan:
        key = str(row.get("plan_key") or "").lower()
        if not key:
            return self.config.fallback_plan
        for plan in self.config.plans:
            if plan.key.lower() == key or plan.name.lower() == key:
                return plan
        # A plan from another mode (someone switched OPERATING_MODE) falls back
        # to the free baseline instead of granting stale privileges.
        return self.config.fallback_plan

    def _expiry_for(self, row: Dict[str, Any], plan: Plan,
                    mode: HostingMode) -> Optional[datetime]:
        if mode is HostingMode.FREE or (mode is HostingMode.HYBRID and plan.price <= 0):
            return None
        raw = (row.get("meta") or {})
        if isinstance(raw, str):
            raw = util.json_loads(raw, {})
        moment = util.parse_iso(raw.get("plan_expires_at"))
        if moment is None:
            orders = self.repo.orders_of(row.get("user_id", ""), status="paid")
            for order in orders:
                candidate = util.parse_iso(order.get("expires_at"))
                if candidate and (moment is None or candidate > moment):
                    moment = candidate
        return moment

    # ── mutations ────────────────────────────────────────────────────────────
    def assign_plan(self, user_id: Any, plan_key: str, *, days: Optional[int] = None,
                    actor: Any = None) -> Entitlement:
        """Give a user a plan (used by invite redemption and admin commands)."""
        plan = self.config.plan(plan_key) or self._find_any_plan(plan_key)
        if plan is None:
            raise LookupError(f"No plan named {plan_key!r} in {self.config.mode.value} mode")
        row = self.repo.user(user_id)
        meta = row.get("meta") or {}
        if isinstance(meta, str):
            meta = util.json_loads(meta, {})
        period = int(days if days is not None else (plan.period_days or 30))
        current = util.parse_iso(meta.get("plan_expires_at"))
        base = current if (current and current > util.utcnow()) else util.utcnow()
        meta["plan_expires_at"] = (base + timedelta(days=period)).isoformat(timespec="seconds") \
            if period else None
        meta["plan_history"] = list(meta.get("plan_history") or [])[-20:] + [{
            "plan": plan.key, "at": util.utcnow().isoformat(timespec="seconds"),
            "by": str(getattr(actor, "id", actor or "system")), "days": period,
        }]
        self.repo.update_user(user_id, plan_key=plan.key, mode=self.config.mode.value,
                              max_servers=int(plan.max_servers),
                              port_slots=int(plan.ports), meta=meta)
        self.invalidate(user_id)
        return self.for_user(user_id, refresh=True)

    def _find_any_plan(self, key: str) -> Optional[Plan]:
        wanted = str(key).lower()
        for plan in list(self.config.invite_plans) + list(self.config.paid_plans) \
                + [self.config.fallback_plan]:
            if plan.key.lower() == wanted or plan.name.lower() == wanted:
                return plan
        return None

    def clear_plan(self, user_id: Any) -> None:
        """Back to the free baseline."""
        self.repo.set_plan(user_id, self.config.fallback_plan.key)
        self.invalidate(user_id)

    def extend(self, user_id: Any, days: int) -> Optional[datetime]:
        """Push a plan's expiry out by ``days``; returns the new expiry."""
        row = self.repo.user(user_id)
        meta = row.get("meta") or {}
        if isinstance(meta, str):
            meta = util.json_loads(meta, {})
        current = util.parse_iso(meta.get("plan_expires_at"))
        base = current if (current and current > util.utcnow()) else util.utcnow()
        new = base + timedelta(days=max(1, int(days)))
        meta["plan_expires_at"] = new.isoformat(timespec="seconds")
        self.repo.update_user(user_id, meta=meta)
        self.invalidate(user_id)
        return new

    def adjust_ports(self, user_id: Any, delta: int) -> int:
        """Give/take port slots. Returns the new total."""
        row = self.repo.user(user_id)
        total = max(0, int(row.get("port_slots", 0) or 0) + int(delta))
        self.repo.update_user(user_id, port_slots=total)
        self.invalidate(user_id)
        return total

    def adjust_servers(self, user_id: Any, delta: int) -> int:
        row = self.repo.user(user_id)
        total = max(0, int(row.get("max_servers", 0) or 0) + int(delta))
        self.repo.update_user(user_id, max_servers=total)
        self.invalidate(user_id)
        return total

    # ── reporting ────────────────────────────────────────────────────────────
    def plan_by_name(self, name: str) -> Optional[Plan]:
        return self._find_any_plan(name)

    def all_plans(self) -> List[Plan]:
        return list(self.config.plans)

    def ladder(self) -> List[Plan]:
        """Plans ordered cheapest first — for the upgrade card."""
        key = (lambda p: p.cost) if self.config.mode is HostingMode.INVITE else (lambda p: p.price)
        return sorted(self.config.plans, key=key)

    def upgrade_path(self, user_id: Any) -> List[Plan]:
        """Plans strictly better than the user's current one."""
        current = self.for_user(user_id)
        better: List[Plan] = []
        for plan in self.ladder():
            if plan.key == current.plan.key:
                continue
            if (plan.max_servers, plan.ram_mb, plan.vcpu, plan.disk_gb) > \
                    (current.max_servers, current.ram_mb, current.vcpu, current.disk_gb):
                better.append(plan)
        return better

    def feature_matrix(self) -> List[Tuple[str, List[bool]]]:
        """``(feature, [plan1 has it, plan2 has it, …])`` for the plans embed."""
        plans = self.config.plans or [self.config.fallback_plan]
        rows: List[Tuple[str, List[bool]]] = []
        for feature in FREE_FEATURES:
            rows.append((feature, [True for _ in plans]))
        for feature, _label in PREMIUM_FEATURES:
            rows.append((feature, [plan.allows(feature) for plan in plans]))
        return rows


#: What any paid plan unlocks even without explicit flags.
_PAID_DEFAULTS: Tuple[str, ...] = (
    "web_console", "live_graphs", "snapshots", "ssh_keys", "resize",
    "priority_support", "custom_hostname",
)


def feature_label(feature: str) -> str:
    return PREMIUM_LABELS.get(feature, feature.replace("_", " ").title())


def describe_features(features: Sequence[str]) -> List[str]:
    return [feature_label(item) for item in features]


__all__ = [
    "Entitlement", "EntitlementService", "FREE_FEATURES", "PREMIUM_FEATURES",
    "PREMIUM_LABELS", "describe_features", "feature_label",
]
