"""
Server commands
===============

Everything that operates on an existing server.  Each command is a thin wrapper:
resolve the server, check permission, call a service, render the result.  The
same actions are all available as buttons on the manage panel — these exist for
people who prefer typing, for scripting, and because a few of them take an
argument the panel cannot guess (``!exec``, ``!forward``, ``!resize``).

Command list
------------
Power:      ``start`` ``stop`` ``restart``
Inspect:    ``stats`` ``console`` ``localip`` ``processes`` ``netinfo`` ``syslog``
Run:        ``exec``
Lifecycle:  ``rebuild`` ``delete`` ``renew``
Access:     ``ssh`` ``password`` ``sshkey`` ``webssh``
Premium:    ``snapshot`` ``resize`` ``migrate``
Sharing:    ``share`` ``unshare`` ``shared``
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from .. import theme, util
from ..config import Virtualisation
from ..models import os_label
from ..security import PermissionDenied
from ..views.deploy import _send_credentials, RebuildView
from ..views.manage import ManageView
from .base import HostingCog, feature, throttle

LOGGER = logging.getLogger("commands.servers")


class ServerCog(HostingCog):
    """Day-to-day control of a server."""

    # ── power ────────────────────────────────────────────────────────────────
    @commands.command(name="start", aliases=["boot", "poweron"],
                      help="Start one of your servers.")
    @throttle()
    async def start(self, ctx: commands.Context, *, name: str = "") -> None:
        await self._power(ctx, name, "start")

    @commands.command(name="stop", aliases=["shutdown", "poweroff"],
                      help="Stop a server. Add `force` to cut the power.")
    @throttle()
    async def stop(self, ctx: commands.Context, *, name: str = "") -> None:
        await self._power(ctx, name, "stop", force="force" in name.lower().split())

    @commands.command(name="restart", aliases=["reboot"], help="Restart a server.")
    @throttle()
    async def restart(self, ctx: commands.Context, *, name: str = "") -> None:
        await self._power(ctx, name, "restart", force="force" in name.lower().split())

    async def _power(self, ctx: commands.Context, name: str, action: str, *,
                     force: bool = False) -> None:
        label = " ".join(word for word in name.split() if word.lower() != "force")
        target = await self.server(ctx, label or None)
        spinner = await self.busy(ctx, f"{action.title()}ing `{target.name}`…")
        result = await self.services.servers.power(target.row, action, force=force,
                                                   actor=ctx.author)
        await self.result(ctx, spinner, result, success_title=f"{action.title()} • `{target.name}`",
                          failure_title=f"Could not {action}")

    # ── inspection ───────────────────────────────────────────────────────────
    @commands.command(name="stats", aliases=["usage", "vpsinfo"],
                      help="Live CPU, RAM, disk and network for a server.")
    @throttle()
    async def stats(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        spinner = await self.busy(ctx, f"Reading `{target.name}`…")
        info = await self.services.servers.info(target.row)
        forwards = await util.run_blocking(self.services.repo.forwards_for, target.name)
        node = self.services.cluster.get(target.node)

        card = theme.embed(
            f"📊 `{target.name}`",
            f"{theme.pill(info.state)} • {theme.type_label(target.kind)} • "
            f"{os_label(target.row.get('os'))}\n"
            f"-# up {util.format_duration(info.uptime_seconds)} • node "
            f"`{target.node}`{f' {node.pill.split()[0]}' if node else ''}",
            "info", theme=self.theme, thumbnail=False,
        )
        card.add_field(name="CPU", value=theme.meter(info.cpu / 100), inline=False)
        card.add_field(name="Memory",
                       value=f"{theme.meter(info.ram_percent)}\n-# "
                             f"{util.mb_to_text(info.ram_used_mb)} of "
                             f"{util.mb_to_text(info.ram_total_mb)}", inline=False)
        card.add_field(name="Disk",
                       value=f"{theme.meter(info.disk_percent)}\n-# "
                             f"{info.disk_used_gb:.1f} GB of {info.disk_total_gb:.0f} GB",
                       inline=False)
        theme.add_field(card, "Network",
                        f"⬇️ {util.format_bytes(info.net_in)}/s\n"
                        f"⬆️ {util.format_bytes(info.net_out)}/s", True)
        theme.add_field(card, "Address", util.inline(info.ipv4 or target.row.get("ipv4") or "—"),
                        True)
        theme.add_field(card, "Processes", util.inline(info.processes or "—"), True)
        theme.add_field(card, "Lifetime", theme.expiry_line(target.row.get("expires_at")), True)
        if forwards:
            host = node.host if node else target.node
            lines = [f"`{host}:{row['host_port']}` → `{row['guest_port']}` ({row['protocol']})"
                     for row in forwards[:6]]
            theme.add_field(card, f"🔌 Forwards ({len(forwards)})", "\n".join(lines), False)
        await self.done(spinner, card)

    @commands.command(name="console", aliases=["tail"],
                      help="Tail the server's console/system log.")
    @throttle()
    async def console(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        spinner = await self.busy(ctx, f"Attaching to `{target.name}`…")
        result = await self.services.servers.console(target.row)
        card = (theme.embed(f"📟 `{target.name}` • console",
                            util.code_block(result.stdout or result.detail, limit=1400),
                            "dark", theme=self.theme, thumbnail=False)
                if result.ok else
                theme.error("Console unavailable", result.detail, theme=self.theme))
        await self.done(spinner, card)

    @commands.command(name="exec", aliases=["run", "cmd", "shell"],
                      help="Run one command inside your server.")
    @throttle("exec")
    async def exec_command(self, ctx: commands.Context, *, command: str = "") -> None:
        if not command.strip():
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}exec <command>`\n\n"
                            f"Example: `{self.prefix}exec apt update && apt upgrade -y`")
            return
        parts = command.split(maxsplit=1)
        maybe_name = parts[0]
        target: Any = None
        if len(parts) == 2 and self.services.repo.server(maybe_name):
            target = await self.server(ctx, maybe_name)
            command = parts[1]
        if target is None:
            target = await self.server(ctx, None)
        self.services.guard.require_running(target)
        spinner = await self.busy(ctx, f"Running on `{target.name}`…")
        result = await self.services.servers.execute(target.row, command, actor=ctx.author)
        body = result.stdout or result.stderr or result.detail
        card = theme.embed(
            f"⌨️ `{target.name}` • {util.truncate(command, 60)}",
            util.code_block(body, limit=1500) if body.strip() else "*(no output)*",
            "success" if result.ok else "danger", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Exit code", util.inline(result.code), True)
        theme.add_field(card, "Took", util.inline(util.format_duration(result.seconds)), True)
        await self.done(spinner, card)

    @commands.command(name="localip", aliases=["ip", "getip", "localip-local"],
                      help="The address your server has on its node.")
    @throttle()
    async def localip(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        spinner = await self.busy(ctx, f"Asking `{target.node}`…")
        result = await self.services.servers.local_ip(target.row)
        data = result.data or {}
        card = theme.embed(
            f"📍 Addresses • `{target.name}`",
            ("Where your server lives on the node, and how the bot reaches that node."
             if result.ok else result.detail),
            "network" if result.ok else "danger", theme=self.theme, thumbnail=False,
        )
        theme.add_field(card, "Server (local on node)",
                        util.inline(data.get("guest_ip") or target.row.get("ipv4") or "—"), True)
        theme.add_field(card, "Node address", util.inline(data.get("node_ip") or target.node), True)
        theme.add_field(card, "Node local IP", util.inline(data.get("node_local_ip") or "—"), True)
        theme.add_field(card, "Transport",
                        "🔒 Tailscale — no public IPv4 needed" if data.get("node_tailscale")
                        else "LAN / public address", False)
        if target.row.get("ssh_port"):
            node = self.services.cluster.get(target.node)
            theme.add_field(card, "SSH from the node",
                            util.code_block(
                                f"ssh -p {target.row['ssh_port']} "
                                f"{target.row.get('ssh_user') or 'root'}@"
                                f"{data.get('guest_ip') or target.row.get('ipv4') or '<ip>'}"),
                            False)
        await self.done(spinner, card)

    @commands.command(name="processes", aliases=["ps", "proclist"],
                      help="Top processes inside your server.")
    @throttle()
    async def processes(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        node = await self.node(ctx, target.node)
        driver = self.services.cluster.driver_for(node)
        result = await driver.processes(target.name, Virtualisation(target.kind))
        await self.say(ctx, theme.embed(
            f"🧾 Processes • `{target.name}`",
            util.code_block(result.stdout or result.detail, limit=1400),
            "dark", theme=self.theme, thumbnail=False))

    @commands.command(name="netinfo", aliases=["network", "ifconfig"],
                      help="Interfaces, routes and DNS inside your server.")
    @throttle()
    async def netinfo(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        result = await self.services.servers.execute(
            target.row, "ip -brief addr; echo '--- routes ---'; ip route; "
                        "echo '--- dns ---'; cat /etc/resolv.conf | head -n 5",
            actor=ctx.author)
        await self.say(ctx, theme.embed(
            f"🌐 Network • `{target.name}`",
            util.code_block(result.stdout or result.detail, limit=1400),
            "network", theme=self.theme, thumbnail=False))

    @commands.command(name="syslog", aliases=["logs", "journal"],
                      help="Recent system log lines from your server.")
    @throttle()
    async def syslog(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        node = await self.node(ctx, target.node)
        driver = self.services.cluster.driver_for(node)
        result = await driver.logs(target.name, Virtualisation(target.kind), lines=40)
        await self.say(ctx, theme.embed(
            f"📜 Logs • `{target.name}`",
            util.code_block(result.stdout or result.detail, limit=1400),
            "dark", theme=self.theme, thumbnail=False))

    # ── lifecycle ────────────────────────────────────────────────────────────
    @commands.command(name="rebuild", aliases=["reinstall", "reset"],
                      help="Reinstall the OS, keeping name, node and forwards.")
    @throttle("provision")
    async def rebuild(self, ctx: commands.Context, *, arguments: str = "") -> None:
        parts = arguments.split()
        target = await self.server(ctx, parts[-1] if len(parts) > 1 else (parts[0] or None),
                                   destructive=True)
        os_key = parts[0] if (parts and ":" in parts[0]) else ""
        view = RebuildView(self.services, ctx.author.id, dict(target.row))
        if os_key:
            view.os = os_key.lower()
            with contextlib.suppress(Exception):
                view.os_select.options = [
                    option for option in view.os_select.options
                ]
        await self.panel(ctx, view)

    @commands.command(name="delete", aliases=["destroy", "remove"],
                      help="Destroy a server and free its slot.")
    @throttle("provision")
    async def delete(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None, destructive=True)
        from ..views.base import confirm_action

        confirmed = await confirm_action(
            ctx.interaction if ctx.interaction is not None else _FakeInteraction(ctx),
            self.services,
            title=f"Delete `{target.name}`?",
            detail=(
                "This **destroys the server and every file on it**. It cannot be undone.\n\n"
                f"• {util.mb_to_text(target.row.get('ram_mb'))} RAM • "
                f"{target.row.get('vcpu')} vCPU • {target.row.get('disk_gb')} GB disk\n"
                f"• node `{target.node}` • "
                f"{len(await util.run_blocking(self.services.repo.forwards_for, target.name))} "
                f"port forward(s)\n\n"
                f"Type `{self.prefix}delete {target.name} confirm` to skip this prompt."
            ),
            confirm_label="Delete forever", emoji="🗑️",
        )
        if not confirmed:
            return
        spinner = await self.busy(ctx, f"Deleting `{target.name}`…")
        result = await self.services.servers.delete(target.row, actor=ctx.author,
                                                    reason="deleted by owner")
        await self.result(ctx, spinner, result, success_title=f"`{target.name}` deleted",
                          failure_title="Delete failed")

    @commands.command(name="renew", aliases=["extend"],
                      help="Extend a server's lifetime when renewal is open.")
    @throttle()
    async def renew(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        allowed, reason = self.services.servers.renewable(target.row)
        if not allowed and not self.is_staff(ctx):
            await self.note(ctx, "Renewal is closed", reason)
            return
        spinner = await self.busy(ctx, f"Renewing `{target.name}`…")
        result = await self.services.servers.renew(target.row, actor=ctx.author,
                                                   staff=self.is_staff(ctx))
        if result.ok:
            new_expiry = result.data.get("expires_at")
            card = theme.success(
                f"Renewed `{target.name}`",
                f"{result.message}\n\n-# New expiry: {theme.expiry_line(new_expiry)}",
                theme=self.theme,
            )
            await self.done(spinner, card)
        else:
            await self.done(spinner, theme.error("Renewal failed", result.detail,
                                                 theme=self.theme))

    # ── access ───────────────────────────────────────────────────────────────
    @commands.command(name="ssh", aliases=["login", "credentials", "sshcommand"],
                      help="Your SSH command and address, sent by DM.")
    @throttle()
    async def ssh(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None)
        node = self.services.cluster.get(target.node)
        credentials = self.services.servers._credentials(target.row)
        card = theme.embed(
            f"🔐 SSH • `{target.name}`",
            "\n".join(credentials.as_lines()),
            "vault", theme=self.theme, thumbnail=False,
        )
        card.add_field(name="Keep it private",
                       value="Anyone with this password has **root** on your server. "
                             f"Rotate it any time with `{self.prefix}password`.",
                       inline=False)
        sent = await _send_credentials(self.services, ctx.author, target.row, credentials,
                                       subject="Your server credentials")
        if sent:
            await self.ok(ctx, "Sent by DM",
                          f"Your login details for `{target.name}` are in your inbox.\n\n"
                          f"-# connect to `{node.host if node else target.node}` on port "
                          f"`{target.row.get('ssh_port') or 22}`")
        else:
            await self.say(ctx, card, ephemeral=True)

    @commands.command(name="password", aliases=["passwd", "resetpw", "vps-password"],
                      help="Rotate the root password (sent to you by DM).")
    @throttle()
    async def password(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None, destructive=True)
        spinner = await self.busy(ctx, f"Rotating the password on `{target.name}`…")
        try:
            outcome = await self.services.servers.set_password(target.row, actor=ctx.author)
        except PermissionDenied as exc:
            await self.done(spinner, theme.error(exc.title, exc.message, theme=self.theme))
            return
        sent = await _send_credentials(self.services, ctx.author, target.row,
                                       outcome["credentials"], subject="New password")
        card = theme.success(
            f"Password rotated • `{target.name}`",
            "Your new root password was sent to you by DM." if sent else
            f"Your DMs are closed, so here it is once:\n`{outcome['credentials'].password}`",
            theme=self.theme,
        )
        theme.add_field(card, "Login",
                        util.code_block(outcome["credentials"].ssh_command), False)
        await self.done(spinner, card)

    @commands.command(name="sshkey", aliases=["addkey", "pubkey"],
                      help="Install an SSH public key on your server.")
    @feature("ssh_keys")
    @throttle()
    async def sshkey(self, ctx: commands.Context, *, key: str = "") -> None:
        if not key.strip():
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}sshkey <your public key>`\n\n"
                            f"Example: `{self.prefix}sshkey ssh-ed25519 AAAA… you@laptop`\n"
                            f"-# Never paste a **private** key. Find the public one with "
                            f"`cat ~/.ssh/id_ed25519.pub`.")
            return
        target = await self.server(ctx, None, feature_flag="ssh_keys")
        spinner = await self.busy(ctx, f"Installing the key on `{target.name}`…")
        result = await self.services.servers.add_ssh_key(target.row, key.strip(),
                                                         actor=ctx.author)
        await self.result(ctx, spinner, result, success_title="SSH key installed",
                          failure_title="Could not install")

    @commands.command(name="webssh", aliases=["terminal", "browserconsole"],
                      help="A short-lived browser terminal link.")
    @feature("web_console")
    @throttle()
    async def webssh(self, ctx: commands.Context, *, name: str = "") -> None:
        target = await self.server(ctx, name or None, feature_flag="web_console")
        web = getattr(self.services, "web_console", None)
        if web is None or not web.enabled:
            await self.fail(ctx, "Console disabled",
                            "The browser console is switched off. Set "
                            "`WEB_CONSOLE_ENABLED=true` in `.env` and restart the bot.")
            return
        link = await web.issue(target.row, user_id=ctx.author.id)
        if not link:
            await self.fail(ctx, "Console error", "Could not create a console link right now.")
            return
        await self.say(ctx, theme.embed(
            f"🌐 Browser terminal • `{target.name}`",
            f"{link['url']}\n\n"
            f"-# Expires in {link['expires_in']} minutes • {link['max_uses']} uses"
            + (f"\n-# PIN `{link['pin']}` — you will be asked once." if link.get("pin") else ""),
            "vault", theme=self.theme, thumbnail=False), ephemeral=True)

    # ── premium tools ────────────────────────────────────────────────────────
    @commands.command(name="snapshot", aliases=["snap"],
                      help="Create, list or restore a snapshot.")
    @feature("snapshots")
    @throttle()
    async def snapshot(self, ctx: commands.Context, action: str = "list", *, label: str = "") -> None:
        target = await self.server(ctx, None, feature_flag="snapshots")
        action = action.lower()
        if action in ("list", "ls", ""):
            found = await self.services.servers.backups(target.row)
            await self.say(ctx, theme.embed(
                f"📸 Snapshots • `{target.name}`",
                "\n".join(f"• `{item}`" for item in found) or
                f"No snapshots yet. Create one with `{self.prefix}snapshot create before-upgrade`.",
                "vault", theme=self.theme, thumbnail=False))
            return
        if action in ("create", "make", "new"):
            spinner = await self.busy(ctx, f"Snapshotting `{target.name}`…")
            result = await self.services.servers.snapshot(target.row, label, actor=ctx.author)
            await self.result(ctx, spinner, result, success_title="Snapshot created",
                              failure_title="Snapshot failed")
            return
        if action in ("restore", "rollback"):
            if not label:
                await self.fail(ctx, "Usage",
                                f"`{self.prefix}snapshot restore <label>`")
                return
            from ..views.base import confirm_action

            confirmed = await confirm_action(
                ctx.interaction or _FakeInteraction(ctx), self.services,
                title=f"Restore `{label}` on `{target.name}`?",
                detail="Everything written since that snapshot is lost.",
                confirm_label="Restore", emoji="⏪",
            )
            if not confirmed:
                return
            spinner = await self.busy(ctx, f"Restoring `{label}`…")
            result = await self.services.servers.restore(target.row, label, actor=ctx.author)
            await self.result(ctx, spinner, result, success_title="Snapshot restored",
                              failure_title="Restore failed")
            return
        await self.fail(ctx, "Usage",
                        f"`{self.prefix}snapshot <create|list|restore> [label]`")

    @commands.command(name="resize", help="Change RAM, vCPU or disk.")
    @feature("resize")
    @throttle()
    async def resize(self, ctx: commands.Context, what: str = "", value: str = "",
                     *, name: str = "") -> None:
        target = await self.server(ctx, name or None, feature_flag="resize")
        what = what.lower()
        if what not in ("ram", "cpu", "vcpu", "disk") or not value.strip():
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}resize <ram|cpu|disk> <value>`\n\n"
                            f"Examples:\n"
                            f"`{self.prefix}resize ram 4096`   (megabytes)\n"
                            f"`{self.prefix}resize cpu 4`\n"
                            f"`{self.prefix}resize disk 80`    (gigabytes)")
            return
        raw = value.strip().upper().replace("GB", "").replace("MB", "")
        try:
            number = int(float(raw))
        except ValueError:
            await self.fail(ctx, "Invalid value", "Use a whole number.")
            return
        kwargs: Dict[str, int] = {}
        if what == "ram":
            kwargs["ram_mb"] = number if number >= 64 else number * 1024
        elif what in ("cpu", "vcpu"):
            kwargs["vcpu"] = number
        else:
            kwargs["disk_gb"] = number
        spinner = await self.busy(ctx, f"Resizing `{target.name}`…")
        result = await self.services.servers.resize(target.row, actor=ctx.author, **kwargs)
        await self.result(ctx, spinner, result, success_title=f"`{target.name}` resized",
                          failure_title="Resize failed")

    @commands.command(name="migrate", help="Move a server to another node.")
    @feature("migrate")
    @throttle("provision")
    async def migrate(self, ctx: commands.Context, node_name: str = "", *, name: str = "") -> None:
        target = await self.server(ctx, name or None, feature_flag="migrate")
        if not node_name:
            options = [node for node in self.services.cluster.candidates(Virtualisation(target.kind))
                       if node.name != target.node]
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}migrate <node>`\n\n"
                            f"Available: "
                            f"{util.human_list([util.inline(n.name) for n in options]) or 'none'}")
            return
        destination = await self.node(ctx, node_name)
        from ..views.base import confirm_action

        confirmed = await confirm_action(
            ctx.interaction or _FakeInteraction(ctx), self.services,
            title=f"Move `{target.name}` to `{destination.name}`?",
            detail="The server is **rebuilt** on the destination node. Files are not copied — "
                   "you get a clean install of the same size. Port forwards are re-created.",
            confirm_label="Migrate", emoji="🚚",
        )
        if not confirmed:
            return
        spinner = await self.busy(ctx, f"Moving `{target.name}` → `{destination.name}`…")
        result = await self.services.servers.migrate(target.row, destination.name,
                                                     actor=ctx.author)
        await self.result(ctx, spinner, result,
                          success_title=f"`{target.name}` now on `{destination.name}`",
                          failure_title="Migration failed")

    # ── sharing ──────────────────────────────────────────────────────────────
    @commands.command(name="share", help="Give somebody access to your server.")
    @throttle()
    async def share(self, ctx: commands.Context, user: Optional[discord.User] = None,
                    *, name: str = "") -> None:
        if user is None:
            await self.fail(ctx, "Usage",
                            f"`{self.prefix}share <@user> [server]`\n\n"
                            f"Shared users can start/stop, read stats and use the console. "
                            f"They cannot rebuild, delete or change the password.")
            return
        target = await self.server(ctx, name or None)
        if user.id == ctx.author.id:
            await self.fail(ctx, "That's you", "You already own this server.")
            return
        shared = await util.run_blocking(self.services.repo.share_server, target.name, user.id)
        self.services.audit.record("server.share", ctx.author, target=target.name,
                                   detail=str(user.id))
        with contextlib.suppress(discord.HTTPException, Exception):
            await user.send(embed=theme.info(
                f"Shared with you • `{target.name}`",
                f"{ctx.author.mention} gave you access to their server.\n\n"
                f"Run `{self.prefix}manage` to open it.",
                theme=self.theme))
        await self.ok(ctx, "Shared",
                      f"{user.mention} can now manage `{target.name}` "
                      f"({len(shared)} shared user(s)).")

    @commands.command(name="unshare", help="Remove somebody's access.")
    @throttle()
    async def unshare(self, ctx: commands.Context, user: Optional[discord.User] = None,
                      *, name: str = "") -> None:
        if user is None:
            await self.fail(ctx, "Usage", f"`{self.prefix}unshare <@user> [server]`")
            return
        target = await self.server(ctx, name or None)
        shared = await util.run_blocking(self.services.repo.share_server, target.name,
                                        user.id, revoke=True)
        self.services.audit.record("server.unshare", ctx.author, target=target.name,
                                   detail=str(user.id))
        await self.ok(ctx, "Access revoked",
                      f"{user.mention} can no longer manage `{target.name}`.")

    @commands.command(name="shared", aliases=["manage-shared", "sharedwith"],
                      help="Who has access to your servers.")
    @throttle()
    async def shared(self, ctx: commands.Context, *, name: str = "") -> None:
        rows = await self.servers_of(ctx)
        lines: List[str] = []
        for row in rows:
            shared = [str(item) for item in (row.get("shared_with") or [])]
            lines.append(f"{'👥' if shared else '🔒'} `{row['name']}` — "
                         + (util.human_list([f"<@{item}>" for item in shared]) if shared
                            else "private"))
        await self.say(ctx, theme.embed(
            "👥 Sharing", "\n".join(lines), "info", theme=self.theme))

    # ── slash mirrors ────────────────────────────────────────────────────────
    @discord.app_commands.command(name="start", description="Start one of your servers.")
    @discord.app_commands.describe(name="Server name (blank = your first)")
    async def slash_start(self, interaction: discord.Interaction, name: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.start.callback(self, ctx, name=name)

    @discord.app_commands.command(name="stop", description="Stop one of your servers.")
    @discord.app_commands.describe(name="Server name (blank = your first)")
    async def slash_stop(self, interaction: discord.Interaction, name: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.stop.callback(self, ctx, name=name)

    @discord.app_commands.command(name="restart", description="Restart one of your servers.")
    @discord.app_commands.describe(name="Server name (blank = your first)")
    async def slash_restart(self, interaction: discord.Interaction, name: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.restart.callback(self, ctx, name=name)

    @discord.app_commands.command(name="stats", description="Live stats for one of your servers.")
    @discord.app_commands.describe(name="Server name (blank = your first)")
    async def slash_stats(self, interaction: discord.Interaction, name: str = "") -> None:
        ctx = await self.bot.get_context(interaction)
        await self.stats.callback(self, ctx, name=name)

    @discord.app_commands.command(name="exec", description="Run a command inside your server.")
    @discord.app_commands.describe(command="The command to run")
    async def slash_exec(self, interaction: discord.Interaction, command: str) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.exec_command.callback(self, ctx, command=command)

    @discord.app_commands.command(name="rebuild", description="Reinstall your server's OS.")
    async def slash_rebuild(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.rebuild.callback(self, ctx, arguments="")

    @discord.app_commands.command(name="password", description="Rotate your server's root password.")
    async def slash_password(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.password.callback(self, ctx, name="")

    @discord.app_commands.command(name="renew", description="Extend your server's lifetime.")
    async def slash_renew(self, interaction: discord.Interaction) -> None:
        ctx = await self.bot.get_context(interaction)
        await self.renew.callback(self, ctx, name="")


class _FakeInteraction:
    """Adapter so ``confirm_action`` can be used from a prefix command.

    A prefix command has no interaction to defer or follow up on, so this
    implements the three attributes the confirmation helper touches and routes
    replies back to the context.
    """

    def __init__(self, ctx: commands.Context) -> None:
        self.ctx = ctx
        self.user = ctx.author
        self.guild = ctx.guild
        self.channel = ctx.channel
        self.id = 0
        self.response = _FakeResponse()
        self.data: Dict[str, Any] = {}

    @property
    def followup(self) -> "_FakeFollowup":
        return _FakeFollowup(self.ctx)


class _FakeResponse:
    def is_done(self) -> bool:
        return False

    async def send_message(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def defer(self, *args: Any, **kwargs: Any) -> None:
        return None


class _FakeFollowup:
    def __init__(self, ctx: commands.Context) -> None:
        self.ctx = ctx

    async def send(self, content: Optional[str] = None, *, embed: Optional[discord.Embed] = None,
                   view: Optional[discord.ui.View] = None, ephemeral: bool = False,
                   **kwargs: Any) -> discord.Message:
        return await self.ctx.send(content=content, embed=embed, view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerCog(bot))
