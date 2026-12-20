"""
Invite economy
==============

Invites are a currency, so the rules that matter are the ones that stop it being
counterfeited or lost: one credit per join, no credit for inviting yourself, a
redemption that cannot overspend, and a stay bonus that cannot be claimed twice
in one day.
"""

from __future__ import annotations

import datetime

import pytest

from app import util
from app.invites import InviteError
from conftest import MEMBER_ID, FakeUser


@pytest.fixture
def invites(invite_services):
    return invite_services.invites


def join(container, inviter: FakeUser, count: int, start: int = 6000) -> None:
    """Credit ``count`` real joins to ``inviter``."""
    for offset in range(count):
        invitee = FakeUser(start + offset, f"Invitee {offset}")
        container.repo.user(invitee.id)
        assert container.invites.register_join(inviter, invitee) is True


# ── earning ───────────────────────────────────────────────────────────────────


async def test_each_join_credits_one_invite(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    join(invite_services, member, 3)
    balance = invites.balance(MEMBER_ID)
    assert balance.total == 3
    assert balance.left == 3
    assert balance.bonus == 0
    assert balance.spent == 0
    assert balance.real == 3


async def test_the_inviter_row_is_created_on_demand(invite_services, invites):
    # Somebody who invites from another client has never spoken to the bot, so
    # no users row exists yet — the credit must still land.
    stranger = FakeUser(999999999999999999)
    join(invite_services, stranger, 2, start=7000)
    assert invites.balance(stranger.id).left == 2


async def test_inviting_yourself_earns_nothing(invites):
    member = FakeUser(MEMBER_ID)
    assert invites.register_join(member, member) is False
    assert invites.balance(MEMBER_ID).left == 0


async def test_the_same_join_is_never_credited_twice(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    invitee = FakeUser(8001)
    assert invites.register_join(member, invitee) is True
    assert invites.register_join(member, invitee) is False
    assert invites.balance(MEMBER_ID).left == 1


async def test_a_leaving_member_takes_the_invite_back(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    invitee = FakeUser(8002)
    invites.register_join(member, invitee)
    assert invites.register_leave(member, invitee) is True
    assert invites.balance(MEMBER_ID).left == 0


async def test_leaving_never_pushes_the_balance_negative(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    join(invite_services, member, 3, start=8003)
    invites.redeem(MEMBER_ID, "bronze")           # spends all three
    for offset in range(3):
        invites.register_leave(member, FakeUser(8003 + offset))
    assert invites.balance(MEMBER_ID).left >= 0


async def test_staff_can_grant_bonus_invites(invites):
    balance = invites.grant_bonus(MEMBER_ID, 5, reason="event prize")
    assert balance.bonus == 5
    assert balance.left == 5
    assert balance.total == 5


async def test_the_stay_bonus_is_paid_once_per_day(invite_services, invites):
    joined = util.utcnow() - datetime.timedelta(hours=25)
    first = invites.award_stay_bonus([(FakeUser(MEMBER_ID), joined)])
    assert first.get(str(MEMBER_ID), 0) >= 1
    second = invites.award_stay_bonus([(FakeUser(MEMBER_ID), joined)])
    assert second.get(str(MEMBER_ID), 0) == 0, "the same day must not pay twice"


async def test_a_member_who_has_not_stayed_long_enough_earns_no_bonus(invites):
    joined = util.utcnow() - datetime.timedelta(minutes=5)
    assert invites.award_stay_bonus([(FakeUser(MEMBER_ID), joined)]) == {}


# ── spending ──────────────────────────────────────────────────────────────────


async def test_redeeming_spends_exactly_the_plan_cost(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    join(invite_services, member, 12)
    redemption = invites.redeem(MEMBER_ID, "gold")
    assert redemption.plan.name == "Gold"
    assert redemption.cost == 12
    assert redemption.days == 30
    assert redemption.balance.left == 0


async def test_redeeming_with_too_few_invites_is_refused(invites):
    with pytest.raises(InviteError) as info:
        invites.redeem(MEMBER_ID, "obsidian")
    assert "Obsidian" in str(info.value)
    assert invites.balance(MEMBER_ID).left == 0


async def test_a_double_click_cannot_buy_twice(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    join(invite_services, member, 12)
    invites.redeem(MEMBER_ID, "gold")
    with pytest.raises(InviteError):
        invites.redeem(MEMBER_ID, "gold")
    assert invites.balance(MEMBER_ID).left == 0
    row = invite_services.repo.user(MEMBER_ID)
    assert int(row["invites_left"]) == 0


async def test_an_unknown_plan_name_is_refused(invites):
    with pytest.raises(InviteError):
        invites.redeem(MEMBER_ID, "unobtainium")


async def test_a_plan_can_be_redeemed_by_name_or_key(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    join(invite_services, member, 3)
    assert invites.redeem(MEMBER_ID, "bronze").plan.name == "Bronze"
    join(invite_services, member, 6, start=6100)
    assert invites.redeem(MEMBER_ID, "Silver").plan.name == "Silver"


async def test_staff_can_refund_a_redemption(invites):
    invites.grant_bonus(MEMBER_ID, 5)
    invites.refund(MEMBER_ID, 3, reason="goodwill")
    assert invites.balance(MEMBER_ID).left == 8


# ── reporting ─────────────────────────────────────────────────────────────────


async def test_progress_marks_every_plan(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    join(invite_services, member, 6)
    progress = invites.progress(MEMBER_ID)
    assert len(progress) == 6, "one row per invite plan"
    for plan, needed, reached in progress:
        assert isinstance(needed, int)
        assert isinstance(reached, bool)
    assert progress[0][2] is True, "Bronze costs 3 and the member has 6"
    assert progress[-1][2] is False, "Obsidian costs 60"


async def test_leaderboard_is_ordered_by_invites(invite_services, invites):
    first, second = FakeUser(MEMBER_ID), FakeUser(8100)
    join(invite_services, first, 5, start=8200)
    join(invite_services, second, 2, start=8300)
    board = invites.leaderboard(limit=10)
    assert board[0].left >= board[1].left
    assert str(board[0].user_id) == str(MEMBER_ID)


async def test_summary_and_payload_are_render_safe(invites):
    invites.grant_bonus(MEMBER_ID, 4)
    balance = invites.balance(MEMBER_ID, username="Test Member")
    assert "🎟️" in balance.summary()
    payload = balance.as_dict()
    assert payload["left"] == 4
    assert "left" in util.json_dumps(payload)


async def test_progress_reports_how_far_off_the_next_plan_is(invite_services, invites):
    member = FakeUser(MEMBER_ID)
    join(invite_services, member, 1)
    upcoming = [(plan.name, missing) for plan, missing, reached
                in invites.progress(MEMBER_ID) if missing > 0]
    assert upcoming[0] == ("Bronze", 2), "Bronze costs 3 and the member has 1"


async def test_stats_summarise_the_economy(invite_services, invites):
    join(invite_services, FakeUser(MEMBER_ID), 2)
    stats = invites.stats()
    assert stats["members_tracked"] >= 1
    assert stats["invites_total"] >= 2
    assert stats["invites_left"] >= 2
    assert stats["plans"] == 6


# ── mode gating ───────────────────────────────────────────────────────────────


async def test_the_invite_economy_is_off_in_free_mode(free_services):
    assert free_services.invites.enabled is False
    with pytest.raises(InviteError):
        free_services.invites.redeem(MEMBER_ID, "gold")


async def test_the_invite_economy_is_off_in_paid_mode(paid_services):
    assert paid_services.invites.enabled is False
