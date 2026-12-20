"""
The guard: who is allowed to do what
====================================

Every privileged action in the bot — a staff command, an admin panel button, a
mode switch — is gated by :class:`app.security.Guard`.  A mistake here is either
a lockout (staff cannot operate during an incident) or a privilege escalation (a
member reconfigures the hosting), so the rules are pinned explicitly.

The three roles are ``owner`` (``BOT_OWNER_ID``), ``staff`` (the ``STAFF_ROLE_ID``
role, ``ADMIN_IDS``, or a guild administrator) and everybody else.  Members are
rate limited; staff are not, because the person responding to an incident is the
one person who must not be throttled by it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Optional

import pytest

from app.security import (
    POLICIES,
    AuditLog,
    PermissionDenied,
    RateLimited,
    RateLimiter,
    ServerContext,
)
from conftest import MEMBER_ID, OWNER_ID, STAFF_ROLE_ID, FakeUser, deployed


class FakeMember:
    """Shaped like ``discord.Member``: an id, roles, and guild permissions."""

    def __init__(self, user_id: int, role_ids: Optional[List[int]] = None, *,
                 administrator: bool = False) -> None:
        self.id = int(user_id)
        self.name = f"member-{user_id}"
        self.roles = [SimpleNamespace(id=int(role)) for role in (role_ids or [])]
        self.guild_permissions = SimpleNamespace(administrator=administrator)
        self.bot = False


class FakeDMUser:
    """A user in a DM: no roles attribute at all."""

    def __init__(self, user_id: int) -> None:
        self.id = int(user_id)
        self.name = f"dm-{user_id}"
        self.bot = False


@pytest.fixture
def guard(free_services):
    return free_services.guard


# ══════════════════════════════════════════════════════════════════════════════
# Who is staff
# ══════════════════════════════════════════════════════════════════════════════


def test_the_owner_is_staff(guard):
    assert guard.is_owner(FakeMember(OWNER_ID))
    assert guard.is_staff(FakeMember(OWNER_ID))


def test_a_member_listed_in_admin_ids_is_staff(services_guard_with_admin_ids):
    guard, extra_id = services_guard_with_admin_ids
    assert guard.is_staff(FakeMember(extra_id)), "ADMIN_IDS grants staff"
    assert not guard.is_owner(FakeMember(extra_id)), "but not ownership"


def test_a_holder_of_the_staff_role_is_staff(guard):
    """Regression: the role check read ``.roles`` off the roles *list*.

    That always yielded no roles, so ``STAFF_ROLE_ID`` did nothing at all and
    every staff-gated command was owner-only in practice.
    """
    assert guard.is_staff(FakeMember(MEMBER_ID, [STAFF_ROLE_ID]))


def test_a_staff_role_among_other_roles_still_counts(guard):
    assert guard.is_staff(FakeMember(MEMBER_ID, [1, 2, STAFF_ROLE_ID, 3]))


def test_a_guild_administrator_is_staff(guard):
    """An admin of the Discord server can run the bot's staff tools."""
    assert guard.is_staff(FakeMember(MEMBER_ID, [1], administrator=True))


def test_an_ordinary_member_is_not_staff(guard):
    assert not guard.is_staff(FakeMember(MEMBER_ID, [1, 2, 3]))
    assert not guard.is_owner(FakeMember(MEMBER_ID, [STAFF_ROLE_ID]))


async def test_without_a_staff_role_configured_nobody_matches_by_role(services):
    """``STAFF_ROLE_ID=0`` must not turn into "every role matches"."""
    container = await services("free", STAFF_ROLE_ID="")
    assert container.config.staff_role_id == 0
    assert not container.guard.is_staff(FakeMember(MEMBER_ID, [0]))
    assert not container.guard.is_staff(FakeMember(MEMBER_ID, [12345]))


def test_a_user_in_a_dm_is_not_staff_and_does_not_crash(guard):
    """No roles attribute at all: the check must answer, not raise."""
    assert not guard.is_staff(FakeDMUser(MEMBER_ID))


