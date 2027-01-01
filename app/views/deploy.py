"""
Deployment views
================

The button-driven flow that replaces a wall of commands.  One command
(``!deploy`` or ``/deploy``) opens :class:`DeployView`, and from there every
choice is a click:

.. code-block:: text

    ┌─ Deploy a server ───────────────────────────┐
    │ 1. Type    📦 LXC container  🖥️ KVM machine  │  ← buttons
    │ 2. Image   [Ubuntu 24.04        ▾]          │  ← select
    │ 3. Node    [Auto (best fit)     ▾]          │  ← select
    │ 4. Specs   [Customise…        ]             │  ← modal (paid) or fixed
    │            ✅ Deploy    ✖ Cancel            │
    └─────────────────────────────────────────────┘
              ↓ progress panel (11 live steps)
              ↓ success card + DM with credentials

The panel keeps its state in one :class:`DeployState` dataclass so a refresh
never loses a choice, and every change re-renders the same message instead of
posting a new one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import discord

from .. import theme, util
from ..config import HostingMode, Virtualisation
from ..models import DEFAULT_OS, ServerBlueprint, os_choices, os_label
from ..security import PermissionDenied
from ..services import PROVISION_STEPS, DeploymentRequest
from .base import (
    BaseView,
    ProgressPanel,
    confirm_action,
    deny,
    options_for,
    respond,
    safe_edit,
)

LOGGER = logging.getLogger("views.deploy")


@dataclass
class DeployState:
    """Everything the user has chosen so far."""

    kind: Virtualisation = Virtualisation.LXC
    os: str = DEFAULT_OS
    node: str = ""            # empty = automatic placement
    ram_mb: int = 0           # 0 = the plan's default
    vcpu: int = 0
    disk_gb: int = 0
    hostname: str = ""
    name: str = ""            # empty = generated
    ipv6: bool = False
    ssh: bool = True

    def specs(self, entitlement: Any) -> Tuple[int, int, int]:
        return (
            int(self.ram_mb or entitlement.ram_mb),
            int(self.vcpu or entitlement.vcpu),
            int(self.disk_gb or entitlement.disk_gb),
        )


class DeployView(BaseView):
    """The "new server" wizard."""

    def __init__(self, services: Any, author_id: int, *,
                 kind: Optional[Virtualisation] = None,
                 os_key: str = "", node: str = "", timeout: int = 900) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.state = DeployState(
            kind=kind or Virtualisation.LXC,
            os=(os_key or services.config.default_os or DEFAULT_OS).lower(),
            node=node,
        )
        self.entitlement = services.entitlements.for_user(author_id)
        self.name_preview = services.naming.next_name(
            _UserLike(author_id), kind=self.state.kind
        )
        self.error: str = ""
        self._sync_children()

    # ── children ─────────────────────────────────────────────────────────────
    def _sync_children(self) -> None:
        """Enable/disable and relabel the controls for the current state."""
        plan = self.entitlement.plan
        types = self.entitlement.allowed_types
        self.type_select.options = options_for([
            (kind.value, f"{theme.type_icon(kind)} {kind.label}",
             _TYPE_BLURB[kind])
            for kind in (Virtualisation.LXC, Virtualisation.KVM)
        ], default=self.state.kind.value)
        self.type_select.disabled = len(types) < 2

        available = [entry for entry in os_choices()]
        self.os_select.options = options_for([
            (key, label, key) for key, label in available
        ], default=self.state.os)

        supported = [
            node for node in self.services.cluster.nodes
            if node.supports(self.state.kind)
        ]
        if supported:
            if not self.state.node or not any(n.name == self.state.node for n in supported):
                self.state.node = supported[0].name
            node_entries = [
                (node.name, f"{node.pill.split()[0]} {node.name}",
                 f"{node.spec.types_label} • {node.load.score:.0f}% load • {node.region or 'no region'}")
                for node in supported
            ]
            self.node_select.disabled = False
            self.node_select.options = options_for(node_entries[:25], default=self.state.node)
        else:
            self.state.node = ""
            self.node_select.disabled = True
            self.node_select.options = options_for(
                [("__none__", "No nodes available", "Add a node in /admin")],
                default="__none__",
            )

        can_resize = self.entitlement.allows("resize")
        if can_resize:
            self.customise.disabled = False
            self.customise.label = "Customise specs"
            if self.customise not in self.children:
                self.add_item(self.customise)
        elif self.customise in self.children:
            self.remove_item(self.customise)

        can_ipv6 = self.entitlement.allows("ipv6")
        if can_ipv6:
            self.ipv6_toggle.disabled = False
            self.ipv6_toggle.label = "IPv6: on" if self.state.ipv6 else "IPv6: off"
            if self.ipv6_toggle not in self.children:
                self.add_item(self.ipv6_toggle)
        else:
            self.state.ipv6 = False
            if self.ipv6_toggle in self.children:
                self.remove_item(self.ipv6_toggle)

    # ── rendering ────────────────────────────────────────────────────────────
    async def render(self) -> discord.Embed:
        plan = self.entitlement.plan
        ram_mb, vcpu, disk_gb = self.state.specs(self.entitlement)
        kind = self.state.kind
        nodes = self.services.cluster.candidates(kind)
        placement = self.services.cluster.place(kind, ram_mb=ram_mb, prefer=self.state.node)

        card = theme.embed(
            f"🚀 Deploy a {kind.value.upper()} server",
            f"{self.theme.branding.tagline}\n\n"
            f"-# Plan **{plan.name}** • {self.entitlement.servers_left} server slot(s) left",
            "brand", theme=self.theme,
        )
        theme.add_field(card, "1 · Virtualisation",
                        f"{theme.type_label(kind)}\n-# {_TYPE_BLURB[kind]}", False)
        theme.add_field(card, "2 · Operating system",
                        f"🧬 {os_label(self.state.os)}\n-# `{self.state.os}`", False)
        chosen_node = placement.node.name if placement.node else "—"
        theme.add_field(
            card, "3 · Node",
            f"🖥️ `{chosen_node}`" +
            f"\n-# {len(nodes)} of {len(self.services.cluster)} node(s) offer "
            f"{kind.value.upper()} and are online",
            False,
        )
        theme.add_field(
            card, "4 · Specifications",
            f"💾 {util.mb_to_text(ram_mb)} RAM • ⚙️ {vcpu} vCPU • 🗄️ {disk_gb} GB disk"
            f"\n-# Plan maximum: {util.mb_to_text(plan.ram_mb)} / {plan.vcpu} vCPU / "
            f"{plan.disk_gb} GB",
            False,
        )
        lifetime = self.entitlement.lifetime_days or self.services.config.limits.lifetime_days
        theme.add_field(
            card, "5 · Name & lifetime",
            f"🏷️ `{self.state.name or self.name_preview}`"
            f"\n-# {'never expires' if not lifetime else f'{lifetime} days, renewable'}",
            False,
        )
        extras = []
        if self.state.ssh:
            extras.append("SSH ready")
        if self.state.ipv6:
            extras.append("IPv6")
        if self.entitlement.allows("web_console"):
            extras.append("browser console")
        if extras:
            theme.add_field(card, "Included", " • ".join(extras), False)

        if placement.reason and placement.node is None:
            self.error = placement.reason
        if self.error:
            theme.add_field(card, "⚠️ Heads up", self.error, False)
        card.set_footer(
            text=util.truncate(
                f"{self.theme.footer} • step 1-4 above, then press Deploy", 2048),
            icon_url=self.theme.icon or None,
        )
        return card

    # ── controls ─────────────────────────────────────────────────────────────
    @discord.ui.select(placeholder="Choose the virtualisation type", min_values=1, max_values=1)
    async def type_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        kind = Virtualisation(str(select.values[0]).lower())
        if not self.entitlement.allows_type(kind):
            self.error = (
                f"Your **{self.entitlement.plan.name}** plan does not include "
                f"{kind.value.upper()} servers."
            )
            await self.refresh(interaction)
            return
        self.error = ""
        self.state.kind = kind
        if not any(node.supports(kind) for node in self.services.cluster.nodes):
            self.error = f"No node in the cluster offers {kind.value.upper()} servers yet."
        if self.state.node and not self.services.cluster.get(self.state.node).supports(kind):
            self.state.node = ""
        self.name_preview = self.services.naming.next_name(_UserLike(self.author_id), kind=kind)
        self._sync_children()
        await self.refresh(interaction)

    @discord.ui.select(placeholder="Choose an operating system", min_values=1, max_values=1)
    async def os_select(self, interaction: discord.Interaction,
                        select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.state.os = str(select.values[0]).lower()
        self.error = ""
        await self.refresh(interaction)

    @discord.ui.select(placeholder="Choose a node", min_values=1, max_values=1)
    async def node_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        chosen = str(select.values[0])
        self.state.node = "" if chosen == "__none__" else chosen
        self.error = ""
        self._sync_children()
        await self.refresh(interaction)

    @discord.ui.button(label="Customise specs", style=discord.ButtonStyle.secondary, emoji="🎚️",
                       row=2)
    async def customise(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("resize"):
            await deny(interaction,
                       "Custom specs are a premium feature — your plan uses fixed specs.",
                       title="Plan upgrade needed")
            return
        modal = SpecsModal(self, self.entitlement)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="IPv6: off", style=discord.ButtonStyle.secondary, emoji="🌐", row=2)
    async def ipv6_toggle(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if not self.entitlement.allows("ipv6"):
            await deny(interaction, "Dedicated IPv6 is a premium feature on this plan.",
                       title="Plan upgrade needed")
            return
        self.state.ipv6 = not self.state.ipv6
        self._sync_children()
        await self.refresh(interaction)

    @discord.ui.button(label="Rename", style=discord.ButtonStyle.secondary, emoji="🏷️", row=2)
    async def rename(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(NameModal(self))

    @discord.ui.button(label="Deploy", style=discord.ButtonStyle.success, emoji="✅", row=3)
    async def deploy(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction, policy="provision"):
            return
        await self._run_deploy(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, emoji="✖", row=3)
    async def cancel(self, interaction: discord.Interaction,
                     button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close(note="Deployment cancelled — nothing was created.")

    # ── the actual build ─────────────────────────────────────────────────────
    async def _run_deploy(self, interaction: discord.Interaction) -> None:
        services = self.services
        ram_mb, vcpu, disk_gb = self.state.specs(self.entitlement)
        request = DeploymentRequest(
            user=interaction.user,
            kind=self.state.kind,
            os=self.state.os,
            node=self.state.node,
            ram_mb=ram_mb,
            vcpu=vcpu,
            disk_gb=disk_gb,
            ssh=self.state.ssh,
            ipv6=self.state.ipv6,
            hostname=self.state.hostname or self.state.name or "",
            name=self.state.name or "",
        )

        panel = ProgressPanel(
            services, interaction,
            f"Deploying your {self.state.kind.value.upper()} server",
            PROVISION_STEPS,
            subtitle=f"{os_label(self.state.os)} • {util.mb_to_text(ram_mb)} RAM • "
                     f"{vcpu} vCPU • {disk_gb} GB",
        )
        for child in self.children:
            child.disabled = True
        await safe_edit(self.message, view=self)
        await panel.start()

        def on_step(index: int, state: str, detail: str = "") -> Any:
            return panel.step(index, state, detail)

        try:
            outcome = await services.servers.deploy(request, on_step=on_step)
        except PermissionDenied as exc:
            await panel.finish(embed=theme.error(exc.title, exc.message, theme=self.theme))
            return
        except RuntimeError as exc:
            await panel.finish(embed=theme.error(
                "Deployment failed", str(exc), theme=self.theme))
            return
        except Exception as exc:  # pragma: no cover - unexpected
            LOGGER.exception("deploy crashed")
            await panel.finish(embed=theme.error(
                "Deployment failed",
                "Something went wrong while provisioning your server. The error has been logged — please try again or contact staff.",
                theme=self.theme))
            return

        server = outcome["server"]
        credentials = outcome["credentials"]
        node = outcome["node"]
        success = _success_embed(services, server, node, self.theme)
        await panel.finish(embed=success)
        await _send_credentials(services, interaction.user, server, credentials)


_TYPE_BLURB: Dict[Virtualisation, str] = {
    Virtualisation.LXC: "System container — boots in seconds, shares the host kernel, "
                        "cheapest on RAM. Best for web apps, bots and game servers.",
    Virtualisation.KVM: "Full virtual machine — its own kernel, nested virtualisation "
                        "and custom kernels possible. Takes a few minutes to build.",
}


class _UserLike:
    """Minimal stand-in so naming can work from an id alone."""

    def __init__(self, user_id: Any, name: str = "") -> None:
        self.id = int(user_id) if str(user_id).isdigit() else 0
        self.name = name or str(user_id)
        self.display_name = self.name


# ═════════════════════════════════════════════════════════════════════════════
# Modals
# ═════════════════════════════════════════════════════════════════════════════


class SpecsModal(discord.ui.Modal):
    """Let a premium user pick their own RAM / vCPU / disk."""

    def __init__(self, view: DeployView, entitlement: Any) -> None:
        super().__init__(title="Customise specifications", timeout=300)
        self.view = view
        self.entitlement = entitlement
        ram_mb, vcpu, disk_gb = view.state.specs(entitlement)
        self.ram = discord.ui.TextInput(
            label=f"RAM in MB (max {entitlement.ram_mb})",
            placeholder=f"{ram_mb}", default=str(ram_mb), required=False, max_length=7,
        )
        self.vcpu_input = discord.ui.TextInput(
            label=f"vCPU cores (max {entitlement.vcpu})",
            placeholder=f"{vcpu}", default=str(vcpu), required=False, max_length=4,
        )
        self.disk = discord.ui.TextInput(
            label=f"Disk in GB (max {entitlement.disk_gb})",
            placeholder=f"{disk_gb}", default=str(disk_gb), required=False, max_length=7,
        )
        self.hostname = discord.ui.TextInput(
            label="Hostname inside the server (optional)",
            placeholder=view.state.hostname or view.name_preview,
            required=False, max_length=48,
        )
        for child in (self.ram, self.vcpu_input, self.disk, self.hostname):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:  # discord.py <2.1
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        entitlement = self.entitlement
        try:
            ram_mb = int(str(self.ram.value or 0) or 0)
            vcpu = int(str(self.vcpu_input.value or 0) or 0)
            disk_gb = int(str(self.disk.value or 0) or 0)
        except ValueError:
            await deny(interaction, "RAM, vCPU and disk must be whole numbers.",
                       title="Invalid specs")
            return
        verdict = util.validate_spec(ram_mb or entitlement.ram_mb, vcpu or entitlement.vcpu,
                                     disk_gb or entitlement.disk_gb)
        if not verdict.ok:
            await deny(interaction, verdict.message, title="Invalid specs")
            return
        if ram_mb > entitlement.ram_mb or vcpu > entitlement.vcpu or disk_gb > entitlement.disk_gb:
            await deny(interaction,
                       f"Your plan caps servers at {util.mb_to_text(entitlement.ram_mb)} RAM, "
                       f"{entitlement.vcpu} vCPU and {entitlement.disk_gb} GB disk.",
                       title="Over your plan")
            return
        self.view.state.ram_mb = ram_mb or 0
        self.view.state.vcpu = vcpu or 0
        self.view.state.disk_gb = disk_gb or 0
        self.view.state.hostname = str(self.hostname.value or "").strip()[:48]
        self.view.error = ""
        await self.view.refresh()
        await respond(interaction, embed=theme.success(
            "Specs updated",
            f"{util.mb_to_text(ram_mb or entitlement.ram_mb)} RAM • "
            f"{vcpu or entitlement.vcpu} vCPU • "
            f"{disk_gb or entitlement.disk_gb} GB disk",
            theme=self.view.theme), ephemeral=True)


class NameModal(discord.ui.Modal):
    """Rename the server before it is created."""

    def __init__(self, view: DeployView) -> None:
        super().__init__(title="Choose a server name", timeout=300)
        self.view = view
        self.name = discord.ui.TextInput(
            label="Server name",
            placeholder=view.name_preview,
            default=view.state.name or "",
            required=False,
            max_length=48,
        )
        self.add_item(self.name)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        raw = str(self.name.value or "").strip().lower()
        if not raw:
            self.view.state.name = ""
            await self.view.refresh()
            await respond(interaction, embed=theme.info(
                "Automatic name", f"It will be called `{self.view.name_preview}`.",
                theme=self.view.theme), ephemeral=True)
            return
        verdict = util.validate_name(raw)
        if not verdict.ok:
            await deny(interaction, verdict.message, title="Invalid name")
            return
        if not self.view.services.guard.name_is_free(raw):
            await deny(interaction, f"`{raw}` is already taken.", title="Name in use")
            return
        self.view.state.name = raw
        self.view.error = ""
        await self.view.refresh()
        await respond(interaction, embed=theme.success("Name set", f"`{raw}`",
                                                      theme=self.view.theme), ephemeral=True)


# ═════════════════════════════════════════════════════════════════════════════
# Rebuild flow
# ═════════════════════════════════════════════════════════════════════════════


class RebuildView(BaseView):
    """Pick a new OS for an existing server, then confirm and watch the rebuild."""

    def __init__(self, services: Any, author_id: int, server: Dict[str, Any], *,
                 parent: Optional[Any] = None, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.server = server
        self.parent = parent
        self.os = str(server.get("os") or DEFAULT_OS)
        self.os_select.options = options_for(
            [(key, label, "current" if key == self.os else key)
             for key, label in os_choices()],
            default=self.os,
        )

    async def render(self) -> discord.Embed:
        server = self.server
        card = theme.warning(
            f"Reinstall `{server['name']}`",
            "Everything on the server will be **erased** and the operating system "
            "reinstalled from scratch.\n\n"
            "Your name, node, port forwards and IPv4 address are kept; a **new root "
            "password** is generated and sent to you by DM.",
            theme=self.theme,
        )
        theme.add_field(card, "Server", f"{theme.pill(server.get('state'))} "
                                        f"{util.inline(server['name'])}", False)
        theme.add_field(card, "Current image", f"🧬 {os_label(server.get('os'))}", False)
        theme.add_field(card, "New image", f"🧬 {os_label(self.os)}", False)
        theme.add_field(card, "Kept", "name • node • forwards • IP", True)
        theme.add_field(card, "Lost", "all files, users, packages", True)
        return card

    @discord.ui.select(placeholder="Choose the new operating system", min_values=1, max_values=1)
    async def os_select(self, interaction: discord.Interaction,
                        select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.os = str(select.values[0]).lower()
        await self.refresh(interaction)

    @discord.ui.button(label="Reinstall", style=discord.ButtonStyle.danger, emoji="♻️", row=2)
    async def reinstall(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction, policy="provision"):
            return
        from ..services import REBUILD_STEPS

        server = self.server
        panel = ProgressPanel(
            self.services, interaction, f"Reinstalling `{server['name']}`",
            REBUILD_STEPS, subtitle=f"{os_label(self.os)} • this wipes the disk",
            colour="danger",
        )
        for child in self.children:
            child.disabled = True
        await safe_edit(self.message, view=self)
        await panel.start()

        def on_step(index: int, state: str, detail: str = "") -> Any:
            return panel.step(index, state, detail)

        try:
            outcome = await self.services.servers.rebuild(
                server, os_key=self.os, actor=interaction.user, on_step=on_step)
        except PermissionDenied as exc:
            await panel.finish(embed=theme.error(exc.title, exc.message, theme=self.theme))
            return
        except RuntimeError as exc:
            await panel.finish(embed=theme.error("Reinstall failed", str(exc),
                                                 theme=self.theme))
            return
        new_server = outcome["server"]
        credentials = outcome["credentials"]
        card = theme.success(
            f"Reinstalled `{new_server['name']}`",
            f"🧬 {os_label(new_server.get('os'))} is installed and the server is "
            f"{theme.pill(new_server.get('state'))}.\n\n"
            f"A **new root password** was generated and sent to you by DM.",
            theme=self.theme,
        )
        theme.add_field(card, "Server", util.inline(new_server["name"]), True)
        theme.add_field(card, "Node", util.inline(new_server.get("node")), True)
        await panel.finish(embed=card)
        await _send_credentials(self.services, interaction.user, new_server, credentials,
                                subject="Your reinstalled server")
        if self.parent is not None:
            self.parent.server = new_server
            with contextlib.suppress(Exception):
                await self.parent.refresh()


# ═════════════════════════════════════════════════════════════════════════════
# Shared renderers
# ═════════════════════════════════════════════════════════════════════════════


def _success_embed(services: Any, server: Dict[str, Any], node: Any,
                   theme_: theme.Theme) -> discord.Embed:
    """The public success card (never contains credentials)."""
    kind = Virtualisation(str(server.get("type", "lxc")).lower())
    card = theme.embed(
        f"✅ `{server['name']}` is live",
        f"Your {theme.type_label(kind)} server is **{str(server.get('state')).upper()}** and "
        f"ready to use.\n\n"
        f"-# 🔐 Login details were sent to you by **DM** — never share them.",
        "success", theme=theme_,
    )
    theme.add_field(card, "Specifications",
                    f"💾 {util.mb_to_text(server.get('ram_mb'))} RAM • "
                    f"⚙️ {server.get('vcpu')} vCPU • "
                    f"🗄️ {server.get('disk_gb')} GB disk", True)
    theme.add_field(card, "Image", f"🧬 {os_label(server.get('os'))}", True)
    theme.add_field(card, "Node", f"🖧 {util.inline(server.get('node'))}\n"
                                  f"-# {node.transport}", False)
    if server.get("ipv4"):
        theme.add_field(card, "Address on node", util.inline(server["ipv4"]), True)
    if server.get("ssh_port"):
        theme.add_field(card, "SSH host port", util.inline(server["ssh_port"]), True)
    expires = util.parse_iso(server.get("expires_at"))
    if expires:
        theme.add_field(card, "Lifetime", theme.expiry_line(expires), False)
    card.add_field(
        name="Next steps",
        value=(
            "1. Check your DMs for the SSH command and password\n"
            "2. Run `!manage` (or press **Manage**) to open the control panel\n"
            "3. Use **Ports** to forward a port for your app\n"
            "4. `!help` lists everything else"
        ),
        inline=False,
    )
    return card


async def _send_credentials(services: Any, user: discord.User, server: Dict[str, Any],
                            credentials: Any, *, subject: str = "Your new server") -> bool:
    """DM the credentials; fall back to an ephemeral reply if DMs are closed."""
    config = services.config
    if not config.dm_credentials:
        return False
    card = theme.embed(
        f"🔐 {subject} • `{server['name']}`",
        "\n".join(credentials.as_lines()),
        "vault", theme=getattr(services, "theme", theme.DEFAULT_THEME),
    )
    card.add_field(
        name="Keep this private",
        value="Anyone with this password has **root** on your server. "
              "Rotate it from the manage panel if it ever leaks.",
        inline=False,
    )
    try:
        await user.send(embed=card)
        return True
    except (discord.Forbidden, discord.HTTPException):
        LOGGER.info("Could not DM credentials to %s", user.id)
        return False


__all__ = ["DeployState", "DeployView", "NameModal", "RebuildView", "SpecsModal"]
