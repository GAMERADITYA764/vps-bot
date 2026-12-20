"""
Invite tracking (invite mode)
=============================

Invite mode is how the hosting grows: members invite people, collect invites,
and spend them on a plan.  The tracker mirrors the well-known "Falcon style"
invite cards — **total**, **left**, **bonus** and a **leaderboard** — so a user
can see at a glance what they have earned and what they can still claim.

Three numbers, and why they are separate
----------------------------------------
``total``
    Every member this user has ever brought in.  Never decreases, so the
    leaderboard is honest even when people leave.
``left``
    Spendable balance.  Redeeming a plan subtracts from it; a member leaving
    subtracts one.
``bonus``
    Invites granted by staff or by staying-time rewards.  Kept apart so a
    promotion cannot be confused with real growth, and so ``left`` can be
    rebuilt as ``total - spent + bonus`` if the ledger ever needs an audit.

Redemption is atomic: the balance is checked and deducted inside one
transaction, so two clicks on the same button can never claim the same plan
twice.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import util
from .config import Config, HostingMode, Plan
from .db import Repository

LOGGER = logging.getLogger("invites")


class InviteError(Exception):
    """A redemption failed; ``message`` is safe to show the user."""


@dataclass
class InviteBalance:
    """One member's invite position."""

    user_id: str
    username: str = ""
    total: int = 0
    left: int = 0
    bonus: int = 0
    spent: int = 0
    invited: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def real(self) -> int:
        """Invites earned from actual members (``total`` minus granted bonus)."""
        return max(0, self.total - self.bonus)

    def summary(self) -> str:
        return f"🎟️ **{self.left}** left • **{self.total}** total • ✨ **{self.bonus}** bonus"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "total": self.total,
            "left": self.left,
            "bonus": self.bonus,
            "spent": self.spent,
            "invited": len(self.invited),
        }


@dataclass
class Redemption:
    """Result of spending invites on a plan."""

    plan: Plan
    cost: int
    balance: InviteBalance
    days: int
    user_id: str
    at: datetime = field(default_factory=util.utcnow)


