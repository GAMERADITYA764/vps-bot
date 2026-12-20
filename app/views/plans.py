"""
Plan views
==========

The commercial side of the UI.  Only the panels belonging to the **active**
``OPERATING_MODE`` are ever instantiated — the command layer does not register
the other modes' commands, and these views are the buttons behind them.

Invite mode
-----------
:class:`InviteCard`
    The "Falcon style" invite card: total / left / bonus, a progress bar
    towards the next plan, the leaderboard and the claim button.
:class:`PlansView`
    All six invite plans with what each unlocks, and a claim button per plan.

Paid mode
---------
:class:`PaidPlansView`
    All five paid plans, side-by-side comparison, and an "activate" button that
    records the order and grants the entitlement (payment itself happens
    outside the bot — the operator confirms it, or a webhook does).

Free mode has no plans UI at all: ``.env`` fixes the specs, so the deploy panel
shows them and that is the end of it.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import discord

from .. import theme, util
from ..config import HostingMode, Plan
from ..invites import InviteError
from ..security import PermissionDenied
from .base import BaseView, Paginator, confirm_action, deny, options_for, respond

LOGGER = logging.getLogger("views.plans")

MEDALS = ("🥇", "🥈", "🥉")


# ═════════════════════════════════════════════════════════════════════════════
# Invite mode
# ═════════════════════════════════════════════════════════════════════════════


async def claim_plan(view: BaseView, interaction: discord.Interaction, key: str) -> None:
    """Confirm, deduct and grant one invite plan.

    Shared by :class:`InviteCard` and :class:`PlansView` so the confirmation
    text and the audit entry are identical wherever the claim starts.
    """
    services = view.services
    invites = services.invites
    if not key:
        return
    balance = await util.run_blocking(invites.balance, interaction.user.id)
    plan = services.config.plan(key) or invites._plan(key)
    if plan is None:
        await deny(interaction, "That plan no longer exists.", title="Unknown plan")
        return
    if plan.cost > 0:
        confirmed = await confirm_action(
            interaction, services,
            title=f"Claim {plan.name} for 🎟️ {plan.cost} invites?",
            detail=(
                f"You have 🎟️ **{balance.left}** invites. Claiming deducts "
                f"**{plan.cost}**, leaving **{max(0, balance.left - plan.cost)}**.\n\n"
                f"**{plan.name}** gives you:\n"
                f"• {plan.specs}\n"
                f"• {plan.max_servers} server slot(s) • {plan.ports} port(s)\n"
                + (f"• {util.human_list(plan.premium_features, limit=5)}\n"
                   if plan.premium_features else "")
                + (f"• {plan.lifetime_days} day renewal cycle"
                   if plan.lifetime_days else "• no expiration")
            ),
            confirm_label="Claim plan", emoji="🎟️",
            style=discord.ButtonStyle.success,
        )
        if not confirmed:
            return
    try:
        redemption = await util.run_blocking(
            invites.redeem, interaction.user.id, key, actor=interaction.user)
    except InviteError as exc:
        await deny(interaction, str(exc), title="Cannot claim")
        return
    services.audit.record("invite.claim", interaction.user, target=redemption.plan.name,
                          detail=f"cost={redemption.cost}")
    view.author_id = int(interaction.user.id)
    with contextlib.suppress(Exception):
        await view.refresh()
    card = theme.success(
        f"🎉 {redemption.plan.name} claimed",
        f"{redemption.plan.specs}\n\n"
        f"🎟️ Spent **{redemption.cost}** • **{redemption.balance.left}** invites left\n"
        f"-# {redemption.plan.max_servers} server slot(s), {redemption.plan.ports} port(s), "
        f"{', '.join(t.value.upper() for t in redemption.plan.allowed_types)}",
        theme=view.theme,
    )
    if redemption.plan.premium_features:
        theme.add_field(card, "✨ Newly unlocked",
                        "\n".join(f"• {item}" for item in
                                  redemption.plan.premium_features[:8]), False)
    card.add_field(name="Next", value=f"Press **Deploy** or run "
                                      f"`{view.config.prefix}deploy` to build a server "
                                      f"with your new specs.", inline=False)
    await respond(interaction, embed=card, ephemeral=True)


class InviteCard(BaseView):
    """A member's invite position, with the claim buttons attached."""

    lock_to_author = False

    def __init__(self, services: Any, author_id: int, *, timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.invites = services.invites

    async def render(self) -> discord.Embed:
        balance = await util.run_blocking(self.invites.balance, self.author_id)
        progress = await util.run_blocking(self.invites.progress, self.author_id)
        leaders = await util.run_blocking(self.invites.leaderboard, limit=5)
        config = self.config

        card = theme.embed(
            f"🎟️ Your invites • {config.branding.name}",
            f"{balance.summary()}\n\n"
            f"-# Invite people with your Discord invite link. Every member who joins "
            f"credits **{config.invite_reward_per_join}** invite(s) to you, and spending "
            f"them on a plan deducts the cost.",
            "vault", theme=self.theme,
        )

        # Progress towards the next affordable plan.
        upcoming = [item for item in progress if item[1] > 0]
        claimable = [item for item in progress if item[2] and item[0].cost > 0]
        if upcoming:
            plan, missing, _ = min(upcoming, key=lambda item: item[1])
            card.add_field(
                name="Next plan",
                value=util.non_empty(
                    f"**{plan.name}** — {missing} more invite(s)\n"
                    f"{theme.bar(max(0, plan.cost - missing), plan.cost, width=14)}"
                ),
                inline=False,
            )
        if claimable:
            card.add_field(
                name="✅ Ready to claim",
                value=util.non_empty(util.human_list(
                    [f"**{plan.name}** ({plan.cost})" for plan, _, _ in claimable])),
                inline=False,
            )

        # Leaderboard.
        if leaders:
            lines = []
            for index, entry in enumerate(leaders):
                medal = MEDALS[index] if index < len(MEDALS) else f"`{index + 1}.`"
                label = entry.username or entry.user_id
                lines.append(f"{medal} **{util.truncate(label, 24)}** — "
                             f"🎟️ {entry.total} total • {entry.left} left")
            card.add_field(name="🏆 Leaderboard", value=util.non_empty("\n".join(lines)),
                           inline=False)

        current = self.services.entitlements.for_user(self.author_id)
        theme.add_field(card, "Your plan",
                        f"**{current.plan.name}** • {current.specs_line()}"
                        + (f"\n-# {theme.expiry_line(current.expires_at)}"
                           if current.expires_at else "\n-# no expiration"),
                        False)
        self._sync(balance, progress)
        return card

    def _sync(self, balance: Any, progress: Sequence[Tuple[Plan, int, bool]]) -> None:
        self.claim.options = options_for([
            (plan.key,
             f"{'✅' if claimable else '🔒'} {plan.name} — 🎟️ {plan.cost}",
             f"{util.mb_to_text(plan.ram_mb)} • {plan.vcpu} vCPU • {plan.disk_gb} GB • "
             f"{plan.max_servers} server(s)")
            for plan, missing, claimable in progress
        ][:24]) if progress else options_for([("", "No invite plans configured", "")])
        self.claim.disabled = not progress
        self.claim.placeholder = f"Claim a plan — 🎟️ {balance.left} available"

    @discord.ui.select(placeholder="Claim a plan with your invites", min_values=1,
                       max_values=1, row=0)
    async def claim(self, interaction: discord.Interaction,
                    select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        await claim_plan(self, interaction, str(select.values[0]))

    @discord.ui.button(label="Leaderboard", style=discord.ButtonStyle.secondary, emoji="🏆",
                       row=1)
    async def leaderboard(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        leaders = await util.run_blocking(self.invites.leaderboard, limit=25)
        if not leaders:
            await respond(interaction, embed=theme.info(
                "Nobody yet", "Be the first — invite a friend.", theme=self.theme),
                ephemeral=True)
            return
        pages: List[discord.Embed] = []
        per_page = 10
        for start in range(0, len(leaders), per_page):
            chunk = leaders[start:start + per_page]
            page = theme.embed(
                "🏆 Invite leaderboard",
                f"-# Top inviters of {self.config.branding.name}",
                "vault", theme=self.theme, thumbnail=False,
            )
            lines = []
            for offset, entry in enumerate(chunk):
                index = start + offset
                medal = MEDALS[index] if index < len(MEDALS) else f"`{index + 1}.`"
                label = entry.username or entry.user_id
                lines.append(f"{medal} **{util.truncate(label, 28)}** — "
                             f"🎟️ {entry.total} total • {entry.left} left • ✨ {entry.bonus} bonus")
            page.add_field(name="rank", value=util.non_empty("\n".join(lines)), inline=False)
            pages.append(page)
        paginator = Paginator(self.services, interaction.user.id, pages=pages, lock=False)
        await respond(interaction, embed=paginator.current, view=paginator, ephemeral=True)

    @discord.ui.button(label="All plans", style=discord.ButtonStyle.primary, emoji="📜", row=1)
    async def plans(self, interaction: discord.Interaction,
                    button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        view = PlansView(self.services, interaction.user.id)
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="How invites work", style=discord.ButtonStyle.secondary,
                       emoji="❓", row=1)
    async def how(self, interaction: discord.Interaction,
                  button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        config = self.config
        card = theme.info(
            "How invites work",
            "1. Share your Discord invite link (Server Settings → Invite People).\n"
            "2. When somebody joins through it, you earn "
            f"**{config.invite_reward_per_join}** invite.\n"
            "3. Spend invites on a plan from the **Claim** list — the cost is deducted.\n"
            "4. If an invited member leaves, one invite is taken back.\n"
            "5. Deploy a server with your plan's specs.",
            theme=self.theme,
        )
        if config.invite_bonus_per_stay_hours:
            theme.add_field(card, "Stay bonus",
                            f"✨ 1 bonus invite per {config.invite_bonus_per_stay_hours} "
                            f"hour(s) an invited member stays.", False)
        theme.add_field(card, "Your numbers",
                        f"`total` = everyone you invited (never drops) • "
                        f"`left` = spendable • `bonus` = granted by staff or stay time",
                        False)
        await respond(interaction, embed=card, ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


class PlansView(BaseView):
    """The six invite plans side by side."""

    lock_to_author = False

    def __init__(self, services: Any, author_id: int, *, timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.plans: List[Plan] = list(services.config.invite_plans)

    async def render(self) -> discord.Embed:
        balance = await util.run_blocking(self.services.invites.balance, self.author_id)
        current = self.services.entitlements.for_user(self.author_id)
        card = theme.embed(
            f"📜 Invite plans • {self.config.branding.name}",
            f"🎟️ You have **{balance.left}** invites available "
            f"({balance.total} earned, {balance.bonus} bonus).\n\n"
            f"-# Claim from the list below; the cost is deducted from your balance.",
            "vault", theme=self.theme,
        )
        for index, plan in enumerate(self.plans, start=1):
            claimable = plan.cost <= balance.left
            badge = "✅ claimable" if claimable else f"🔒 {plan.cost - balance.left} more needed"
            if plan.key == current.plan.key:
                badge = "⭐ your current plan"
            lines = [
                f"`{index}.` **{plan.name}** — 🎟️ **{plan.cost}** invites — {badge}",
                f"-# {plan.specs} • {plan.max_servers} server(s) • {plan.ports} port(s)",
                f"-# {' + '.join(t.value.upper() for t in plan.allowed_types)}"
                + (f" • {plan.lifetime_days} day cycle" if plan.lifetime_days else " • no expiry"),
            ]
            if plan.premium_features:
                lines.append(f"-# ✨ {util.human_list(plan.premium_features, limit=6)}")
            card.add_field(name=util.truncate(plan.name, 200),
                           value=util.non_empty("\n".join(lines)), inline=False)
        card.add_field(
            name="Comparison",
            value=util.code_block(theme.compare_table(self.plans, mode="invite"), limit=1000),
            inline=False,
        )
        self.claim.options = options_for([
            (plan.key, f"{plan.name} — 🎟️ {plan.cost}", plan.specs)
            for plan in self.plans
        ][:24]) if self.plans else options_for([("", "No plans configured", "")])
        return card

    @discord.ui.select(placeholder="Claim a plan", min_values=1, max_values=1, row=0)
    async def claim(self, interaction: discord.Interaction,
                    select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        await claim_plan(self, interaction, str(select.values[0]))

    @discord.ui.button(label="Back to my invites", style=discord.ButtonStyle.secondary,
                       emoji="🎟️", row=1)
    async def back(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        view = InviteCard(self.services, int(interaction.user.id))
        await respond(interaction, embed=await view.render(), view=view, ephemeral=True)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


# ═════════════════════════════════════════════════════════════════════════════
# Paid mode
# ═════════════════════════════════════════════════════════════════════════════


class PaidPlansView(BaseView):
    """The five paid plans, with activation handled by staff or a webhook."""

    lock_to_author = False

    def __init__(self, services: Any, author_id: int, *, timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.plans: List[Plan] = list(services.config.paid_plans)

    async def render(self) -> discord.Embed:
        current = self.services.entitlements.for_user(self.author_id)
        card = theme.embed(
            f"💳 Paid plans • {self.config.branding.name}",
            f"Your plan: **{current.plan.name}** — {current.specs_line()}"
            + (f"\n-# {theme.expiry_line(current.expires_at)}" if current.expires_at else ""),
            "vault", theme=self.theme,
        )
        for index, plan in enumerate(self.plans, start=1):
            badge = "⭐ your plan" if plan.key == current.plan.key else ""
            lines = [
                f"`{index}.` **{plan.name}** — {plan.price:,.2f} {plan.currency} / "
                f"{plan.period_days} days {badge}",
                f"-# {plan.specs} • {plan.max_servers} server(s) • {plan.ports} port(s)",
                f"-# {' + '.join(t.value.upper() for t in plan.allowed_types)}"
                + (f" • {plan.lifetime_days} day cycle" if plan.lifetime_days else ""),
            ]
            if plan.premium_features:
                lines.append(f"-# ✨ {util.human_list(plan.premium_features, limit=6)}")
            card.add_field(name=util.truncate(plan.name, 200),
                           value=util.non_empty("\n".join(lines)), inline=False)
        card.add_field(
            name="Comparison",
            value=util.code_block(theme.compare_table(self.plans, mode="paid"), limit=1000),
            inline=False,
        )
        support = self.config.branding.support_url or self.config.branding.website
        card.add_field(
            name="How to buy",
            value=util.non_empty(
                f"1. Pick a plan below and press **Request**\n"
                f"2. A staff member confirms your payment and activates it\n"
                f"3. Your plan is applied instantly — no restart needed"
                + (f"\n\n💬 {support}" if support else ""),
            ),
            inline=False,
        )
        self.choose.options = options_for([
            (plan.key, f"{plan.name} — {plan.price:,.2f} {plan.currency}", plan.specs)
            for plan in self.plans
        ][:24]) if self.plans else options_for([("", "No plans configured", "")])
        return card

    @discord.ui.select(placeholder="Choose a plan", min_values=1, max_values=1, row=0)
    async def choose(self, interaction: discord.Interaction,
                     select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.selected = str(select.values[0])
        self.request.disabled = not self.selected
        await self.refresh(interaction)

    @discord.ui.button(label="Request activation", style=discord.ButtonStyle.success,
                       emoji="📨", row=1, disabled=True)
    async def request(self, interaction: discord.Interaction,
                      button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        key = getattr(self, "selected", "")
        plan = self.services.config.plan(key)
        if plan is None:
            await deny(interaction, "Pick a plan from the list first.", title="No plan")
            return
        services = self.services
        order_id = await util.run_blocking(services.repo.create_order, {
            "user_id": str(interaction.user.id),
            "plan_key": plan.key,
            "mode": HostingMode.PAID.value,
            "amount": plan.price,
            "currency": plan.currency,
            "period_days": plan.period_days,
            "status": "pending",
            "reference": util.generate_token(6),
        })
        services.audit.record("order.request", interaction.user, target=plan.name,
                              detail=f"order #{order_id} {plan.price} {plan.currency}")
        # Notify staff so the request does not sit unnoticed.
        await self._notify_staff(interaction, plan, order_id)
        card = theme.success(
            f"Request sent • {plan.name}",
            f"Order `#{order_id}` is waiting for a staff member.\n\n"
            f"-# {plan.price:,.2f} {plan.currency} / {plan.period_days} days • "
            f"{plan.specs}\n-# You will be DM'd the moment it is activated.",
            theme=self.theme,
        )
        support = self.config.branding.support_url
        if support:
            theme.add_field(card, "Faster?", f"Open a ticket: {support}", False)
        await respond(interaction, embed=card, ephemeral=True)

    async def _notify_staff(self, interaction: discord.Interaction, plan: Plan,
                            order_id: int) -> None:
        config = self.config
        channel = None
        if config.log_channel_id:
            channel = self.services.bot.get_channel(config.log_channel_id) \
                if getattr(self.services, "bot", None) else None
        if channel is None:
            return
        role = ""
        if config.staff_role_id and interaction.guild is not None:
            role = interaction.guild.get_role(config.staff_role_id)
        card = theme.warning(
            f"💳 New plan request • #{order_id}",
            f"{interaction.user.mention} (`{interaction.user.id}`) requested "
            f"**{plan.name}** — {plan.price:,.2f} {plan.currency}/{plan.period_days}d\n\n"
            f"-# Activate with `{config.prefix}order approve {order_id}`",
            theme=self.theme,
        )
        with contextlib.suppress(discord.HTTPException, Exception):
            await channel.send(content=role.mention if role else None, embed=card)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


# ═════════════════════════════════════════════════════════════════════════════
# Free mode: what you get
# ═════════════════════════════════════════════════════════════════════════════


class FreeTierView(BaseView):
    """Shows what the free tier includes — the only "plans" UI in free mode."""

    lock_to_author = False

    def __init__(self, services: Any, author_id: int, *, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)

    async def render(self) -> discord.Embed:
        config = self.config
        limits = config.limits
        entitlement = self.services.entitlements.for_user(self.author_id)
        card = theme.embed(
            f"🆓 Free tier • {config.branding.name}",
            "This hosting runs in **open deployment** mode: no admin approval, no "
            "invites, no payment. Deploy a server whenever you like, up to the "
            "limits below.",
            "success", theme=self.theme,
        )
        card.add_field(name="Server specs", value=util.non_empty(
            f"💾 {util.mb_to_text(limits.ram_mb)} RAM\n"
            f"⚙️ {limits.vcpu} vCPU\n"
            f"🗄️ {limits.disk_gb} GB disk\n"
            f"🔌 {limits.ports} port forwards"), inline=True)
        card.add_field(name="Limits", value=util.non_empty(
            f"📦 {limits.max_servers_per_user} server(s) per user\n"
            f"🌐 {limits.max_servers_global} servers cluster-wide\n"
            f"⏳ {limits.cooldown_hours} h between deployments"), inline=True)
        card.add_field(name="Lifetime", value=util.non_empty(
            f"🗓️ {limits.lifetime_days} days\n"
            f"🔁 renew +{limits.renew_days} days\n"
            f"-# renewal opens {limits.renew_window_days} day(s) before expiry"),
            inline=True)
        card.add_field(name="Types", value=util.non_empty(
            " • ".join(f"{theme.type_icon(t)} {t.value.upper()}" for t in limits.allowed_types)
        ), inline=False)
        card.add_field(name="Your usage", value=util.non_empty(
            f"servers `{entitlement.server_quota_line}` • ports `{entitlement.port_quota_line}`"
        ), inline=False)
        return card

    @discord.ui.button(label="Deploy now", style=discord.ButtonStyle.success, emoji="🚀", row=1)
    async def deploy(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        from .deploy import DeployView

        view = DeployView(self.services, int(interaction.user.id))
        await respond(interaction, embed=await view.render(), view=view)
        with contextlib.suppress(Exception):
            view.message = await interaction.original_response()

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖", row=1)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close()


__all__ = ["FreeTierView", "InviteCard", "PaidPlansView", "PlansView", "claim_plan"]
