"""
Admin commands
==============

Staff and owner tools.  Everything here is hidden from members: the help registry
filters ``staff_only`` / ``owner_only`` entries, and each command re-checks at
runtime, so a stolen prefix cannot be used by a non-staff member.

``admin`` (the staff panel) ``create`` ``listall`` ``userinfo`` ``suspend``
``unsuspend`` ``whitelist`` ``setexp`` ``give`` ``giveinvites`` ``order``
``orphans`` ``maintenance`` ``ban`` ``staffadd`` ``prune``

Design notes
------------
* **Staff vs owner.**  Staff operate servers and members.  Only the owner can
  change who is staff, block a member from the platform entirely, or force a
  configuration reload that touches security settings.
* **Every action is audited.**  Each command calls ``audit.record`` so the log
  channel and ``!audit`` show who did what to whom.
* **Destructive actions confirm.**  Deletes and suspensions go through the same
  confirmation card a member sees.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import timedelta
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from .. import theme, util
from ..config import HostingMode, NodeStatus, Virtualisation
from ..models import os_label
from ..security import PermissionDenied
from ..services import DeploymentRequest
from ..views.base import confirm_action
from ..views.cluster_views import ClusterPanel, NodePanel
from ..views.deploy import _send_credentials
from ..views.manage import ManageView
from .base import HostingCog, modes, owner, staff, throttle
from .system import _ContextInteraction

LOGGER = logging.getLogger("commands.admin")


class AdminCog(HostingCog):
    """Staff tools."""

    # ── the staff panel ──────────────────────────────────────────────────────
    @commands.command(name="admin", aliases=["staff", "mod", "adminpanel"],
                      help="The staff panel: members, servers, plans, orders.")
    @staff()
    @throttle()
    async def admin(self, ctx: commands.Context) -> None:
        services = self.services
        counts = await util.run_blocking(services.repo.counts)
        config = self.config
        card = theme.embed(
            f"🛡️ Staff panel • {config.branding.name}",
            f"-# {config.mode.emoji} {config.mode.label} mode • "
            f"you are {'the owner' if services.guard.is_owner(ctx.author) else 'staff'}",
            "node", theme=self.theme,
        )
        theme.add_field(card, "Cluster",
                        f"🖧 {services.cluster.online_count}/{len(services.cluster)} nodes online\n"
                        f"-# {services.cluster.health_line()}", True)
        theme.add_field(card, "Servers",
                        f"📦 {counts.get('servers', 0)} total\n"
                        f"-# 🟢 {counts.get('running', 0)} running • "
                        f"🟡 {counts.get('suspended', 0)} suspended", True)
        theme.add_field(card, "Members",
                        f"👥 {counts.get('users', 0)} tracked\n"
                        f"-# 🔌 {counts.get('forwards', 0)} forwards", True)
        if config.mode is HostingMode.INVITE:
            stats = await util.run_blocking(services.invites.stats)
            theme.add_field(card, "Invites",
                            f"🎟️ {stats['invites_total']} earned\n"
                            f"-# {stats['invites_left']} unspent", True)
        if config.mode is HostingMode.PAID:
            pending = await util.run_blocking(
                services.repo.db.all,
                "SELECT COUNT(*) AS n FROM orders WHERE status = 'pending'")
            theme.add_field(card, "Orders",
                            f"🧾 {int(pending[0]['n']) if pending else 0} pending\n"
                            f"-# `{config.prefix}order list`", True)
        expiring = await util.run_blocking(services.repo.expiring_servers, 3 * 86400)
        theme.add_field(card, "Expiring (3 d)",
                        util.human_list([util.inline(row["name"]) for row in expiring[:8]])
                        or "none", False)
        offline = services.cluster.offline_nodes
        if offline:
            theme.add_field(card, "⚠️ Offline nodes",
                            util.human_list([util.inline(node.name) for node in offline]), False)
        theme.add_field(
            name="Quick commands",
            value=util.non_empty(
                f"`{config.prefix}create <user> [lxc|kvm] [node]` — build for somebody\n"
                f"`{config.prefix}listall [node]` — every server\n"
                f"`{config.prefix}userinfo <user>` — plan, quota, servers\n"
                f"`{config.prefix}suspend <server> [reason]` / `unsuspend`\n"
                f"`{config.prefix}give <user> <plan|ports|servers> <value>`\n"
                f"`{config.prefix}audit` — who did what\n"
                f"`{config.prefix}config` — the running .env\n"
                f"`{config.prefix}cluster` — node panel"),
            inline=False,
        )
        view = ClusterPanel(services, ctx.author.id)
        await self.say(ctx, card, view=view)

    # ── servers ──────────────────────────────────────────────────────────────
    @commands.command(name="create", aliases=["createfor", "givevps"],
                      help="Create a server for somebody else.")
    @staff()
    @throttle("provision")
    async def create(self, ctx: commands.Context, user: Optional[discord.User] = None,
                     kind: str = "lxc", node: str = "", *, os_key: str = "") -> None:
        """``!create @user kvm node2 debian:12``"""
        if user is None:
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}create <@user> [lxc|kvm] [node] [os]`\n\n"
                            f"Example: `{self.prefix}create @member kvm node1 debian:12`\n"
                            f"-# The specs come from that member's plan; credentials are "
                            f"DM'd to **them**, not to you.")
            return
        virtualisation = Virtualisation.KVM if kind.lower() in (
            "kvm", "vm", "qemu", "virtual") else Virtualisation.LXC
        if os_key and ":" not in node and node and node not in [
                n.name for n in self.services.cluster.nodes]:
            os_key = f"{node} {os_key}".strip()
            node = ""
        request = DeploymentRequest(
            user=user, kind=virtualisation, os=(os_key or "").strip().lower(), node=node)
        panel = await self.progress(
            ctx, f"Creating a {virtualisation.value.upper()} server for {user.display_name}",
            ["Checking the plan", "Choosing a node", "Pulling the OS image",
             "Creating the instance", "Applying limits", "Attaching the network",
             "Installing SSH", "Opening port 22", "Hardening", "Branding",
             "First health check"],
            subtitle=f"requested by {ctx.author.display_name}",
        )

        def on_step(index: int, state: str, detail: str = "") -> Any:
            return panel.step(index, state, detail)

        try:
            outcome = await self.services.servers.deploy(request, on_step=on_step)
        except PermissionDenied as exc:
            await panel.finish(embed=theme.error(exc.title, exc.message, theme=self.theme))
            return
        except RuntimeError as exc:
            await panel.finish(embed=theme.error("Deployment failed", str(exc),
                                                 theme=self.theme))
            return
        server = outcome["server"]
        self.services.audit.record("server.create.staff", ctx.author, target=server["name"],
                                   detail=f"for {user.id}")
        card = theme.success(
            f"✅ `{server['name']}` created for {user.mention}",
            f"{theme.type_label(server.get('type'))} • {os_label(server.get('os'))} • "
            f"node `{server.get('node')}`\n\n"
            f"-# {util.mb_to_text(server.get('ram_mb'))} RAM • {server.get('vcpu')} vCPU • "
            f"{server.get('disk_gb')} GB disk\n"
            f"-# Credentials were DM'd to them.",
            theme=self.theme,
        )
        await panel.finish(embed=card)

    @commands.command(name="listall", aliases=["all", "allservers", "vpslist-all"],
                      help="Every server on the cluster.")
    @staff()
    @throttle()
    async def listall(self, ctx: commands.Context, *, node_name: str = "") -> None:
        rows = await util.run_blocking(self.services.repo.all_servers,
                                       node=node_name.strip().lower() or None)
        if not rows:
            await self.note(ctx, "No servers",
                            f"Nothing is deployed{f' on `{node_name}`' if node_name else ''}.")
            return
        from ..views.base import Paginator

        per_page = 12
        pages: List[discord.Embed] = []
        for start in range(0, len(rows), per_page):
            chunk = rows[start:start + per_page]
            page = theme.embed(
                f"📦 Servers{f' on {node_name}' if node_name else ''} • {len(rows)}",
                f"-# page {start // per_page + 1} of {-(-len(rows) // per_page)}",
                "node", theme=self.theme, thumbnail=False,
            )
            page.add_field(name="servers", value=util.code_block(util.table(
                [[row["name"], str(row.get("type", "lxc")).upper(),
                  str(row.get("state", "?")).upper(), row["node"],
                  f"{int(row.get('ram_mb', 0) / 1024) or row.get('ram_mb')}G",
                  row.get("vcpu"), row.get("user_id"),
                  util.short_date(row.get("expires_at"))] for row in chunk],
                ["NAME", "TYPE", "STATE", "NODE", "RAM", "CPU", "OWNER", "EXPIRES"]),
                limit=1000), inline=False)
            pages.append(page)
        paginator = Paginator(self.services, ctx.author.id, pages=pages, lock=False)
        await self.say(ctx, paginator.current, view=paginator)

    @commands.command(name="userinfo", aliases=["whois", "user"],
                      help="A member's plan, quota, invites and servers.")
    @staff()
    @throttle()
    async def userinfo(self, ctx: commands.Context, *, user: Optional[discord.User] = None) -> None:
        user = user or ctx.author
        services = self.services
        row = await util.run_blocking(services.repo.user, user.id)
        entitlement = services.entitlements.for_user(user.id, username=user.display_name,
                                                     refresh=True)
        servers = await util.run_blocking(services.repo.servers_of, user.id,
                                          include_shared=False)
        card = theme.embed(
            f"👤 {user.display_name}",
            f"-# `{user.id}` • {'🤖 bot' if user.bot else '👤 member'} • "
            f"joined {util.discord_timestamp(getattr(user, 'created_at', None), 'R')}",
            "info", theme=self.theme,
        )
        theme.add_field(card, "Plan",
                        f"**{entitlement.plan.name}** ({entitlement.mode.value} mode)\n"
                        f"-# {entitlement.specs_line()}", False)
        theme.add_field(card, "Quota",
                        f"servers `{entitlement.server_quota_line}` • "
                        f"ports `{entitlement.port_quota_line}`", True)
        theme.add_field(card, "Status",
                        ("🟢 active" if entitlement.active else "🔴 expired")
                        + (f"\n-# {theme.expiry_line(entitlement.expires_at)}"
                           if entitlement.expires_at else ""), True)
        theme.add_field(card, "Privileges",
                        ("👑 owner" if services.guard.is_owner(user)
                         else "🛡️ staff" if services.guard.is_staff(user) else "👤 member")
                        + (" • ⛔ banned" if row.get("banned") else ""), True)
        if self.config.mode is HostingMode.INVITE:
            balance = await util.run_blocking(services.invites.balance, user.id)
            theme.add_field(card, "🎟️ Invites", balance.summary(), True)
        if servers:
            lines = [f"{theme.pill(item.get('state'))} `{item['name']}` "
                     f"-# {item['node']} • {str(item.get('type')).upper()}"
                     for item in servers[:12]]
            theme.add_field(card, f"Servers ({len(servers)})", "\n".join(lines), False)
        if row.get("meta"):
            meta = row["meta"] if isinstance(row["meta"], dict) else util.json_loads(row["meta"], {})
            history = list(meta.get("plan_history") or [])[-3:]
            if history:
                theme.add_field(card, "Plan history",
                                "\n".join(f"• `{item.get('plan')}` by {item.get('by')} "
                                          f"{util.discord_timestamp(item.get('at'), 'R')}"
                                          for item in history), False)
        view = ManageView(services, ctx.author.id, servers) if servers else None
        await self.say(ctx, card, view=view, ephemeral=True)

    @commands.command(name="suspend", help="Suspend a server.")
    @staff()
    @throttle()
    async def suspend(self, ctx: commands.Context, server_name: str = "", *, reason: str = "") -> None:
        if not server_name:
            await self.fail(ctx, "Usage", f"`{self.prefix}suspend <server> [reason]`")
            return
        target = await self.server(ctx, server_name)
        confirmed = await confirm_action(
            ctx.interaction or _ContextInteraction(ctx), self.services,
            title=f"Suspend `{target.name}`?",
            detail=f"The server is stopped and its owner cannot start it again until you "
                   f"unsuspend it.\n\nReason: {util.strip_control(reason) or '*(none given)*'}",
            confirm_label="Suspend", emoji="🟡",
            style=discord.ButtonStyle.primary,
        )
        if not confirmed:
            return
        spinner = await self.busy(ctx, f"Suspending `{target.name}`…")
        result = await self.services.servers.suspend(target.row, reason=reason, actor=ctx.author)
        await self.result(ctx, spinner, result, success_title=f"`{target.name}` suspended",
                          failure_title="Could not suspend")

    @commands.command(name="unsuspend", aliases=["resume"], help="Lift a suspension.")
    @staff()
    @throttle()
    async def unsuspend(self, ctx: commands.Context, *, server_name: str = "") -> None:
        target = await self.server(ctx, server_name or None)
        spinner = await self.busy(ctx, f"Restoring `{target.name}`…")
        result = await self.services.servers.unsuspend(target.row, actor=ctx.author)
        await self.result(ctx, spinner, result, success_title=f"`{target.name}` restored",
                          failure_title="Could not restore")

    @commands.command(name="whitelist", aliases=["unwhitelist", "exempt"],
                      help="Exempt a server from expiry and auto-suspend.")
    @staff()
    @throttle()
    async def whitelist(self, ctx: commands.Context, server_name: str = "",
                        *, toggle: str = "") -> None:
        target = await self.server(ctx, server_name or None)
        row = target.row
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else \
            util.json_loads(row.get("meta"), {})
        current = bool(meta.get("whitelisted"))
        wanted = (not current) if toggle.strip().lower() not in ("on", "off", "true", "false") \
            else toggle.strip().lower() in ("on", "true")
        meta["whitelisted"] = wanted
        if wanted:
            meta["whitelisted_by"] = str(ctx.author.id)
            meta["whitelisted_at"] = util.utcnow().isoformat(timespec="seconds")
        await util.run_blocking(self.services.repo.patch_server, target.name, meta=meta,
                                expires_at=None if wanted else row.get("expires_at"))
        self.services.audit.record("server.whitelist", ctx.author, target=target.name,
                                   detail="enabled" if wanted else "disabled")
        await self.ok(ctx,
                      "Whitelist enabled" if wanted else "Whitelist removed",
                      f"`{target.name}` " + ("never expires and is exempt from auto-suspend."
                                             if wanted else
                                             "follows the normal expiry rules again."))

    @commands.command(name="setexp", aliases=["expiration", "setexpiry"],
                      help="Set or clear a server's expiration.")
    @staff()
    @throttle()
    async def setexp(self, ctx: commands.Context, server_name: str = "", *, value: str = "") -> None:
        target = await self.server(ctx, server_name or None)
        value = value.strip().lower()
        if value in ("clear", "none", "never", "off", ""):
            await util.run_blocking(self.services.repo.patch_server, target.name,
                                    expires_at=None)
            self.services.audit.record("server.expiration", ctx.author, target=target.name,
                                       detail="cleared")
            await self.ok(ctx, "Expiration cleared", f"`{target.name}` no longer expires.")
            return
        try:
            days = int(value.rstrip("d"))
        except ValueError:
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}setexp <server> <days|clear>`\n\n"
                            f"Example: `{self.prefix}setexp {target.name} 30`")
            return
        if not 1 <= days <= 3650:
            await self.fail(ctx, "Invalid range", "Use between 1 and 3650 days.")
            return
        expiry = util.utcnow() + timedelta(days=days)
        await util.run_blocking(self.services.repo.patch_server, target.name,
                                expires_at=expiry)
        self.services.audit.record("server.expiration", ctx.author, target=target.name,
                                   detail=f"+{days}d")
        await self.ok(ctx, "Expiration set",
                      f"`{target.name}` expires {theme.expiry_line(expiry)}")

    # ── entitlements ─────────────────────────────────────────────────────────
    @commands.command(name="give", help="Give a member a plan, port slots or server slots.")
    @staff()
    @throttle()
    async def give(self, ctx: commands.Context, user: Optional[discord.User] = None,
                   what: str = "", *, value: str = "") -> None:
        """``!give @user plan gold`` · ``!give @user ports 5`` · ``!give @user servers 2``"""
        if user is None or what.strip().lower() not in ("plan", "ports", "servers", "slots"):
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}give <@user> <plan|ports|servers> <value>`\n\n"
                            f"Examples:\n"
                            f"`{self.prefix}give @member plan gold`\n"
                            f"`{self.prefix}give @member ports 5`   (adds 5 slots)\n"
                            f"`{self.prefix}give @member servers 2`")
            return
        what = what.strip().lower()
        value = value.strip()
        services = self.services
        if what == "plan":
            plan = services.config.plan(value) or services.entitlements.plan_by_name(value)
            if plan is None:
                available = util.human_list([util.inline(p.name) for p in services.config.plans])
                await self.fail(ctx, "Unknown plan",
                                f"No plan called `{value}` in {services.config.mode.value} mode.\n\n"
                                f"Available: {available or 'none'}")
                return
            entitlement = await util.run_blocking(
                services.entitlements.assign_plan, user.id, plan.key, actor=ctx.author)
            services.audit.record("plan.change", ctx.author, target=str(user.id),
                                  detail=f"{plan.key} for {plan.period_days}d")
            await self.ok(ctx, f"{user.display_name} → {plan.name}",
                          f"{entitlement.specs_line()}\n\n"
                          f"-# {entitlement.max_servers} server slot(s), "
                          f"{entitlement.ports} port(s), "
                          f"{' + '.join(t.value.upper() for t in entitlement.allowed_types)}")
            with contextlib.suppress(discord.HTTPException, Exception):
                await user.send(embed=theme.success(
                    f"Plan upgraded • {plan.name}",
                    f"{plan.specs}\n\n-# Granted by {ctx.author.display_name} on "
                    f"{self.config.branding.name}.", theme=self.theme))
            return
        try:
            amount = int(value)
        except ValueError:
            await self.fail(ctx, "Invalid number", "Use a whole number, e.g. `5`.")
            return
        if what == "ports":
            total = await util.run_blocking(services.entitlements.adjust_ports, user.id, amount)
            services.audit.record("ports.grant", ctx.author, target=str(user.id),
                                  detail=f"{amount:+d} -> {total}")
            await self.ok(ctx, "Port slots updated",
                          f"{user.mention} now has `{total}` forward slot(s).")
            return
        total = await util.run_blocking(services.entitlements.adjust_servers, user.id, amount)
        services.audit.record("slots.grant", ctx.author, target=str(user.id),
                              detail=f"{amount:+d} -> {total}")
        await self.ok(ctx, "Server slots updated",
                      f"{user.mention} now has `{total}` server slot(s).")

    @commands.command(name="giveinvites", aliases=["addinvites", "invites-give"],
                      help="Grant bonus invites (invite mode).")
    @staff()
    @modes("invite")
    @throttle()
    async def giveinvites(self, ctx: commands.Context, user: Optional[discord.User] = None,
                          amount: int = 0, *, reason: str = "") -> None:
        if user is None or not amount:
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}giveinvites <@user> <amount> [reason]`\n\n"
                            f"Negative amounts take invites away.")
            return
        if self.config.mode is not HostingMode.INVITE:
            await self.fail(ctx, "Wrong mode",
                            f"Invites only exist in invite mode; this hosting runs in "
                            f"**{self.config.mode.label}** mode.")
            return
        balance = await util.run_blocking(self.services.invites.grant_bonus, user.id, amount,
                                          reason=reason, actor=ctx.author)
        self.services.audit.record("invites.grant", ctx.author, target=str(user.id),
                                   detail=f"{amount:+d} ({reason})")
        await self.ok(ctx, "Invites adjusted",
                      f"{user.mention}: {balance.summary()}")

    @commands.command(name="order", aliases=["orders-admin", "approve"],
                      help="Approve, deny or list plan requests (paid/hybrid mode).")
    @staff()
    @modes("paid", "hybrid")
    @throttle()
    async def order(self, ctx: commands.Context, action: str = "list", order_id: int = 0) -> None:
        services = self.services
        action = action.lower()
        if action == "list":
            rows = await util.run_blocking(
                services.repo.db.all,
                "SELECT * FROM orders ORDER BY id DESC LIMIT 25")
            if not rows:
                await self.note(ctx, "No orders", "Nobody has requested a plan yet.")
                return
            icons = {"pending": "🟡", "paid": "🟢", "expired": "⚪", "refunded": "🔴",
                     "denied": "🔴"}
            lines = [
                f"{icons.get(row.get('status'), '⚪')} `#{row['id']}` <@{row['user_id']}> — "
                f"**{row.get('plan_key')}** {float(row.get('amount', 0) or 0):,.2f} "
                f"{row.get('currency')} • {str(row.get('status')).upper()}\n"
                f"-# {util.discord_timestamp(row.get('created_at'), 'R')}"
                for row in rows
            ]
            await self.say(ctx, theme.embed(
                f"🧾 Orders • {len(rows)}", "\n".join(lines), "vault", theme=self.theme),
                ephemeral=True)
            return
        if not order_id:
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}order <list|approve|deny> [id]`")
            return
        row = await util.run_blocking(services.repo.db.one,
                                      "SELECT * FROM orders WHERE id = ?", (order_id,))
        if row is None:
            await self.fail(ctx, "Not found", f"There is no order `#{order_id}`.")
            return
        if action in ("approve", "paid", "accept"):
            plan = services.config.plan(row.get("plan_key", ""))
            if plan is None:
                await self.fail(ctx, "Unknown plan",
                                f"Order `#{order_id}` refers to `{row.get('plan_key')}`, which "
                                f"is not in PAID_PLAN_1…5 any more.")
                return
            period = int(row.get("period_days") or plan.period_days or 30)
            from datetime import datetime, timezone

            expires = util.utcnow() + timedelta(days=period)
            await util.run_blocking(services.repo.update_order, order_id, status="paid",
                                    paid_at=util.utcnow(), expires_at=expires)
            entitlement = await util.run_blocking(
                services.entitlements.assign_plan, row["user_id"], plan.key, days=period,
                actor=ctx.author)
            services.audit.record("order.approve", ctx.author, target=f"#{order_id}",
                                  detail=f"{plan.key} -> {row['user_id']}")
            user = self.bot.get_user(int(row["user_id"]))
            if user is not None:
                with contextlib.suppress(discord.HTTPException, Exception):
                    await user.send(embed=theme.success(
                        f"💳 {plan.name} activated",
                        f"{plan.specs}\n\n-# Active until "
                        f"{util.discord_timestamp(expires, 'F')} • thank you for supporting "
                        f"{self.config.branding.name}!", theme=self.theme))
            await self.ok(ctx, f"Order #{order_id} approved",
                          f"<@{row['user_id']}> now has **{plan.name}** until "
                          f"{util.discord_timestamp(expires, 'R')}.\n\n"
                          f"-# {entitlement.specs_line()}")
            return
        if action in ("deny", "refuse", "reject", "refunded"):
            await util.run_blocking(services.repo.update_order, order_id, status="denied")
            services.audit.record("order.deny", ctx.author, target=f"#{order_id}")
            await self.ok(ctx, f"Order #{order_id} denied",
                          f"<@{row['user_id']}> was not granted a plan.")
            return
        await self.fail(ctx, "Usage", f"`{self.prefix}order <list|approve|deny> [id]`")

    # ── maintenance ──────────────────────────────────────────────────────────
    @commands.command(name="orphans", aliases=["orphan", "audit-servers"],
                      help="Find instances that are not tracked (or vice versa).")
    @staff()
    @throttle()
    async def orphans(self, ctx: commands.Context, *, node_name: str = "") -> None:
        spinner = await self.busy(ctx, "Scanning nodes…")
        found = await self.services.nodes.orphans(node_name.strip())
        if not found:
            await self.done(spinner, theme.success(
                "No orphans",
                "Every instance on every online node is tracked in the database, and every "
                "tracked server exists on its node.", theme=self.theme))
            return
        lines = [
            f"{'👻 untracked' if not row.get('tracked') else '🗄️ missing on node'} "
            f"`{row['name']}` ({row.get('type', 'lxc')}) — {row.get('state')}"
            for row in found[:20]
        ]
        from ..views.cluster_views import OrphanPanel

        view = OrphanPanel(self.services, ctx.author.id, found)
        card = theme.warning(f"🧹 {len(found)} orphan(s)", "\n".join(lines), theme=self.theme)
        card.add_field(name="Clean up", value="Use the dropdown on the panel to delete an "
                                              "untracked instance.", inline=False)
        await self.done(spinner, card)
        message = await ctx.send(embed=card, view=view)
        view.message = message

    @commands.command(name="maintenance", aliases=["park"],
                      help="Park a node so it stops receiving new servers.")
    @staff()
    @throttle()
    async def maintenance(self, ctx: commands.Context, node_name: str = "",
                          *, toggle: str = "") -> None:
        target = await self.node(ctx, node_name.strip())
        toggle = toggle.strip().lower()
        enable = (not self.services.nodes.is_maintenance(target.name)) \
            if toggle not in ("on", "off", "true", "false") else toggle in ("on", "true")
        spinner = await self.busy(ctx, f"{'Parking' if enable else 'Opening'} `{target.name}`…")
        result = await self.services.nodes.maintenance(target.name, enable=enable,
                                                       actor=ctx.author)
        await self.result(ctx, spinner, result, success_title="Maintenance updated",
                          failure_title="Could not change")

    @commands.command(name="prune", aliases=["cleanup", "expire-sweep"],
                      help="Run the expiry sweep now and report what happened.")
    @staff()
    @throttle()
    async def prune(self, ctx: commands.Context) -> None:
        spinner = await self.busy(ctx, "Running the expiry sweep…")
        report = await self.services.servers.expiry_pass()
        lines = [
            f"⚠️ warned: {len(report['warning'])}" + (f" ({', '.join(report['warning'][:5])})"
                                                      if report["warning"] else ""),
            f"🟡 suspended: {len(report['suspended'])}" + (f" ({', '.join(report['suspended'][:5])})"
                                                           if report["suspended"] else ""),
            f"🗑️ wiped: {len(report['wiped'])}" + (f" ({', '.join(report['wiped'][:5])})"
                                                   if report["wiped"] else ""),
            f"⏭️ skipped: {len(report['skipped'])}",
        ]
        await self.done(spinner, theme.embed(
            "🧹 Expiry sweep", "\n".join(lines), "info", theme=self.theme))

    # ── owner only ───────────────────────────────────────────────────────────
    @commands.command(name="ban", aliases=["unban", "block"],
                      help="Block or unblock a member from creating servers.")
    @owner()
    @throttle()
    async def ban(self, ctx: commands.Context, user: Optional[discord.User] = None,
                  *, toggle: str = "") -> None:
        if user is None:
            await self.fail(ctx, "Usage", f"`{self.prefix}ban <@user> [on|off]`")
            return
        row = await util.run_blocking(self.services.repo.user, user.id)
        toggle = toggle.strip().lower()
        enable = (not bool(row.get("banned"))) if toggle not in ("on", "off", "true", "false") \
            else toggle in ("on", "true")
        await util.run_blocking(self.services.repo.update_user, user.id, banned=1 if enable else 0)
        self.services.guard.invalidate(user.id)
        self.services.audit.record("user.ban" if enable else "user.unban", ctx.author,
                                   target=str(user.id))
        await self.ok(ctx, "Member blocked" if enable else "Member unblocked",
                      f"{user.mention} " + ("cannot create or manage servers any more."
                                            if enable else "can use the hosting again."))

    @commands.command(name="staffadd", aliases=["admin-add", "staffremove", "admin-remove"],
                      help="Add or remove a staff member by ID.")
    @owner()
    @throttle()
    async def staffadd(self, ctx: commands.Context, action: str = "",
                       *, user: Optional[discord.User] = None) -> None:
        action = action.strip().lower()
        if action not in ("add", "remove", "list") or (action != "list" and user is None):
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}staffadd <add|remove|list> [@user]`\n\n"
                            f"-# The extra ids live in `ADMIN_IDS` in `.env`; this command "
                            f"adds a runtime override that is stored in the database.")
            return
        services = self.services
        if action == "list":
            ids = list(self.config.admin_ids)
            runtime = await util.run_blocking(
                services.repo.db.all, "SELECT user_id FROM users WHERE staff = 1")
            ids += [int(row["user_id"]) for row in runtime if str(row["user_id"]).isdigit()]
            await self.say(ctx, theme.embed(
                "🛡️ Staff",
                "\n".join(f"• <@{item}> — `{item}`" for item in util.unique(ids)) or "none",
                "node", theme=self.theme), ephemeral=True)
            return
        want = 1 if action == "add" else 0
        await util.run_blocking(services.repo.update_user, user.id, staff=want)
        services.guard.invalidate(user.id)
        services.audit.record("admin.add" if want else "admin.remove", ctx.author,
                              target=str(user.id))
        await self.ok(ctx, "Staff added" if want else "Staff removed",
                      f"{user.mention} " + ("is now a staff member." if want
                                            else "is no longer a staff member."))

    @commands.command(name="stopall", aliases=["stop-vps-all", "emergency-stop"],
                      help="Stop every server on the cluster (emergency).")
    @owner()
    @throttle()
    async def stopall(self, ctx: commands.Context, *, node_name: str = "") -> None:
        rows = await util.run_blocking(self.services.repo.all_servers,
                                       node=node_name.strip().lower() or None)
        running = [row for row in rows if str(row.get("state")).lower() == "running"]
        if not running:
            await self.note(ctx, "Nothing running", "No server is running"
                            + (f" on `{node_name}`" if node_name else "") + ".")
            return
        confirmed = await confirm_action(
            ctx.interaction or _ContextInteraction(ctx), self.services,
            title=f"Stop {len(running)} server(s)?",
            detail="Every running server" + (f" on `{node_name}`" if node_name else "") +
                   " is shut down immediately. Members will notice.",
            confirm_label="Stop everything", emoji="🛑",
        )
        if not confirmed:
            return
        spinner = await self.busy(ctx, f"Stopping {len(running)} server(s)…")
        stopped = failed = 0
        for index, row in enumerate(running, start=1):
            result = await self.services.servers.power(row, "stop", actor=ctx.author)
            stopped += 1 if result.ok else 0
            failed += 0 if result.ok else 1
            with contextlib.suppress(Exception):
                await panel_step(spinner, index, len(running), row["name"])
        self.services.audit.record("server.stop_all", ctx.author,
                                   detail=f"stopped={stopped} failed={failed}")
        await self.done(spinner, theme.warning(
            "Emergency stop finished",
            f"🛑 {stopped} stopped • ⛔ {failed} failed\n\n-# Start them again with "
            f"`{self.prefix}start <server>`.", theme=self.theme))


    # ── the configuration dashboard ──────────────────────────────────────────
    # Everything below used to mean editing .env and restarting.  It now writes
    # to the database through SettingsService, which validates the change by
    # parsing a throwaway config first and applies it to the live one, so a typo
    # cannot take the bot down and a good value needs no restart.
    @commands.command(name="adminsettings", aliases=["adminsetting", "configpanel", "adminconfig",
                                                     "settingspanel"],
                      help="Manage mode, nodes, plans, limits and branding from Discord.")
    @staff()
    @throttle()
    async def adminsettings(self, ctx: commands.Context) -> None:
        from ..views.admin import AdminHubView

        view = AdminHubView(self.services, ctx.author.id)
        card = await view.render()
        await self.say(ctx, card, view=view)

    @commands.command(name="nodeadmin", aliases=["managenodes", "editnodes"],
                      help="Add, edit, park, probe and remove cluster nodes.")
    @staff()
    @throttle()
    async def nodeadmin(self, ctx: commands.Context) -> None:
        from ..views.admin import NodesAdminView

        view = NodesAdminView(self.services, ctx.author.id)
        card = await view.render()
        await self.say(ctx, card, view=view)

    @commands.command(name="manageplans", aliases=["planadmin", "editplans"],
                      help="Add, edit, reorder and delete the plan lists.")
    @staff()
    @throttle()
    async def manageplans(self, ctx: commands.Context, *, mode: str = "") -> None:
        from ..views.admin import PlansAdminView

        wanted = mode.strip().lower()
        if wanted and wanted not in ("free", "invite", "paid"):
            await self.note(ctx, "Unknown mode",
                            f"`{wanted}` is not a mode — choose free, invite or paid "
                            f"(blank = the active one).")
            return
        view = PlansAdminView(self.services, ctx.author.id, mode=wanted or None)
        card = await view.render()
        await self.say(ctx, card, view=view)

    @commands.command(name="maintenancemode", aliases=["clustermaintenance", "mmode"],
                      help="Pause or resume new server deployments cluster-wide.")
    @staff()
    @throttle()
    async def maintenancemode(self, ctx: commands.Context, toggle: str = "",
                              *, reason: str = "") -> None:
        from ..settings import SettingsError

        flag = toggle.strip().lower()
        if flag not in ("on", "off", "true", "false", "1", "0"):
            enable = not self.config.maintenance_mode
            if toggle.strip() and not reason:
                reason = toggle.strip()
        else:
            enable = flag in ("on", "true", "1")
        changes: Dict[str, Any] = {"MAINTENANCE_MODE": "true" if enable else "false"}
        if reason.strip():
            changes["MAINTENANCE_REASON"] = reason.strip()
        spinner = await self.busy(
            ctx, f"{'Enabling' if enable else 'Clearing'} cluster maintenance mode…")
        try:
            await util.run_blocking(self.services.settings.set_many, changes, actor=ctx.author)
        except SettingsError as exc:
            await self.done(spinner, theme.error("Maintenance failed", str(exc), theme=self.theme))
            return
        state = "enabled (new deploys paused)" if enable else "cleared (deploys open)"
        card = theme.success("Maintenance mode updated", f"Cluster maintenance is now **{state}**.",
                             theme=self.theme)
        if enable and self.config.maintenance_reason:
            theme.add_field(card, "Reason", self.config.maintenance_reason, False)
        await self.done(spinner, card)

    @commands.command(name="setmode", aliases=["switchmode", "mode"],
                      help="Switch between free, invite, paid and hybrid mode live.")
    @owner()
    @throttle()
    async def setmode(self, ctx: commands.Context, *, mode: str = "") -> None:
        from ..settings import SettingsError

        wanted = mode.strip().lower()
        if not wanted:
            await self.note(ctx, "Which mode?",
                            f"`{self.prefix}setmode free|invite|paid|hybrid`\n\n"
                            f"You are in **{self.config.mode.label}** right now.")
            return
        spinner = await self.busy(ctx, f"Switching to {wanted} mode…")
        try:
            result = await util.run_blocking(self.services.settings.set_mode, wanted,
                                             actor=ctx.author)
        except SettingsError as exc:
            await self.done(spinner, theme.error("Mode refused", str(exc), theme=self.theme))
            return
        if hasattr(self.bot, "reload_mode_cogs"):
            await self.bot.reload_mode_cogs()
            await self.done(spinner, theme.error("Mode refused", str(exc), theme=self.theme))
            return
        seeded = result.get("seeded") or 0
        card = theme.success(
            f"{self.config.mode.emoji} Now in {self.config.mode.label}",
            "Plans, entitlements, the deploy panel and the help categories follow "
            "immediately — nothing restarted."
            + (f"\n\n🌱 Seeded **{seeded}** default plan(s) for this mode; rename and resize "
               f"them with `{self.prefix}manageplans`." if seeded else ""),
            theme=self.theme)
        theme.add_field(card, "Plans",
                        util.human_list([util.inline(plan.name)
                                         for plan in self.config.plans]) or "none", False)
        await self.done(spinner, card)

    @commands.command(name="webadmin", aliases=["adminurl", "adminweb"],
                      help="The link to the web admin dashboard.")
    @staff()
    @throttle()
    async def webadmin(self, ctx: commands.Context) -> None:
        console = getattr(self.services, "web_console", None)
        admin = getattr(console, "admin", None) if console is not None else None
        if admin is None or not admin.enabled:
            missing = ("the web server is not running" if console is None
                       else "`ADMIN_SECRET` is not set in `.env`")
            await self.note(ctx, "Web admin unavailable",
                            f"Cannot serve it: {missing}.\n\nRun the setup wizard "
                            f"(`python -m scripts.setup_env`) to generate a secret, then "
                            f"`{self.prefix}reload`.")
            return
        card = theme.embed(
            "🌐 Web admin dashboard",
            f"[Open {admin.url}]({admin.url})\n\n"
            "Manage nodes, plans, limits and branding in a browser — the same database, the "
            "same audit log as these panels.",
            "dashboard", theme=self.theme,
        )
        theme.add_field(card, "Sign in with", "`ADMIN_SECRET` from `.env`", True)
        theme.add_field(card, "Session", f"{self.config.admin_session_hours} h", True)
        theme.add_field(card, "Dashboard-owned",
                        f"{admin.status()['dashboard_owned']} value(s)", True)
        theme.add_field(card, "Members' page",
                        f"[{console.base_url}/dashboard]({console.base_url}/dashboard)", True)
        card.add_field(name="\u200b", value="-# Sent to you privately.", inline=False)
        await self.say(ctx, card, ephemeral=True)

    # ── slash mirrors ────────────────────────────────────────────────────────
    @discord.app_commands.command(name="adminconfig",
                                  description="Manage mode, nodes, plans and limits.")
    async def slash_adminconfig(self, interaction: discord.Interaction) -> None:
        await self.run_slash(interaction, self.adminsettings)

    @discord.app_commands.command(name="nodes", description="Add, edit, park and remove nodes.")
    async def slash_nodes(self, interaction: discord.Interaction) -> None:
        await self.run_slash(interaction, self.nodeadmin)

    @discord.app_commands.command(name="manageplans", description="Edit the plan lists.")
    @discord.app_commands.describe(mode="free, invite or paid (blank = the active mode)")
    async def slash_manageplans(self, interaction: discord.Interaction,
                                mode: str = "") -> None:
        await self.run_slash(interaction, self.manageplans, mode=mode)

    @discord.app_commands.command(name="setmode", description="Switch hosting mode.")
    @discord.app_commands.describe(mode="free, invite or paid")
    async def slash_setmode(self, interaction: discord.Interaction, mode: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.setmode.callback(self, ctx, mode=mode)

    @discord.app_commands.command(name="webadmin", description="Link to the web dashboard.")
    async def slash_webadmin(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.webadmin.callback(self, ctx)


async def panel_step(message: Optional[discord.Message], index: int, total: int,
                     label: str) -> None:
    from ..views.base import safe_edit

    if message is None:
        return
    card = theme.loading(f"Stopping servers ({index}/{total})",
                         f"Working on `{label}`…")
    await safe_edit(message, embed=card)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminCog(bot))