def test_roles_are_found_on_the_member_of_a_user_object(guard):
    """Some callers pass a ``User`` whose ``.member`` carries the roles."""
    user = SimpleNamespace(id=MEMBER_ID, member=FakeMember(MEMBER_ID, [STAFF_ROLE_ID]))
    assert guard.is_staff(user)


def test_a_user_with_no_id_is_never_staff(guard):
    assert not guard.is_staff(SimpleNamespace(id=0, roles=[SimpleNamespace(id=STAFF_ROLE_ID)]))
    assert not guard.is_staff(SimpleNamespace(roles=[]))


def test_the_staff_decision_is_cached_and_can_be_invalidated(guard):
    """Caching is why a demotion is not instant — and why ``invalidate`` exists."""
    member = FakeMember(MEMBER_ID, [STAFF_ROLE_ID])
    assert guard.is_staff(member)

    member.roles = []                       # demoted in Discord
    assert guard.is_staff(member), "still cached — that is the documented behaviour"

    guard.invalidate(MEMBER_ID)
    assert not guard.is_staff(member), "invalidate() drops the cached decision"


def test_invalidate_without_an_id_clears_every_cache_entry(guard):
    assert guard.is_staff(FakeMember(MEMBER_ID, [STAFF_ROLE_ID]))
    assert guard._staff_cache
    guard.invalidate()
    assert not guard._staff_cache


# ══════════════════════════════════════════════════════════════════════════════
# Requiring a role
# ══════════════════════════════════════════════════════════════════════════════


def test_require_staff_raises_a_message_an_administrator_can_act_on(guard):
    with pytest.raises(PermissionDenied) as caught:
        guard.require_staff(FakeMember(MEMBER_ID))
    assert caught.value.title == "Staff only"
    assert "staff" in str(caught.value).lower()


def test_require_staff_passes_for_the_owner_and_the_role(guard):
    guard.require_staff(FakeMember(OWNER_ID))
    guard.require_staff(FakeMember(MEMBER_ID, [STAFF_ROLE_ID]))


def test_require_owner_refuses_a_staff_member(guard):
    """Staff manage servers; only the owner changes the configuration."""
    with pytest.raises(PermissionDenied) as caught:
        guard.require_owner(FakeMember(MEMBER_ID, [STAFF_ROLE_ID]))
    assert caught.value.title == "Owner only"


# ══════════════════════════════════════════════════════════════════════════════
# Bans
# ══════════════════════════════════════════════════════════════════════════════


def test_a_banned_member_is_reported_as_banned(guard, free_services):
    assert not guard.is_banned(MEMBER_ID)
    free_services.repo.update_user(MEMBER_ID, banned=1)
    assert guard.is_banned(MEMBER_ID)


def test_an_unknown_member_is_not_banned(guard):
    assert not guard.is_banned(999999999999999999)


# ══════════════════════════════════════════════════════════════════════════════
# Rate limiting
# ══════════════════════════════════════════════════════════════════════════════


def test_a_member_is_throttled_after_the_burst(guard):
    member = FakeMember(MEMBER_ID)
    budget = POLICIES["provision"].burst        # the tightest policy
    for _ in range(budget):
        guard.throttle(member, "provision")
    with pytest.raises(RateLimited) as caught:
        guard.throttle(member, "provision")
    assert caught.value.retry_after > 0
    assert "slow down" in str(caught.value).lower()


def test_staff_are_never_throttled(guard):
    """The person handling an incident must not be locked out by their own work."""
    staff = FakeMember(MEMBER_ID, [STAFF_ROLE_ID])
    for _ in range(POLICIES["provision"].burst * 4):
        guard.throttle(staff, "provision")      # must not raise


def test_the_owner_is_never_throttled(guard):
    for _ in range(POLICIES["provision"].burst * 4):
        guard.throttle(FakeMember(OWNER_ID), "provision")


def test_throttling_is_per_member_not_global(guard):
    """One member's burst must not cost another member their allowance."""
    first = FakeMember(MEMBER_ID)
    second = FakeMember(MEMBER_ID + 1)
    for _ in range(POLICIES["provision"].burst + 1):
        try:
            guard.throttle(first, "provision")
        except RateLimited:
            pass
    guard.throttle(second, "provision")          # must not raise


