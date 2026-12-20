"""
Entitlements
============

Who may do what is decided here, not in the commands: a command asks the
entitlement whether a feature is allowed and shows the upgrade hint when it is
not.  These tests cover the three modes and the expired case.
"""

from __future__ import annotations

import pytest

from app.entitlement import Entitlement
from app.models import Virtualisation
from conftest import MEMBER_ID


# ── free mode ─────────────────────────────────────────────────────────────────


async def test_free_mode_uses_the_env_specs(free_services):
    entitlement = free_services.entitlements.for_user(MEMBER_ID, username="Test Member")
    assert isinstance(entitlement, Entitlement)
    assert entitlement.mode.value == "free"
    assert entitlement.ram_mb == 4096
    assert entitlement.vcpu == 2
    assert entitlement.disk_gb == 50
    assert entitlement.max_servers == 2
    assert entitlement.ports == 5
    assert entitlement.expires_at is None, "free servers never expire by plan"
    assert entitlement.active is True


async def test_free_mode_allows_both_virtualisation_types(free_services):
    entitlement = free_services.entitlements.for_user(MEMBER_ID)
    assert entitlement.allows_type(Virtualisation.LXC)
    assert entitlement.allows_type(Virtualisation.KVM)


async def test_free_mode_has_no_premium_features(free_services):
    entitlement = free_services.entitlements.for_user(MEMBER_ID)
    for feature in ("snapshots", "live_graphs", "resize", "migrate", "nested_virt"):
        assert entitlement.allows(feature) is False


async def test_quota_counters_follow_the_database(free_services):
    entitlements = free_services.entitlements
    before = entitlements.for_user(MEMBER_ID)
    assert before.servers_left == 2

    from conftest import FakeUser, deployed
    await deployed(free_services, user=FakeUser(MEMBER_ID))
    after = entitlements.for_user(MEMBER_ID, refresh=True)
    assert after.used_servers == 1
    assert after.servers_left == 1
    assert "1/2" in after.server_quota_line


async def test_upgrade_hint_names_a_way_forward(free_services):
    entitlement = free_services.entitlements.for_user(MEMBER_ID)
    hint = entitlement.upgrade_hint("snapshots")
    assert "snapshots" in hint.lower()


async def test_missing_lists_only_the_features_that_are_absent(free_services):
    entitlement = free_services.entitlements.for_user(MEMBER_ID)
    assert entitlement.missing(["snapshots", "live_graphs"]) == ["snapshots", "live_graphs"]
    assert entitlement.missing([]) == []


async def test_entitlement_is_serialisable_for_the_dashboard(free_services):
    payload = free_services.entitlements.for_user(MEMBER_ID).as_dict()
    assert payload["ram_mb"] == 4096
    from app import util
    assert "ram_mb" in util.json_dumps(payload)


# ── invite mode ───────────────────────────────────────────────────────────────


async def test_redeemed_plan_sets_the_specs(invite_services):
    from conftest import FakeUser

    member = FakeUser(MEMBER_ID)
    for index in range(12):
        invite_services.repo.user(str(5000 + index))
        invite_services.invites.register_join(member, FakeUser(str(5000 + index)))

    redemption = invite_services.invites.redeem(MEMBER_ID, "gold")
    assert redemption.plan.name == "Gold"
    assert redemption.cost == 12

    entitlement = invite_services.entitlements.for_user(MEMBER_ID, refresh=True)
    assert entitlement.plan.name == "Gold"
    assert entitlement.ram_mb == 4096
    assert entitlement.vcpu == 2
    assert entitlement.disk_gb == 60
    assert entitlement.ports == 5
    assert entitlement.max_servers == 2
    assert entitlement.allows("snapshots") and entitlement.allows("live_graphs")
    assert entitlement.expires_at is not None


async def test_a_plan_can_be_assigned_by_staff(invite_services):
    entitlement = invite_services.entitlements.assign_plan(MEMBER_ID, "diamond", days=60)
    assert entitlement.plan.name == "Diamond"
    assert entitlement.allows("migrate") and entitlement.allows("priority_support")
    assert entitlement.days_left == pytest.approx(60, abs=1)


async def test_assigning_an_unknown_plan_is_a_lookup_error(invite_services):
    with pytest.raises(LookupError):
        invite_services.entitlements.assign_plan(MEMBER_ID, "plutonium")


async def test_clear_plan_returns_to_the_baseline(invite_services):
    invite_services.entitlements.assign_plan(MEMBER_ID, "gold")
    invite_services.entitlements.clear_plan(MEMBER_ID)
    entitlement = invite_services.entitlements.for_user(MEMBER_ID, refresh=True)
    assert entitlement.allows("snapshots") is False


# ── paid mode ─────────────────────────────────────────────────────────────────


async def test_paid_plans_include_the_paid_defaults(paid_services):
    entitlement = paid_services.entitlements.assign_plan(MEMBER_ID, "pro")
    for feature in ("web_console", "live_graphs", "snapshots", "ssh_keys",
                    "resize", "priority_support", "custom_hostname"):
        assert entitlement.allows(feature), f"{feature} must come with a paid plan"
    assert entitlement.ram_mb == 4096 and entitlement.vcpu == 4


async def test_paid_ladder_is_ordered_by_price(paid_services):
    ladder = paid_services.entitlements.ladder()
    prices = [plan.price for plan in ladder]
    assert prices == sorted(prices)
    assert [plan.name for plan in ladder][:2] == ["Starter", "Basic"]


# ── expiry ────────────────────────────────────────────────────────────────────


async def test_an_expired_plan_keeps_only_read_only_access(invite_services):
    invite_services.entitlements.assign_plan(MEMBER_ID, "gold", days=-1)
    entitlement = invite_services.entitlements.for_user(MEMBER_ID, refresh=True)
    assert entitlement.active is False
    assert entitlement.days_left is not None and entitlement.days_left <= 0
    assert entitlement.allows("snapshots") is False
    assert entitlement.allows("stats") is True, "reading your own stats always works"
    assert entitlement.reason


async def test_extend_pushes_the_expiry_out(invite_services):
    invite_services.entitlements.assign_plan(MEMBER_ID, "gold", days=10)
    before = invite_services.entitlements.for_user(MEMBER_ID, refresh=True).expires_at
    after = invite_services.entitlements.extend(MEMBER_ID, 5)
    assert after is not None and before is not None
    assert (after - before).days == 5


async def test_port_and_server_slots_can_be_adjusted(invite_services):
    entitlements = invite_services.entitlements
    entitlements.assign_plan(MEMBER_ID, "gold")
    assert entitlements.adjust_ports(MEMBER_ID, 2) >= 7
    assert entitlements.adjust_servers(MEMBER_ID, 1) >= 3