class InviteService:
    """Invite ledger, balance queries and plan redemption."""

    def __init__(self, config: Config, repo: Repository,
                 entitlements: Optional[Any] = None) -> None:
        self.config = config
        self.repo = repo
        self.entitlements = entitlements

    # ── mode guard ───────────────────────────────────────────────────────────
    @property
    def enabled(self) -> bool:
        return self.config.mode is HostingMode.INVITE

    def require_enabled(self) -> None:
        if not self.enabled:
            raise InviteError(
                f"This hosting runs in **{self.config.mode.label}** mode, so invites are not "
                f"used here."
            )

    @property
    def plans(self) -> List[Plan]:
        """The six invite plans, cheapest first."""
        return sorted(self.config.invite_plans, key=lambda p: p.cost)

    # ── balance ──────────────────────────────────────────────────────────────
    def balance(self, user_id: Any, *, username: str = "") -> InviteBalance:
        row = self.repo.user(user_id)
        if username:
            self.repo.touch_user(user_id, username=username)
        invited = self.repo.invites_by(user_id)
        total = int(row.get("invites_total", 0) or 0)
        left = int(row.get("invites_left", 0) or 0)
        bonus = int(row.get("invites_bonus", 0) or 0)
        return InviteBalance(
            user_id=str(row.get("user_id", user_id)),
            username=str(row.get("username") or username or ""),
            total=total,
            left=left,
            bonus=bonus,
            spent=max(0, total - left),
            invited=invited,
        )

    def leaderboard(self, *, limit: int = 10) -> List[InviteBalance]:
        rows = self.repo.invite_leaders(limit=limit)
        return [
            InviteBalance(
                user_id=str(row["user_id"]),
                username=str(row.get("username") or ""),
                total=int(row.get("invites_total", 0) or 0),
                left=int(row.get("invites_left", 0) or 0),
                bonus=int(row.get("invites_bonus", 0) or 0),
                spent=max(0, int(row.get("invites_total", 0) or 0) - int(row.get("invites_left", 0) or 0)),
            )
            for row in rows
        ]

    def progress(self, user_id: Any) -> List[Tuple[Plan, int, bool]]:
        """``(plan, invites still needed, claimable now)`` for every invite plan.

        A zero-cost plan is always claimable; anything else is claimable once
        the balance covers it.
        """
        balance = self.balance(user_id)
        out: List[Tuple[Plan, int, bool]] = []
        for plan in self.plans:
            missing = max(0, plan.cost - balance.left)
            out.append((plan, missing, plan.cost == 0 or missing == 0))
        return out

    # ── ledger writes ────────────────────────────────────────────────────────
    def register_join(self, inviter: Any, invitee: Any, *, guild: Any = None,
                      code: str = "") -> bool:
        """Credit one invite. ``False`` when the pair was already recorded."""
        if not self.enabled:
            return False
        inviter_id = getattr(inviter, "id", inviter)
        invitee_id = getattr(invitee, "id", invitee)
        if str(inviter_id) == str(invitee_id):
            return False
        created = self.repo.add_invite(inviter_id, invitee_id,
                                       guild=getattr(guild, "id", guild) or "", code=code)
        if created:
            LOGGER.info("[invites] %s invited %s", inviter_id, invitee_id)
        return created

    def register_leave(self, inviter: Any, invitee: Any) -> bool:
        """Take one invite back when an invited member leaves."""
        if not self.enabled:
            return False
        return self.repo.remove_invite(getattr(inviter, "id", inviter),
                                       getattr(invitee, "id", invitee))

    def grant_bonus(self, user_id: Any, amount: int, *, reason: str = "",
                    actor: Any = None) -> InviteBalance:
        """Staff-granted invites (event prizes, compensation, promotions)."""
        amount = int(amount)
        row = self.repo.user(user_id)
        bonus = int(row.get("invites_bonus", 0) or 0) + amount
        left = max(0, int(row.get("invites_left", 0) or 0) + amount)
        total = max(0, int(row.get("invites_total", 0) or 0) + max(0, amount))
        self.repo.update_user(user_id, invites_bonus=max(0, bonus), invites_left=left,
                              invites_total=total)
        meta = row.get("meta") or {}
        if isinstance(meta, str):
            meta = util.json_loads(meta, {})
        meta.setdefault("bonus_history", []).append({
            "amount": amount, "reason": util.strip_control(reason)[:200],
            "by": str(getattr(actor, "id", actor or "system")),
            "at": util.utcnow().isoformat(timespec="seconds"),
        })
        meta["bonus_history"] = meta["bonus_history"][-30:]
        self.repo.update_user(user_id, meta=meta)
        return self.balance(user_id)

    def sync_from_guild(self, guild_invites: Sequence[Dict[str, Any]]) -> Dict[str, int]:
        """Reconcile against Discord's own invite uses (admin repair tool).

        ``guild_invites`` is a list of ``{"inviter": id, "uses": n}`` dicts built
        from ``guild.invites()``.  Returns ``{user_id: delta}`` for what changed.
        """
        deltas: Dict[str, int] = {}
        if not self.enabled:
            return deltas
        for entry in guild_invites:
            user_id = str(entry.get("inviter") or "")
            if not user_id:
                continue
            uses = int(entry.get("uses", 0) or 0)
            row = self.repo.user(user_id)
            current = int(row.get("invites_total", 0) or 0)
            if uses == current:
                continue
            delta = uses - current
            self.repo.update_user(
                user_id,
                invites_total=max(0, current + delta),
                invites_left=max(0, int(row.get("invites_left", 0) or 0) + delta),
            )
            deltas[user_id] = delta
        return deltas

    # ── redemption ───────────────────────────────────────────────────────────
    def redeem(self, user_id: Any, plan_key: str, *, actor: Any = None) -> Redemption:
        """Spend invites on a plan.

        The whole operation is one database transaction: the balance is read,
        checked and decremented atomically, so double-clicking a button cannot
        buy the same plan twice.
        """
        self.require_enabled()
        plan = self._plan(plan_key)
        if plan is None:
            raise InviteError(f"No invite plan named `{plan_key}`.")
        if plan.cost <= 0:
            # The free plan is a claim, not a purchase.
            self._apply_plan(user_id, plan, actor=actor)
            return Redemption(plan=plan, cost=0, balance=self.balance(user_id),
                              days=plan.lifetime_days or plan.period_days,
                              user_id=str(user_id))

        spent = self.repo.spend_invites(user_id, plan.cost)
        if not spent:
            balance = self.balance(user_id)
            missing = plan.cost - balance.left
            raise InviteError(
                f"**{plan.name}** costs 🎟️ **{plan.cost}** invites and you have "
                f"**{balance.left}**. You need **{missing}** more."
            )
        self._apply_plan(user_id, plan, actor=actor)
        LOGGER.info("[invites] %s redeemed %s for %d invite(s)", user_id, plan.name, plan.cost)
        return Redemption(plan=plan, cost=plan.cost, balance=self.balance(user_id),
                          days=plan.lifetime_days or plan.period_days,
                          user_id=str(user_id))

    def _plan(self, key: str) -> Optional[Plan]:
        wanted = str(key).strip().lower()
        for plan in self.plans:
            if plan.key.lower() == wanted or plan.name.lower() == wanted:
                return plan
        # Allow ``3`` to mean "the third plan".
        if wanted.isdigit():
            plans = self.config.invite_plans
            index = int(wanted)
            if 1 <= index <= len(plans):
                return plans[index - 1]
        return None

    def _apply_plan(self, user_id: Any, plan: Plan, *, actor: Any = None) -> None:
        if self.entitlements is not None:
            self.entitlements.assign_plan(user_id, plan.key,
                                          days=plan.lifetime_days or plan.period_days,
                                          actor=actor)
        else:
            self.repo.set_plan(user_id, plan.key, mode=HostingMode.INVITE.value)

    def refund(self, user_id: Any, amount: int, *, reason: str = "") -> None:
        """Give invites back (a failed deployment, a staff correction)."""
        self.repo.refund_invites(user_id, max(0, int(amount)))
        if reason:
            LOGGER.info("[invites] refunded %s to %s (%s)", amount, user_id, reason)

    # ── stay-time bonus ──────────────────────────────────────────────────────
    def award_stay_bonus(self, members: Sequence[Tuple[Any, datetime]]) -> Dict[str, int]:
        """Grant bonus invites to members who have stayed long enough.

        ``members`` is ``(user, joined_at)`` pairs from the guild.  With
        ``INVITE_BONUS_PER_STAY_HOURS=24`` a member earns one bonus invite per
        full day stayed, credited once per day by a cooldown key.
        """
        per_hours = int(self.config.invite_bonus_per_stay_hours or 0)
        awarded: Dict[str, int] = {}
        if not self.enabled or per_hours <= 0:
            return awarded
        now = util.utcnow()
        for member, joined in members:
            if joined is None:
                continue
            hours = max(0.0, (now - joined).total_seconds() / 3600)
            earned = int(hours // per_hours)
            if earned <= 0:
                continue
            user_id = str(getattr(member, "id", member))
            key = f"stay_bonus:{user_id}"
            active, _, _ = self.repo.cooldown(key)
            if active:
                continue
            row = self.repo.user(user_id)
            meta = row.get("meta") or {}
            if isinstance(meta, str):
                meta = util.json_loads(meta, {})
            already = int(meta.get("stay_bonus_awarded", 0) or 0)
            delta = earned - already
            if delta <= 0:
                self.repo.set_cooldown(key, 3600, "stay bonus up to date")
                continue
            self.grant_bonus(user_id, delta, reason=f"{earned} day(s) of membership")
            meta["stay_bonus_awarded"] = earned
            self.repo.update_user(user_id, meta=meta)
            self.repo.set_cooldown(key, 3600, "stay bonus credited")
            awarded[user_id] = delta
        return awarded

    # ── reporting ────────────────────────────────────────────────────────────
    def stats(self) -> Dict[str, Any]:
        rows = self.repo.db.all(
            "SELECT COUNT(*) AS n, COALESCE(SUM(invites_total), 0) AS total, "
            "COALESCE(SUM(invites_left), 0) AS left FROM users"
        )
        row = rows[0] if rows else {}
        return {
            "members_tracked": int(row.get("n", 0) or 0),
            "invites_total": int(row.get("total", 0) or 0),
            "invites_left": int(row.get("left", 0) or 0),
            "plans": len(self.plans),
        }


__all__ = ["InviteBalance", "InviteError", "InviteService", "Redemption"]