def test_repeated_abuse_escalates_to_a_lockout(guard):
    """Ignoring a throttle long enough costs a lockout, not just a wait."""
    member = FakeMember(MEMBER_ID)
    policy = POLICIES["provision"]
    refused = 0
    for _ in range(policy.burst + policy.abuse_threshold + 2):
        try:
            guard.throttle(member, "provision")
        except RateLimited:
            refused += 1
    assert refused > policy.burst, "the burst was exhausted"
    assert guard.limiter.locked(member.id) > 0, "the abuse threshold locks the member out"


def test_reset_clears_a_throttle(guard):
    member = FakeMember(MEMBER_ID)
    with pytest.raises(RateLimited):
        for _ in range(POLICIES["provision"].burst + 1):
            guard.throttle(member, "provision")
    guard.limiter.reset(member.id)
    guard.throttle(member, "provision")          # must not raise


def test_the_limiter_reports_what_it_blocked():
    limiter = RateLimiter()
    assert limiter.stats()["blocked_events"] == 0
    for _ in range(POLICIES["command"].burst):
        limiter.enforce(MEMBER_ID, "command")
    with pytest.raises(RateLimited):
        limiter.enforce(MEMBER_ID, "command")
    assert limiter.stats()["buckets"] == 1


def test_a_lockout_is_counted_in_the_stats(guard):
    """``!status`` reports how many people are currently locked out."""
    member = FakeMember(MEMBER_ID)
    policy = POLICIES["provision"]
    for _ in range(policy.burst + policy.abuse_threshold + 2):
        try:
            guard.throttle(member, "provision")
        except RateLimited:
            pass
    assert guard.limiter.stats()["lockouts"] >= 1


# ══════════════════════════════════════════════════════════════════════════════
# Server context
# ══════════════════════════════════════════════════════════════════════════════


async def test_an_unknown_server_has_no_context(guard):
    assert guard.context("no-such-server") is None


async def test_a_deployed_server_resolves_to_its_owner(guard, free_services):
    outcome = await deployed(free_services, user=FakeUser(MEMBER_ID))
    name = outcome["server"]["name"]
    context = guard.context(name)
    assert isinstance(context, ServerContext)
    assert context.name == name
    assert context.user_id == str(MEMBER_ID)
    assert context.as_dict()["name"] == name


# ══════════════════════════════════════════════════════════════════════════════
# The audit trail
# ══════════════════════════════════════════════════════════════════════════════


def test_an_action_is_recorded_with_actor_target_and_outcome(free_services):
    audit = free_services.audit
    audit.record("test.action", FakeUser(OWNER_ID), target="node1", detail="because")
    rows = audit.entries(limit=10, action="test.action")
    assert rows, "the entry should be readable straight back"
    assert rows[0]["target"] == "node1"
    assert rows[0]["detail"] == "because"
    assert rows[0]["actor"] == str(OWNER_ID)


def test_a_failed_action_is_recorded_as_failed(free_services):
    free_services.audit.record("test.failure", None, success=False)
    rows = free_services.audit.entries(limit=5, action="test.failure")
    assert rows and not rows[0]["success"]


def test_entries_can_be_filtered_by_action(free_services):
    free_services.audit.record("one.action", None)
    free_services.audit.record("two.action", None)
    assert all(row["action"] == "one.action"
               for row in free_services.audit.entries(limit=20, action="one.action"))


def test_the_summary_counts_the_recent_window(free_services):
    free_services.audit.record("counted.action", None)
    free_services.audit.record("counted.action", None)
    summary = free_services.audit.summary(hours=24)
    assert summary.get("counted.action", 0) == 2


def test_audit_survives_a_bad_actor_object(free_services):
    """Auditing is best effort: it must never be the thing that raises."""
    free_services.audit.record("odd.actor", object())
    assert free_services.audit.entries(limit=5, action="odd.actor")


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
async def services_guard_with_admin_ids(services):
    """A guard whose config lists an extra administrator id."""
    extra = 444444444444444444
    container = await services("free", ADMIN_IDS=str(extra))
    return container.guard, extra
