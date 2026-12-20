"""
Port-forwarding commands
========================

``ports`` ``forward`` ``unforward`` ``forwards`` ``reforward``

A forward maps a port on the **node** to a port inside a server.  Because nodes
are reached over Tailscale, the address users connect to is the node's Tailscale
IP — which is also why nobody needs a public IPv4 to play on a friend's server
as long as both ends are on the tailnet.  When a node does have a public
address, the same forward works for everybody.

For LXC the driver installs a proxy device (the kernel forwards the traffic);
for KVM it installs a DNAT rule that is written to a rules file so it survives a
node reboot.  Both are re-created automatically after a start, restart, rebuild
or migration, and ``!reforward`` does it by hand.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from .. import theme, util
from ..models import Forward
from ..views.manage import PortsView
from .base import HostingCog, throttle

LOGGER = logging.getLogger("commands.ports")

PROTOCOLS = ("tcp", "udp", "both")


class PortCog(HostingCog):
    """Open and close ports on a server."""

    @commands.command(name="ports", aliases=["portforward", "portforwarding", "pf"],
                      help="The port-forwarding panel for your servers.")
    @throttle()
    async def ports(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        view = PortsView(self.services, ctx.author.id, dict(target.row))
        await self.panel(ctx, view, ephemeral=False)

    @commands.command(name="forward", aliases=["port", "open", "openport", "addport"],
                      help="Forward a port from the node into your server.")
    @throttle()
    async def forward(self, ctx: commands.Context, port: Optional[int] = None,
                      protocol: str = "both", *, name: str = "") -> None:
        """``!forward 25565`` · ``!forward 80 tcp`` · ``!forward 443 tcp myserver``"""
        entitlement = self.entitlement(ctx)
        if port is None:
            await self.fail(
                ctx, "Usage",
                f"`{self.prefix}forward <port> [tcp|udp|both] [server]`\n\n"
                f"Examples:\n"
                f"`{self.prefix}forward 25565`        — Minecraft (tcp+udp)\n"
                f"`{self.prefix}forward 80 tcp`       — a website\n"
                f"`{self.prefix}forward 27015 both`\n\n"
                f"-# You have {entitlement.ports_left} of {entitlement.ports} forward slot(s) left.",
            )
            return
        protocol = (protocol or "both").strip().lower()
        if protocol not in PROTOCOLS:
            # ``!forward 80 myserver`` — the third token was a name, not a protocol.
            name = f"{protocol} {name}".strip()
            protocol = "both"
        if entitlement.used_ports >= entitlement.ports:
            await self.fail(
                ctx, "Quota reached",
                f"Your **{entitlement.plan.name}** plan allows {entitlement.ports} forward(s) "
                f"and all of them are used.\n\n"
                f"Remove one with `{self.prefix}unforward <port>`, or upgrade.",
            )
            return
        target = await self.server(ctx, name or None)
        config = self.config
        verdict = util.validate_port(port, low=config.limits.min_port,
                                     high=config.limits.max_port)
        if not verdict.ok:
            await self.fail(ctx, "Invalid port",
                            f"{verdict.message}\n\n-# The allowed range is "
                            f"{config.limits.min_port}-{config.limits.max_port}; lower ports "
                            f"are reserved for the node itself.")
            return
        spinner = await self.busy(ctx, f"Opening port {port} on `{target.name}`…")
        result = await self.services.ports.add(target.row, port, protocol=protocol,
                                               user_id=ctx.author.id)
        if not result.ok:
            await self.result(ctx, spinner, result, success_title="Forwarded",
                              failure_title="Could not forward")
            return
        node = self.services.cluster.get(target.node)
        host = node.host if node else target.node
        host_port = result.data.get("host_port")
        card = theme.success(
            f"Port {port} forwarded • `{target.name}`",
            f"`{host}:{host_port}` → `{target.name}:{port}` ({protocol})",
            theme=self.theme,
        )
        card.add_field(name="Give people this", value=util.code_block(f"{host}:{host_port}"),
                       inline=False)
        card.add_field(name="Inside the server",
                       value=f"Your app must listen on `0.0.0.0:{port}` "
                             f"(not 127.0.0.1) for the forward to reach it.", inline=False)
        theme.add_field(card, "Quota", theme.quota(entitlement.used_ports + 1,
                                                   entitlement.ports, noun="forward"), True)
        if node and node.is_tailscale:
            theme.add_field(card, "Transport",
                            "🔒 Tailscale — reachable from your tailnet without a public IP",
                            True)
        await self.done(spinner, card)

    @commands.command(name="unforward", aliases=["closeport", "removeport", "delport"],
                      help="Close a forwarded port.")
    @throttle()
    async def unforward(self, ctx: commands.Context, port: Optional[int] = None,
                        *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        forwards = [Forward.from_row(row) for row in
                    await util.run_blocking(self.services.repo.forwards_for, target.name)]
        if not forwards:
            await self.note(ctx, "Nothing to remove",
                            f"`{target.name}` has no port forwards.")
            return
        if port is None:
            await self.fail(
                ctx, "Which port?",
                f"`{self.prefix}unforward <port>`\n\nCurrent forwards on `{target.name}`:\n"
                + "\n".join(f"• guest `{item.guest_port}` → host `{item.host_port}` "
                            f"({item.protocol})" for item in forwards[:12]),
            )
            return
        match = next((item for item in forwards if item.guest_port == int(port)), None)
        if match is None:
            await self.fail(ctx, "Not forwarded",
                            f"Port {port} is not forwarded on `{target.name}`.\n\n"
                            f"Open ports: "
                            f"{util.human_list([util.inline(str(i.guest_port)) for i in forwards])}")
            return
        spinner = await self.busy(ctx, f"Closing port {port}…")
        result = await self.services.ports.remove(match.id, actor=ctx.author)
        await self.result(ctx, spinner, result,
                          success_title=f"Port {port} closed • `{target.name}`",
                          failure_title="Could not remove")

    @commands.command(name="forwards", aliases=["portlist", "listports", "myports"],
                      help="List every forward you own.")
    @throttle()
    async def forwards(self, ctx: commands.Context) -> None:
        rows = await util.run_blocking(self.services.repo.forwards_of, ctx.author.id)
        entitlement = self.entitlement(ctx)
        cluster = self.services.cluster
        card = theme.embed(
            "🔌 Your port forwards",
            theme.quota(len(rows), entitlement.ports, noun="forward"),
            "network", theme=self.theme,
        )
        if not rows:
            theme.add_field(card, "Empty",
                            f"Open one with `{self.prefix}forward <port>` — for example "
                            f"`{self.prefix}forward 25565`.", False)
            await self.say(ctx, card)
            return
        grouped: Dict[str, List[str]] = {}
        for row in rows:
            node = cluster.get(row.get("node") or "")
            host = node.host if node else str(row.get("node") or "")
            grouped.setdefault(str(row["server"]), []).append(
                f"`{host}:{row['host_port']}` → `{row['guest_port']}` ({row['protocol']})"
            )
        for server, lines in grouped.items():
            theme.add_field(card, f"📦 `{server}` ({len(lines)})", "\n".join(lines[:12]), False)
        await self.say(ctx, card)

    @commands.command(name="reforward", aliases=["fixports", "recreateports"],
                      help="Re-create all forwards after a node reboot.")
    @throttle()
    async def reforward(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        spinner = await self.busy(ctx, f"Re-creating forwards on `{target.name}`…")
        made = await self.services.ports.rebuild_for(target.row, actor=ctx.author)
        if not made:
            await self.done(spinner, theme.info(
                "Nothing to do", f"`{target.name}` has no stored forwards.",
                theme=self.theme))
            return
        await self.done(spinner, theme.success(
            f"Forwards re-created • `{target.name}`",
            "\n".join(f"• `{item}`" for item in made),
            theme=self.theme))

    # ── slash mirror ─────────────────────────────────────────────────────────
    @discord.app_commands.command(name="forward", description="Forward a port into your server.")
    @discord.app_commands.describe(
        port="The port inside your server (e.g. 25565)",
        protocol="tcp, udp or both",
        name="Server name (blank = your first)",
    )
    @discord.app_commands.choices(protocol=[
        discord.app_commands.Choice(name="TCP + UDP", value="both"),
        discord.app_commands.Choice(name="TCP only", value="tcp"),
        discord.app_commands.Choice(name="UDP only", value="udp"),
    ])
    async def slash_forward(self, interaction: discord.Interaction, port: int,
                            protocol: str = "both", name: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.forward.callback(self, ctx, port=port, protocol=protocol, name=name)

    @discord.app_commands.command(name="forwards", description="List every forward you own.")
    async def slash_forwards(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.forwards.callback(self, ctx)

    @discord.app_commands.command(name="ports", description="The port-forwarding panel.")
    async def slash_ports(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.ports.callback(self, ctx, name="")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PortCog(bot))
