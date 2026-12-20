"""
Plan commands (mode dependent)
==============================

Only the commands belonging to the active ``OPERATING_MODE`` are loaded:
:func:`app.commands.setup` removes anything tagged with another mode, so a
member in ``free`` mode never sees ``!invites`` and a member in ``invite`` mode
never sees ``!orders``.

``invite`` mode
    ``invites`` ``plans`` ``claim`` ``leaderboard``
``paid`` mode
    ``plans`` ``myplan`` ``orders``
``free`` mode
    ``tier`` (the specs from ``.env``)

Every one of them opens the matching panel from :mod:`app.views.plans`; the text
commands exist so a flow can be finished without a click, and so staff can drive
it for a member.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from .. import theme, util
from ..config import HostingMode, Plan
from ..invites import InviteError
from ..views.plans import FreeTierView, InviteCard, PaidPlansView, PlansView
from .base import HostingCog, modes, staff, throttle

LOGGER = logging.getLogger("commands.plans")


class InviteCog(HostingCog):
    """Invite mode: earn invites, spend them on a plan."""

    cog_modes = ("invite",)

    @commands.command(name="invites", aliases=["invite", "inv", "myinvites"],
                      help="Your invite card: total, left, bonus and leaderboard.")
    @throttle()
    async def invites(self, ctx: commands.Context) -> None:
        view = InviteCard(self.services, ctx.author.id)
        await self.panel(ctx, view)

    @commands.command(name="plans", aliases=["tiers", "shop", "rewards"],
                      help="Every invite plan and what it unlocks.")
    @throttle()
    async def plans(self, ctx: commands.Context) -> None:
        view = PlansView(self.services, ctx.author.id)
        await self.panel(ctx, view)

    @commands.command(name="claim", aliases=["redeem", "buy"],
                      help="Claim a plan by spending invites.")
    @throttle()
    async def claim(self, ctx: commands.Context, *, plan_name: str = "") -> None:
        """``!claim gold`` · ``!claim 3`` (the third plan) · ``!claim`` shows the list."""
        invites = self.services.invites
        if not plan_name.strip():
            balance = await util.run_blocking(invites.balance, ctx.author.id)
            progress = await util.run_blocking(invites.progress, ctx.author.id)
            lines = [
                f"{'✅' if claimable else '🔒'} `{plan.name}` — 🎟️ {plan.cost}"
                f"{' — ready' if claimable else f' — {missing} more needed'}\n"
                f"-# {plan.specs} • {plan.max_servers} server(s)"
                for plan, missing, claimable in progress
            ]
            await self.say(ctx, theme.embed(
                f"🎟️ Claim a plan • {balance.left} invite(s) available",
                "\n".join(lines) or "No invite plans are configured.",
                "vault", theme=self.theme,
            ))
            await self.say(ctx, theme.info(
                "How to claim",
                f"`{self.prefix}claim <plan name or number>`\n\n"
                f"Example: `{self.prefix}claim gold` or `{self.prefix}claim 3`"))
            return
        plan = self.services.config.plan(plan_name.strip()) or \
            await util.run_blocking(invites._plan, plan_name.strip())
        if plan is None:
            available = util.human_list([util.inline(p.name) for p in invites.plans])
            await self.fail(ctx, "Unknown plan",
                            f"There is no invite plan called `{plan_name}`.\n\n"
                            f"Available: {available}")
            return
        balance = await util.run_blocking(invites.balance, ctx.author.id)
        if plan.cost > balance.left:
            await self.fail(
                ctx, "Not enough invites",
                f"**{plan.name}** costs 🎟️ **{plan.cost}** and you have **{balance.left}**.\n\n"
                f"You need **{plan.cost - balance.left}** more — invite people with your "
                f"Discord invite link and they are credited automatically.",
            )
            return
        if plan.cost > 0:
            from ..views.base import confirm_action

            confirmed = await confirm_action(
                ctx.interaction or _ContextInteraction(ctx), self.services,
                title=f"Claim {plan.name} for 🎟️ {plan.cost} invites?",
                detail=(
                    f"You have 🎟️ **{balance.left}**. Claiming deducts **{plan.cost}**, "
                    f"leaving **{balance.left - plan.cost}**.\n\n"
                    f"**{plan.name}** gives you:\n• {plan.specs}\n"
                    f"• {plan.max_servers} server slot(s) • {plan.ports} port(s)\n"
                    + (f"• {util.human_list(plan.premium_features, limit=5)}\n"
                       if plan.premium_features else "")
                    + (f"• {plan.lifetime_days} day renewal cycle" if plan.lifetime_days
                       else "• no expiration")
                ),
                confirm_label="Claim plan", emoji="🎟️",
                style=discord.ButtonStyle.success,
            )
            if not confirmed:
                return
        try:
            redemption = await util.run_blocking(invites.redeem, ctx.author.id, plan.key,
                                                 actor=ctx.author)
        except InviteError as exc:
            await self.fail(ctx, "Cannot claim", str(exc))
            return
        self.services.audit.record("invite.claim", ctx.author, target=redemption.plan.name,
                                   detail=f"cost={redemption.cost}")
        card = theme.success(
            f"🎉 {redemption.plan.name} claimed",
            f"{redemption.plan.specs}\n\n"
            f"🎟️ Spent **{redemption.cost}** • **{redemption.balance.left}** invites left",
            theme=self.theme,
        )
        theme.add_field(card, "Unlocked",
                        f"{redemption.plan.max_servers} server slot(s) • "
                        f"{redemption.plan.ports} port(s) • "
                        f"{' + '.join(t.value.upper() for t in redemption.plan.allowed_types)}",
                        False)
        if redemption.plan.premium_features:
            theme.add_field(card, "✨ Premium tools",
                            "\n".join(f"• {item}" for item in
                                     redemption.plan.premium_features[:8]), False)
        card.add_field(name="Next",
                       value=f"Run `{self.prefix}deploy` (or press **Deploy**) to build a "
                             f"server with your new specs.", inline=False)
        await self.say(ctx, card)

    @commands.command(name="leaderboard", aliases=["top", "lb", "topinvites"],
                      help="Top inviters of this hosting.")
    @throttle()
    async def leaderboard(self, ctx: commands.Context, count: int = 10) -> None:
        count = max(3, min(int(count or 10), 25))
        leaders = await util.run_blocking(self.services.invites.leaderboard, limit=count)
        if not leaders:
            await self.note(ctx, "Nobody yet", "Be the first — invite a friend and the board "
                                                "fills up by itself.")
            return
        medals = ("🥇", "🥈", "🥉")
        lines = []
        for index, entry in enumerate(leaders):
            medal = medals[index] if index < len(medals) else f"`{index + 1}.`"
            label = entry.username or entry.user_id
            lines.append(f"{medal} **{util.truncate(label, 26)}** — 🎟️ {entry.total} total • "
                         f"{entry.left} left • ✨ {entry.bonus} bonus")
        card = theme.embed(
            f"🏆 Invite leaderboard • top {len(leaders)}",
            "\n".join(lines),
            "vault", theme=self.theme,
        )
        stats = await util.run_blocking(self.services.invites.stats)
        theme.add_field(card, "Hosting totals",
                        f"{stats['invites_total']} invites earned by "
                        f"{stats['members_tracked']} member(s) • "
                        f"{stats['invites_left']} still unspent", False)
        await self.say(ctx, card)

    # ── slash mirrors ────────────────────────────────────────────────────────
    @discord.app_commands.command(name="invites", description="Your invite card.")
    async def slash_invites(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.invites.callback(self, ctx)

    @discord.app_commands.command(name="plans", description="Every invite plan.")
    async def slash_plans(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.plans.callback(self, ctx)

    @discord.app_commands.command(name="claim", description="Claim a plan with your invites.")
    @discord.app_commands.describe(plan="The plan name or number")
    async def slash_claim(self, interaction: discord.Interaction, plan: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.claim.callback(self, ctx, plan_name=plan)


class PaidCog(HostingCog):
    """Paid mode: browse plans, request activation, track orders."""

    cog_modes = ("paid",)

    @commands.command(name="plans", aliases=["tiers", "shop", "pricing", "plans-paid"],
                      help="Every paid plan, price and specs.")
    @throttle()
    async def plans(self, ctx: commands.Context) -> None:
        view = PaidPlansView(self.services, ctx.author.id)
        await self.panel(ctx, view)

    @commands.command(name="myplan", aliases=["subscription", "currentplan"],
                      help="Your current plan, expiry and what it unlocks.")
    @throttle()
    async def myplan(self, ctx: commands.Context) -> None:
        entitlement = self.entitlement(ctx)
        plan = entitlement.plan
        card = theme.embed(
            f"💳 Your plan • {plan.name}",
            f"{plan.specs}\n\n-# {self.config.mode.emoji} {self.config.mode.label} mode",
            "vault", theme=self.theme,
        )
        if plan.price:
            theme.add_field(card, "Price",
                            f"{plan.price:,.2f} {plan.currency} / {plan.period_days} days", True)
        theme.add_field(card, "Servers", theme.quota(entitlement.used_servers,
                                                     entitlement.max_servers, noun="slot"), True)
        theme.add_field(card, "Ports", theme.quota(entitlement.used_ports, entitlement.ports,
                                                   noun="forward"), True)
        theme.add_field(card, "Types",
                        " • ".join(f"{theme.type_icon(t)} {t.value.upper()}"
                                   for t in entitlement.allowed_types), True)
        theme.add_field(card, "Status",
                        "🟢 Active" if entitlement.active else "🔴 Expired", True)
        if entitlement.expires_at:
            theme.add_field(card, "Renews / expires",
                            theme.expiry_line(entitlement.expires_at), False)
        if plan.premium_features:
            theme.add_field(card, "✨ Included",
                            "\n".join(f"• {item}" for item in plan.premium_features), False)
        upgrades = self.services.entitlements.upgrade_path(ctx.author.id)
        if upgrades:
            theme.add_field(card, "Upgrade to",
                            util.human_list([f"**{item.name}** "
                                             f"({item.price:,.2f} {item.currency})"
                                             for item in upgrades], limit=4), False)
        await self.say(ctx, card)

    @commands.command(name="orders", aliases=["myorders", "billing"],
                      help="Your plan requests and their status.")
    @throttle()
    async def orders(self, ctx: commands.Context) -> None:
        rows = await util.run_blocking(self.services.repo.orders_of, ctx.author.id)
        if not rows:
            await self.note(ctx, "No orders",
                            f"Request a plan with `{self.prefix}plans` → **Request "
                            f"activation**, and a staff member confirms it.")
            return
        icons = {"pending": "🟡", "paid": "🟢", "expired": "⚪", "refunded": "🔴",
                 "denied": "🔴"}
        lines = []
        for row in rows[:15]:
            plan = self.services.config.plan(row.get("plan_key", "")) or Plan(
                key=row.get("plan_key", ""), name=row.get("plan_key", "?"))
            lines.append(
                f"{icons.get(row.get('status'), '⚪')} `#{row['id']}` **{plan.name}** — "
                f"{float(row.get('amount', 0) or 0):,.2f} {row.get('currency', 'USD')} • "
                f"{str(row.get('status')).upper()}\n"
                f"-# requested {util.discord_timestamp(row.get('created_at'), 'R')}"
                + (f" • active until {util.discord_timestamp(row.get('expires_at'), 'R')}"
                   if row.get("expires_at") else "")
            )
        await self.say(ctx, theme.embed(
            f"🧾 Your orders ({len(rows)})", "\n".join(lines), "vault", theme=self.theme))

    @discord.app_commands.command(name="plans", description="Every paid plan.")
    async def slash_plans(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.plans.callback(self, ctx)

    @discord.app_commands.command(name="myplan", description="Your current plan and expiry.")
    async def slash_myplan(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.myplan.callback(self, ctx)


class FreeCog(HostingCog):
    """Free mode: the tier card. There are no plans to buy or claim."""

    cog_modes = ("free",)

    @commands.command(name="tier", aliases=["freetier", "freeplan"],
                      help="What the free tier gives you.")
    @throttle()
    async def tier(self, ctx: commands.Context) -> None:
        view = FreeTierView(self.services, ctx.author.id)
        await self.panel(ctx, view)

    @discord.app_commands.command(name="tier", description="What the free tier gives you.")
    async def slash_tier(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.tier.callback(self, ctx)


class _ContextInteraction:
    """Adapter that lets the interaction-only confirmation card work from a prefix command."""

    def __init__(self, ctx: commands.Context) -> None:
        self.ctx = ctx
        self.user = ctx.author
        self.guild = ctx.guild
        self.channel = ctx.channel
        self.id = 0
        self.response = _Response()
        self.data: Dict[str, Any] = {}
        self.followup = _Followup(ctx)


class _Response:
    def is_done(self) -> bool:
        return False

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def defer(self, *args: Any, **kwargs: Any) -> None:
        return None


class _Followup:
    def __init__(self, ctx: commands.Context) -> None:
        self.ctx = ctx

    async def send(self, content: Optional[str] = None, *, embed: Optional[discord.Embed] = None,
                   view: Optional[discord.ui.View] = None, ephemeral: bool = False,
                   **kwargs: Any) -> discord.Message:
        return await self.ctx.send(content=content, embed=embed, view=view)


async def setup(bot: commands.Bot) -> None:
    mode = bot.services.config.mode
    # Only the active mode's cog is loaded, so the other modes' commands are not
    # registered at all — they cannot be listed, tab-completed or invoked.
    if mode is HostingMode.INVITE:
        await bot.add_cog(InviteCog(bot))
    elif mode is HostingMode.PAID:
        await bot.add_cog(PaidCog(bot))
    else:
        await bot.add_cog(FreeCog(bot))
