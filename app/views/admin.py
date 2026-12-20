"""Admin panels: manage the bot from Discord.

The same :class:`~app.settings.SettingsService` that backs ``/admin`` drives these
views, so a plan edited on a phone and a node added from a browser are the same
change, validated the same way, written to the same audit log.

Discord imposes two shapes this module is built around:

* a modal holds **at most five** text inputs, so a node or a plan is edited
  through two or three small modals that each pre-fill their own fields and
  merge back into the full record;
* a select holds **at most 25** options, so long lists paginate instead.

Panels are author-locked *and* staff-checked: the command layer only opens them
for the owner and staff role, and every callback re-checks through
:meth:`BaseView.guard_interaction`.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import discord

from .. import theme, util
from ..config import HostingMode
from ..settings import (
    BY_KEY,
    CATALOGUE,
    GROUPS,
    NODE_FIELDS,
    PLAN_FIELDS,
    Setting,
    SettingsError,
)
from .base import BaseView, Paginator, defer, deny, options_for, respond, safe_edit

LOGGER = logging.getLogger("views.admin")

__all__ = [
    "AdminHubView", "SettingsView", "NodesAdminView", "PlansAdminView", "AuditAdminView",
    "SettingModal", "NodeModal", "NodeMoreModal", "NodeKeyModal",
    "PlanSpecsModal", "PlanTermsModal", "PlanPlaceModal",
]

#: How many settings fit on one embed page.
FIELDS_PER_PAGE = 12

MODE_CHOICES: Tuple[Tuple[str, str, str], ...] = (
    ("free", "🆓 Free — open deployment", "Anyone can deploy within the free limits"),
    ("invite", "🎟️ Invite — earn capacity", "Members claim plans with invite credit"),
    ("paid", "💳 Paid — buy a plan", "Members order a plan; staff approve it"),
)


def _settings_of(group_key: str) -> List[Setting]:
    return [item for item in CATALOGUE if item.group == group_key]


def _field_value(services: Any, key: str) -> str:
    """The value currently in force, formatted for display."""
    with contextlib.suppress(Exception):
        return str(services.settings.current(key) or "")
    return ""


def _short(text: Any, limit: int = 1024) -> str:
    return util.truncate(str(text if text is not None else "") or "—", limit)


async def _refused(interaction: discord.Interaction, exc: Exception, *,
                   title: str = "Change refused") -> None:
    """Every settings refusal is a sentence an administrator can act on."""
    message = str(exc) if isinstance(exc, SettingsError) else f"{type(exc).__name__}: {exc}"
    await respond(interaction, embed=theme.error(title, message), ephemeral=True)


# ═════════════════════════════════════════════════════════════════════════════
# Hub
# ═════════════════════════════════════════════════════════════════════════════


class AdminHubView(BaseView):
    """The front door: mode, counts, and a button per section."""

    def __init__(self, services: Any, author_id: int, *, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self._sync_mode()

    def _sync_mode(self) -> None:
        current = self.config.mode.value
        self.mode_select.options = options_for(MODE_CHOICES, default=current)
        self.mode_select.placeholder = f"Operating mode: {current}"

    async def render(self) -> discord.Embed:
        settings = self.services.settings
        summary = settings.summary()
        card = theme.embed(
            f"🛡️ {summary['branding']} • admin",
            "Everything here used to live in `.env`. It is stored in the database, "
            "applies **without a restart**, and is edited from here or from the web.",
            "vault", theme=self.theme,
        )
        theme.add_field(card, "Mode", f"{self.config.mode.emoji} {summary['mode_label']}", True)
        theme.add_field(card, "Nodes",
                        f"{summary['nodes_online']}/{summary['nodes']} online"
                        + (f" • {summary['nodes_parked']} parked"
                           if summary.get("nodes_parked") else ""), True)
        theme.add_field(card, "Servers", str(summary["servers"]), True)
        theme.add_field(card, "Plans",
                        f"{summary['plans']} active • {summary['invite_plans']} invite • "
                        f"{summary['paid_plans']} paid", True)
        theme.add_field(card, "Members", str(summary["users"]), True)
        theme.add_field(card, "Dashboard-owned", f"{summary['dashboard_owned']} value(s)", True)
        health = ("🧪 simulated" if summary["simulated_health"] else "🩺 live")
        theme.add_field(card, "Health checks", health, True)
        theme.add_field(card, "Prefix", util.inline(summary["prefix"]), True)
        web = getattr(self.services, "web_console", None)
        admin = getattr(web, "admin", None) if web is not None else None
        if admin is not None and admin.enabled:
            theme.add_field(card, "Web admin", f"[open]({admin.url})", False)
        elif admin is not None:
            theme.add_field(card, "Web admin",
                            "disabled — set `ADMIN_SECRET` in `.env`", False)
        return card

    async def refresh(self, interaction: Optional[discord.Interaction] = None) -> None:
        self._sync_mode()
        card = await self.render()
        if self.message is not None and card is not None:
            await safe_edit(self.message, embed=card, view=self)

    @discord.ui.select(placeholder="Operating mode", min_values=1, max_values=1, row=0)
    async def mode_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        wanted = select.values[0]
        await defer(interaction, ephemeral=True)
        try:
            result = self.services.settings.set_mode(wanted, actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Cannot switch mode")
            await self.refresh()
            return
        seeded = result.get("seeded") or 0
        await respond(interaction, embed=theme.success(
            f"{self.config.mode.emoji} Now in {self.config.mode.label}",
            f"Plans, entitlements and the deploy panel follow immediately."
            + (f"\n\nSeeded **{seeded}** default plan(s) for this mode." if seeded else ""),
            theme=self.theme), ephemeral=True)
        await self.refresh()

    @discord.ui.button(label="Nodes", emoji="🖥️", style=discord.ButtonStyle.primary, row=1)
    async def nodes_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self._open(interaction, NodesAdminView(self.services, self.author_id))

    @discord.ui.button(label="Plans", emoji="📦", style=discord.ButtonStyle.primary, row=1)
    async def plans_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self._open(interaction, PlansAdminView(self.services, self.author_id))

    @discord.ui.button(label="Settings", emoji="🎛️", style=discord.ButtonStyle.primary, row=1)
    async def settings_button(self, interaction: discord.Interaction,
                              button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self._open(interaction, SettingsView(self.services, self.author_id))

    @discord.ui.button(label="Audit", emoji="📜", style=discord.ButtonStyle.secondary, row=1)
    async def audit_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self._open(interaction, AuditAdminView(self.services, self.author_id))

    @discord.ui.button(label="Reload", emoji="↻", style=discord.ButtonStyle.secondary, row=2)
    async def reload_button(self, interaction: discord.Interaction,
                            button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        try:
            values = await util.run_blocking(self.services.settings.load)
        except Exception as exc:
            await respond(interaction, embed=theme.error(
                "Reload failed", str(exc), theme=self.theme), ephemeral=True)
            return
        await respond(interaction, embed=theme.success(
            "Configuration reloaded",
            f"`.env` and **{len(values)}** stored setting(s) re-applied — cluster, theme and "
            f"entitlements rebuilt.", theme=self.theme), ephemeral=True)
        await self.refresh()

    @discord.ui.button(label="Close", emoji="✖️", style=discord.ButtonStyle.danger, row=2)
    async def close_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close(note="Admin panel closed.")

    async def _open(self, interaction: discord.Interaction, view: BaseView) -> None:
        """Swap this panel's message over to a sub-view."""
        card = await view.render()
        await respond(interaction, embed=card, view=view)
        await view.start(interaction)
        with contextlib.suppress(Exception):
            await self.close(disable=False)


# ═════════════════════════════════════════════════════════════════════════════
# Settings
# ═════════════════════════════════════════════════════════════════════════════


class SettingModal(discord.ui.Modal):
    """One setting, one input — which is how 69 settings fit in a modal limit of 5.

    The label carries the allowed values so an administrator does not have to
    remember the grammar, and the placeholder shows the built-in default.
    """

    def __init__(self, view: "SettingsView", setting: Setting, current: str) -> None:
        super().__init__(title=util.truncate(f"{setting.label}", 44), timeout=300)
        self.view = view
        self.setting = setting
        hint = setting.help or ""
        if setting.kind == "choice" and setting.choices:
            hint = f"Choose one of: {', '.join(setting.choices)}. {hint}".strip()
        if setting.kind == "tags" and setting.choices:
            hint = f"Any of: {', '.join(setting.choices)}. {hint}".strip()
        if setting.kind == "bool":
            hint = f"true or false. {hint}".strip()
        if setting.kind == "colour":
            hint = f"Hex, e.g. 7C5CFF or #7C5CFF. {hint}".strip()
        self.value_input = discord.ui.TextInput(
            label=util.truncate(setting.key + (f" ({setting.unit})" if setting.unit else ""), 44),
            default=util.truncate(current, 100) if current else None,
            placeholder=util.truncate(setting.placeholder or setting.default
                                      or ("empty = use the default"), 100),
            required=False,
            style=(discord.TextStyle.paragraph if setting.kind == "multiline"
                   else discord.TextStyle.short),
            max_length=1000 if setting.kind == "multiline" else 200,
        )
        self.add_item(self.value_input)
        if hint:
            self.help_input = discord.ui.TextInput(
                label="About this setting", default=util.truncate(hint, 300),
                style=discord.TextStyle.paragraph, required=False, max_length=400)
            # Read-only in spirit: whatever is typed here is ignored on submit.
            self.add_item(self.help_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        raw = str(self.value_input.value or "")
        await defer(interaction, ephemeral=True)
        try:
            if raw.strip() == "":
                result = self.view.services.settings.reset(self.setting.key,
                                                           actor=interaction.user)
                headline = f"{self.setting.label} reset"
                detail = "Falls back to `.env`, then to the built-in default."
            else:
                result = self.view.services.settings.set(self.setting.key, raw,
                                                         actor=interaction.user)
                applied = (result.get("changed") or {}).get(self.setting.key, raw)
                headline = f"{self.setting.label} → {applied}"
                detail = "Applied live — no restart needed."
        except SettingsError as exc:
            await _refused(interaction, exc)
            return
        await respond(interaction, embed=theme.success(headline, detail, theme=self.view.theme),
                      ephemeral=True)
        await self.view.refresh()


class SettingsView(BaseView):
    """Browse the catalogue group by group and edit one setting at a time."""

    def __init__(self, services: Any, author_id: int, *, group: str = "mode",
                 page: int = 0, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.group = group if any(item.key == group for item in GROUPS) else GROUPS[0].key
        self.page = max(0, page)
        self._sync_group_select()
        self._sync_setting_select()

    # ── state ────────────────────────────────────────────────────────────────
    @property
    def fields(self) -> List[Setting]:
        return _settings_of(self.group)

    @property
    def pages(self) -> int:
        return max(1, -(-len(self.fields) // FIELDS_PER_PAGE))

    @property
    def page_fields(self) -> List[Setting]:
        self.page = max(0, min(self.page, self.pages - 1))
        start = self.page * FIELDS_PER_PAGE
        return self.fields[start:start + FIELDS_PER_PAGE]

    def _sync_group_select(self) -> None:
        entries = [(group.key, f"{group.emoji} {group.label}", group.blurb) for group in GROUPS]
        self.group_select.options = options_for(entries, default=self.group)
        self.group_select.placeholder = "Setting group"

    def _sync_setting_select(self) -> None:
        visible = self.page_fields
        entries = [(item.key, item.label, f"{item.kind} • now {_field_value(self.services, item.key) or 'default'}")
                   for item in visible]
        self.setting_select.options = options_for(entries)
        self.setting_select.placeholder = (
            f"Edit a setting ({len(self.fields)} in this group)" if entries else "Nothing here")
        self.setting_select.disabled = not entries

    def _sync_buttons(self) -> None:
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.pages - 1
        self.counter_button.label = f"{self.page + 1}/{self.pages}"
        self.counter_button.disabled = True

    # ── render ───────────────────────────────────────────────────────────────
    async def render(self) -> discord.Embed:
        group = next((item for item in GROUPS if item.key == self.group), GROUPS[0])
        owned = self.services.settings.overlay()
        changed = [key for key in owned if BY_KEY.get(key) and BY_KEY[key].group == self.group]
        body = (group.blurb or "Pick a setting below to change it.") + (
            "\n-# ● = overridden here • submit an empty field to reset it to .env/default"
            + (f" • {len(changed)} set in this group" if changed else ""))
        card = theme.embed(f"{group.emoji} {group.label}", body, "vault", theme=self.theme)
        for item in self.page_fields:
            value = _field_value(self.services, item.key)
            shown = value if value not in ("", None) else f"*default* `{item.default or 'empty'}`"
            if item.kind == "secret" and value:
                shown = "••••••••  *(set)*"
            if item.key in owned:
                shown += "  ●"
            theme.add_field(card, item.label, _short(shown, 180), True)
        return card

    async def refresh(self, interaction: Optional[discord.Interaction] = None) -> None:
        self._sync_group_select()
        self._sync_setting_select()
        self._sync_buttons()
        card = await self.render()
        if self.message is not None and card is not None:
            await safe_edit(self.message, embed=card, view=self)

    # ── controls ─────────────────────────────────────────────────────────────
    @discord.ui.select(placeholder="Setting group", min_values=1, max_values=1, row=0)
    async def group_select(self, interaction: discord.Interaction,
                           select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.group = select.values[0]
        self.page = 0
        await interaction.response.defer()
        await self.refresh()

    @discord.ui.select(placeholder="Edit a setting", min_values=1, max_values=1, row=1)
    async def setting_select(self, interaction: discord.Interaction,
                             select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        key = select.values[0]
        setting = BY_KEY.get(key)
        if setting is None:
            await deny(interaction, "That setting no longer exists — reload the panel.")
            return
        current = _field_value(self.services, key)
        if setting.is_secret and current:
            current = ""      # never pre-fill a secret into a modal
        await interaction.response.send_modal(SettingModal(self, setting, current))

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary, row=2)
    async def previous_button(self, interaction: discord.Interaction,
                              button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.page = max(0, self.page - 1)
        await interaction.response.defer()
        await self.refresh()

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.secondary, row=2, disabled=True)
    async def counter_button(self, interaction: discord.Interaction,
                             button: discord.ui.Button) -> None:  # pragma: no cover
        return

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary, row=2)
    async def next_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.page = min(self.pages - 1, self.page + 1)
        await interaction.response.defer()
        await self.refresh()

    @discord.ui.button(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=2)
    async def back_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        hub = AdminHubView(self.services, self.author_id)
        await respond(interaction, embed=await hub.render(), view=hub)
        await hub.start(interaction)
        with contextlib.suppress(Exception):
            await self.close(disable=False)


# ═════════════════════════════════════════════════════════════════════════════
# Nodes
# ═════════════════════════════════════════════════════════════════════════════


class NodeModal(discord.ui.Modal):
    """The five fields that define a node.  The rest live in :class:`NodeMoreModal`."""

    def __init__(self, view: "NodesAdminView", row: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(title="Edit node" if row else "Add a node", timeout=300)
        self.view = view
        self.row = row
        by_key = {item.key: item for item in NODE_FIELDS}

        def default(key: str, fallback: str = "") -> Optional[str]:
            if row is None:
                return str(by_key[key].default) or fallback or None
            value = row.get(key)
            if isinstance(value, (list, tuple)):
                value = "+".join(str(part) for part in value)
            return str(value) if value not in (None, "") else (fallback or None)

        self.name = discord.ui.TextInput(
            label="Name (letters, digits, - _ .)", default=default("name"),
            placeholder="node1", required=True, max_length=32)
        self.host = discord.ui.TextInput(
            label="Host / Tailscale IP", default=default("host"),
            placeholder="100.64.0.11 or node1.tailnet.ts.net", required=True, max_length=120)
        self.driver = discord.ui.TextInput(
            label="Driver: ssh | agent | mock", default=default("driver", "ssh"),
            placeholder="ssh", required=False, max_length=8)
        self.port = discord.ui.TextInput(
            label="Port (22 for ssh, 8787 for agent)", default=default("port", "22"),
            placeholder="22", required=False, max_length=5)
        self.types = discord.ui.TextInput(
            label="Server types: lxc, kvm or lxc+kvm", default=default("types", "lxc+kvm"),
            placeholder="lxc+kvm", required=False, max_length=16)
        for child in (self.name, self.host, self.driver, self.port, self.types):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        fields = {
            "name": str(self.name.value or "").strip(),
            "host": str(self.host.value or "").strip(),
            "driver": str(self.driver.value or "").strip() or "ssh",
            "port": str(self.port.value or "").strip(),
            "types": str(self.types.value or "").strip() or "lxc",
        }
        await defer(interaction, ephemeral=True)
        try:
            if self.row:
                self.view.services.settings.update_node(self.row["name"], fields,
                                                        actor=interaction.user)
                headline, detail = f"Node `{fields['name']}` updated", ""
            else:
                self.view.services.settings.add_node(fields, actor=interaction.user)
                headline = f"Node `{fields['name']}` added"
                detail = ("Use **More** for max servers, region, tags and the agent key."
                          if fields["driver"] != "agent" else
                          "Driver `agent` needs an API key — use **Key** to set it.")
        except SettingsError as exc:
            await _refused(interaction, exc, title="Node refused")
            return
        card = theme.success(headline,
                             detail or f"{fields['driver']} • {fields['host']} • {fields['types']}",
                             theme=self.view.theme)
        await respond(interaction, embed=card, ephemeral=True)
        self.view.selected = fields["name"]
        await self.view.refresh()


class NodeMoreModal(discord.ui.Modal):
    """Capacity, placement and tags — including the ``maintenance`` park tag."""

    def __init__(self, view: "NodesAdminView", row: Dict[str, Any]) -> None:
        super().__init__(title=util.truncate(f"Node • {row['name']}", 44), timeout=300)
        self.view = view
        self.row = row
        self.max_servers = discord.ui.TextInput(
            label="Max servers (0 = unlimited)", default=str(row.get("max_servers") or 0),
            placeholder="0", required=False, max_length=6)
        self.region = discord.ui.TextInput(
            label="Region", default=str(row.get("region") or "") or None,
            placeholder="eu-west", required=False, max_length=32)
        self.group = discord.ui.TextInput(
            label="Group (plans can be pinned to one)", default=str(row.get("group") or "default"),
            placeholder="default", required=False, max_length=32)
        self.tags = discord.ui.TextInput(
            label="Tags (comma separated)", default=", ".join(row.get("tags") or []) or None,
            placeholder="fast, gpu, maintenance", required=False, max_length=120)
        for child in (self.max_servers, self.region, self.group, self.tags):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        fields = {
            "name": self.row["name"],
            "host": self.row["host"],
            "max_servers": str(self.max_servers.value or "0").strip() or "0",
            "region": str(self.region.value or "").strip(),
            "group": str(self.group.value or "default").strip() or "default",
            "tags": str(self.tags.value or "").strip(),
        }
        await defer(interaction, ephemeral=True)
        try:
            self.view.services.settings.update_node(self.row["name"], fields,
                                                    actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Node refused")
            return
        parked = "maintenance" in [t.strip().lower()
                                   for t in str(self.tags.value or "").replace(";", ",").split(",")]
        await respond(interaction, embed=theme.success(
            f"Node `{self.row['name']}` updated",
            ("🔧 Parked: it keeps serving its servers but takes no new ones."
             if parked else "Back in the placement pool."),
            theme=self.view.theme), ephemeral=True)
        await self.view.refresh()


class NodeKeyModal(discord.ui.Modal):
    """Rotate (or clear) a node's agent API key."""

    def __init__(self, view: "NodesAdminView", row: Dict[str, Any]) -> None:
        super().__init__(title=util.truncate(f"API key • {row['name']}", 44), timeout=300)
        self.view = view
        self.row = row
        self.key = discord.ui.TextInput(
            label="New key (16+ chars, empty = clear)", required=False, max_length=128,
            placeholder="nb_…  (from `node_agent.py --print-key`)")
        self.add_item(self.key)
        self.note = discord.ui.TextInput(
            label="Why", default="The key is stored in the database next to the node and is "
                                 "never shown again. The agent must be started with the same "
                                 "value (--key or NODE_AGENT_KEY).",
            style=discord.TextStyle.paragraph, required=False, max_length=300)
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        key = str(self.key.value or "").strip()
        await defer(interaction, ephemeral=True)
        try:
            self.view.services.settings.set_node_api_key(self.row["name"], key,
                                                         actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Key refused")
            return
        await respond(interaction, embed=theme.success(
            "Key rotated" if key else "Key cleared",
            f"Node `{self.row['name']}`" + ("" if key else " — the agent driver will now refuse "
                                                           "to build this node."),
            theme=self.view.theme), ephemeral=True)
        await self.view.refresh()


class NodesAdminView(BaseView):
    """The cluster: add, inspect, park, probe and remove nodes."""

    def __init__(self, services: Any, author_id: int, *, timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        self.selected: str = ""
        self._sync()

    # ── state ────────────────────────────────────────────────────────────────
    def rows(self) -> List[Dict[str, Any]]:
        return self.services.settings.node_rows()

    def current(self) -> Optional[Dict[str, Any]]:
        rows = self.rows()
        for row in rows:
            if row["name"] == self.selected:
                return row
        return rows[0] if rows else None

    def _sync(self) -> None:
        rows = self.rows()
        if self.selected not in [row["name"] for row in rows]:
            self.selected = rows[0]["name"] if rows else ""
        entries = [(row["name"], f"{_status_icon(row)} {row['name']}",
                    f"{row['driver']} • {row['host']} • {row['types_label']}"
                    + (" • parked" if row["maintenance"] else "")) for row in rows]
        self.node_select.options = options_for(entries, default=self.selected or None)
        self.node_select.placeholder = f"Pick a node ({len(rows)} in the cluster)"
        self.node_select.disabled = not rows
        current = self.current()
        for button in (self.more_button, self.key_button, self.park_button,
                       self.check_button, self.delete_button):
            button.disabled = current is None
        if current is not None:
            self.park_button.label = "Unpark" if current["maintenance"] else "Park"
            self.park_button.emoji = "🛠️" if current["maintenance"] else "🅿️"

    # ── render ───────────────────────────────────────────────────────────────
    async def render(self) -> discord.Embed:
        rows = self.rows()
        totals = {
            "nodes": len(rows),
            "online": sum(1 for row in rows if row["status"] == "online"),
            "parked": sum(1 for row in rows if row["maintenance"]),
            "tailscale": sum(1 for row in rows if row["tailscale"]),
            "servers": sum(int(row.get("servers") or 0) for row in rows),
        }
        current = self.current()
        if current is None:
            card = theme.info(
                "🖥️ No nodes yet",
                "Add your first VPS with **Add node**. Use its **Tailscale IP** "
                "(`100.64.0.0/10`) or MagicDNS name as the host — the bot never needs a "
                "public IPv4.\n\n"
                "No hardware yet? Use driver `mock` to see the whole flow simulated.",
                theme=self.theme)
            return card
        body = (f"{current['driver']} driver • {current['types_label']} • "
                f"{current['address']}\n"
                f"-# cluster: {totals['online']}/{totals['nodes']} online • "
                f"{totals['parked']} parked • {totals['tailscale']} on tailscale • "
                f"{totals['servers']} server(s) hosted"
                + ("\n-# 🔧 parked: its servers keep running, new ones go elsewhere"
                   if current["maintenance"] else ""))
        card = theme.embed(f"🖥️ {current['name']} {_status_icon(current)}", body,
                           "node", theme=self.theme)
        theme.add_field(card, "Host", util.inline(current["host"]), True)
        theme.add_field(card, "Status",
                        f"{_status_icon(current)} {current['status']}"
                        + (f" • {current['latency_ms']} ms"
                           if current.get("latency_ms") is not None else ""), True)
        theme.add_field(card, "Servers",
                        f"{current['servers']} hosted"
                        + (f" / {current['max_servers']}" if current["max_servers"] else " / ∞"),
                        True)
        theme.add_field(card, "Group", util.inline(current["group"]), True)
        theme.add_field(card, "Region", util.inline(current["region"] or "—"), True)
        theme.add_field(card, "Tailscale", "✅ yes" if current["tailscale"] else "⚠️ no", True)
        theme.add_field(card, "Tags",
                        util.human_list([util.inline(tag) for tag in current["tags"]]), False)
        if current["driver"] == "agent":
            theme.add_field(card, "Agent",
                            (f"🔑 key set • [api]({current['agent_url']})"
                             if current["has_api_key"] else
                             "⛔ **no API key** — set one with **Key**"), False)
        return card

    async def refresh(self, interaction: Optional[discord.Interaction] = None) -> None:
        self._sync()
        card = await self.render()
        if self.message is not None and card is not None:
            await safe_edit(self.message, embed=card, view=self)

    # ── controls ─────────────────────────────────────────────────────────────
    @discord.ui.select(placeholder="Pick a node", min_values=1, max_values=1, row=0)
    async def node_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.selected = select.values[0]
        await interaction.response.defer()
        await self.refresh()

    @discord.ui.button(label="Add node", emoji="＋", style=discord.ButtonStyle.success, row=1)
    async def add_button(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(NodeModal(self))

    @discord.ui.button(label="Edit", emoji="✏️", style=discord.ButtonStyle.primary, row=1)
    async def edit_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a node first.")
            return
        await interaction.response.send_modal(NodeModal(self, current))

    @discord.ui.button(label="More", emoji="🎚️", style=discord.ButtonStyle.secondary, row=1)
    async def more_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a node first.")
            return
        await interaction.response.send_modal(NodeMoreModal(self, current))

    @discord.ui.button(label="Key", emoji="🔑", style=discord.ButtonStyle.secondary, row=1)
    async def key_button(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a node first.")
            return
        if current["driver"] != "agent":
            await deny(interaction,
                       f"`{current['name']}` uses the **{current['driver']}** driver, which needs "
                       f"no API key. Only `agent` nodes authenticate with one.",
                       title="Not an agent node")
            return
        await interaction.response.send_modal(NodeKeyModal(self, current))

    @discord.ui.button(label="Park", emoji="🅿️", style=discord.ButtonStyle.secondary, row=2)
    async def park_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a node first.")
            return
        tags = [tag for tag in current["tags"] if tag != "maintenance"]
        if not current["maintenance"]:
            tags.append("maintenance")
        await defer(interaction, ephemeral=True)
        try:
            self.services.settings.update_node(
                current["name"],
                {"name": current["name"], "host": current["host"], "tags": tags},
                actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Node refused")
            return
        parked = not current["maintenance"]
        await respond(interaction, embed=(theme.warning if parked else theme.success)(
            f"🔧 `{current['name']}` parked" if parked else f"▶️ `{current['name']}` back in service",
            "Its servers keep running; no new server is placed on it." if parked
            else "It can receive new servers again.",
            theme=self.theme), ephemeral=True)
        await self.refresh()

    @discord.ui.button(label="Check", emoji="🩺", style=discord.ButtonStyle.secondary, row=2)
    async def check_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a node first.")
            return
        await defer(interaction, ephemeral=True)
        result = await self.services.nodes.check(current["name"])
        status = str((result or {}).get(current["name"], "?"))
        card = (theme.success if status == "online" else theme.error)(
            f"🩺 `{current['name']}` → {status}",
            "Reachable." if status == "online"
            else "Not reachable. Check that the node is up, that Tailscale is connected on it, "
                 "and that the driver/port are right.",
            theme=self.theme)
        await respond(interaction, embed=card, ephemeral=True)
        await self.refresh()

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=2)
    async def delete_button(self, interaction: discord.Interaction,
                            button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a node first.")
            return
        servers = int(current.get("servers") or 0)
        card = theme.warning(
            f"🗑️ Delete `{current['name']}`?",
            (f"**{servers} server(s) live on it.** They become orphans: the bot stops tracking "
             f"their node and you must delete them by hand.\n\n"
             if servers else "It has no servers.\n\n")
            + "The node's stored API key is deleted too. This cannot be undone.",
            theme=self.theme)
        view = _ConfirmView(self, interaction.user.id, current["name"], card)
        await respond(interaction, embed=card, view=view, ephemeral=True)

    @discord.ui.button(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=2)
    async def back_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        hub = AdminHubView(self.services, self.author_id)
        await respond(interaction, embed=await hub.render(), view=hub)
        await hub.start(interaction)
        with contextlib.suppress(Exception):
            await self.close(disable=False)


class _ConfirmView(BaseView):
    """A two-button confirmation bound to a parent admin panel."""

    def __init__(self, parent: BaseView, author_id: int, target: str,
                 card: discord.Embed) -> None:
        super().__init__(parent.services, author_id, timeout=180)
        self.parent = parent
        self.target = target
        self.card = card

    @discord.ui.button(label="Yes, delete", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def yes_button(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        try:
            self.services.settings.remove_node(self.target, actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Delete refused")
            return
        await respond(interaction, embed=theme.success(
            f"Node `{self.target}` deleted",
            "The cluster re-planned around it immediately.", theme=self.parent.theme),
            ephemeral=True)
        await self.close(disable=True)
        await self.parent.refresh()

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def no_button(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await self.close(note="Cancelled — the node is untouched.")


def _status_icon(row: Dict[str, Any]) -> str:
    if row.get("maintenance"):
        return "🔧"
    return {"online": "🟢", "degraded": "🟠", "offline": "🔴"}.get(
        str(row.get("status", "")), "⚪")


# ═════════════════════════════════════════════════════════════════════════════
# Plans
# ═════════════════════════════════════════════════════════════════════════════


def _plan_values(row: Dict[str, Any]) -> Dict[str, Any]:
    """Every field of a plan row, ready to merge a partial modal edit into."""
    return {
        "name": row.get("name", ""),
        "cost": row.get("cost", 0),
        "price": row.get("price", 0),
        "max_servers": row.get("max_servers", 1),
        "ram_mb": row.get("ram_mb", 1024),
        "vcpu": row.get("vcpu", 1),
        "disk_gb": row.get("disk_gb", 10),
        "ports": row.get("ports", 2),
        "lifetime_days": row.get("lifetime_days", 30),
        "allow_ssh": row.get("allow_ssh", 22),
        "extras": " ".join(row.get("extras") or []),
        "node_group": row.get("node_group", "default"),
        "allowed_types": "+".join(row.get("allowed_types") or ["lxc"]),
    }


class PlanSpecsModal(discord.ui.Modal):
    """What the server *is*: name and hardware."""

    def __init__(self, view: "PlansAdminView", row: Optional[Dict[str, Any]]) -> None:
        super().__init__(title="Plan • specs", timeout=300)
        self.view = view
        self.row = row
        values = _plan_values(row) if row else {}
        self.name = discord.ui.TextInput(
            label="Plan name (unique in this mode)", default=str(values.get("name") or "") or None,
            placeholder="Gold", required=True, max_length=32)
        self.ram = discord.ui.TextInput(
            label="RAM in MB", default=str(values.get("ram_mb", 1024)),
            placeholder="4096", required=False, max_length=8)
        self.vcpu = discord.ui.TextInput(
            label="vCPU", default=str(values.get("vcpu", 1)), placeholder="2",
            required=False, max_length=4)
        self.disk = discord.ui.TextInput(
            label="Disk in GB", default=str(values.get("disk_gb", 10)), placeholder="40",
            required=False, max_length=7)
        self.ports = discord.ui.TextInput(
            label="Port forwards", default=str(values.get("ports", 2)), placeholder="3",
            required=False, max_length=4)
        for child in (self.name, self.ram, self.vcpu, self.disk, self.ports):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        await self.view.submit_plan(interaction, {
            "name": str(self.name.value or "").strip(),
            "ram_mb": str(self.ram.value or "").strip(),
            "vcpu": str(self.vcpu.value or "").strip(),
            "disk_gb": str(self.disk.value or "").strip(),
            "ports": str(self.ports.value or "").strip(),
        }, label="specs", row=self.row)


class PlanTermsModal(discord.ui.Modal):
    """What it *costs* and for how long."""

    def __init__(self, view: "PlansAdminView", row: Optional[Dict[str, Any]]) -> None:
        paid = view.mode is HostingMode.PAID
        super().__init__(title="Plan • terms", timeout=300)
        self.view = view
        self.row = row
        values = _plan_values(row) if row else {}
        self.name = discord.ui.TextInput(
            label="Plan name", default=str(values.get("name") or "") or None,
            placeholder="Gold", required=True, max_length=32)
        self.cost = discord.ui.TextInput(
            label=(f"Price per period ({view.services.config.currency})" if paid
                   else "Invites required"),
            default=str(values.get("price" if paid else "cost", 0)),
            placeholder="7.99" if paid else "6", required=False, max_length=10)
        self.servers = discord.ui.TextInput(
            label="Servers allowed", default=str(values.get("max_servers", 1)),
            placeholder="2", required=False, max_length=4)
        self.days = discord.ui.TextInput(
            label="Lifetime in days (0 = never expires)",
            default=str(values.get("lifetime_days", 30)), placeholder="45",
            required=False, max_length=5)
        self.ssh = discord.ui.TextInput(
            label="SSH port (0 or 1 = no SSH)", default=str(values.get("allow_ssh", 22)),
            placeholder="22", required=False, max_length=5)
        for child in (self.name, self.cost, self.servers, self.days, self.ssh):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        paid = self.view.mode is HostingMode.PAID
        cost = str(self.cost.value or "").strip()
        await self.view.submit_plan(interaction, {
            "name": str(self.name.value or "").strip(),
            ("price" if paid else "cost"): cost,
            "max_servers": str(self.servers.value or "").strip(),
            "lifetime_days": str(self.days.value or "").strip(),
            "allow_ssh": str(self.ssh.value or "").strip(),
        }, label="terms", row=self.row)


class PlanPlaceModal(discord.ui.Modal):
    """Feature flags and where the plan may land."""

    FLAGS = ("priority_support ipv6 backups snapshots ssh_keys web_console live_graphs "
             "custom_hostname nested_virt suspend_instead_of_delete port_range bulk_actions "
             "resize migrate")

    def __init__(self, view: "PlansAdminView", row: Optional[Dict[str, Any]]) -> None:
        super().__init__(title="Plan • features", timeout=300)
        self.view = view
        self.row = row
        values = _plan_values(row) if row else {}
        self.name = discord.ui.TextInput(
            label="Plan name", default=str(values.get("name") or "") or None,
            placeholder="Gold", required=True, max_length=32)
        self.extras = discord.ui.TextInput(
            label="Feature flags (space separated)", style=discord.TextStyle.paragraph,
            default=str(values.get("extras") or "") or None,
            placeholder="web_console live_graphs snapshots", required=False, max_length=400)
        self.group = discord.ui.TextInput(
            label="Node group", default=str(values.get("node_group", "default")),
            placeholder="default", required=False, max_length=32)
        self.types = discord.ui.TextInput(
            label="Server types: lxc, kvm or lxc+kvm",
            default=str(values.get("allowed_types", "lxc")), placeholder="lxc+kvm",
            required=False, max_length=16)
        self.hint = discord.ui.TextInput(
            label="Available flags", default=util.truncate(self.FLAGS, 300),
            style=discord.TextStyle.paragraph, required=False, max_length=400)
        for child in (self.name, self.extras, self.group, self.types, self.hint):
            self.add_item(child)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.on_ok(interaction)

    async def on_ok(self, interaction: discord.Interaction) -> None:
        unknown = [flag for flag in str(self.extras.value or "").split()
                   if flag.lower() not in self.FLAGS.split()]
        if unknown:
            await deny(interaction,
                       "Unknown feature flag(s): " + util.human_list([util.inline(f) for f in unknown])
                       + "\n\nAvailable: `" + util.truncate(self.FLAGS, 900) + "`",
                       title="Flag not recognised")
            return
        await self.view.submit_plan(interaction, {
            "name": str(self.name.value or "").strip(),
            "extras": " ".join(str(self.extras.value or "").split()),
            "node_group": str(self.group.value or "").strip() or "default",
            "allowed_types": str(self.types.value or "").strip() or "lxc",
        }, label="features", row=self.row)


class PlansAdminView(BaseView):
    """The plan list of one mode: add, edit, reorder, seed and delete."""

    def __init__(self, services: Any, author_id: int, *, mode: Optional[str] = None,
                 timeout: int = 600) -> None:
        super().__init__(services, author_id, timeout=timeout)
        wanted = mode or services.config.mode.value
        self.mode = HostingMode(wanted) if wanted in ("free", "invite", "paid") \
            else services.config.mode
        self.selected: str = ""
        self._sync()

    # ── state ────────────────────────────────────────────────────────────────
    def rows(self) -> List[Dict[str, Any]]:
        return self.services.settings.plan_rows(self.mode)

    def current(self) -> Optional[Dict[str, Any]]:
        rows = self.rows()
        for row in rows:
            if row["key"] == self.selected or row["name"].lower() == self.selected:
                return row
        return rows[0] if rows else None

    def _sync(self) -> None:
        rows = self.rows()
        keys = [row["key"] for row in rows]
        if self.selected not in keys:
            self.selected = keys[0] if keys else ""
        entries = [(row["key"], f"{row['index']}. {row['name']}",
                    f"{row['specs']}" + (f" • {row['cost']} invites"
                                         if self.mode is HostingMode.INVITE else
                                         f" • {row['price']:.2f} {row['currency']}"
                                         if self.mode is HostingMode.PAID else ""))
                   for row in rows]
        self.plan_select.options = options_for(entries, default=self.selected or None)
        self.plan_select.placeholder = (f"{self.mode.emoji} {self.mode.label} • "
                                        f"{len(rows)} plan(s)")
        self.plan_select.disabled = not rows
        current = self.current()
        for button in (self.specs_button, self.terms_button, self.features_button,
                       self.up_button, self.down_button, self.delete_button):
            button.disabled = current is None
        self.up_button.disabled = self.up_button.disabled or not rows \
            or rows[0]["key"] == self.selected
        self.down_button.disabled = self.down_button.disabled or not rows \
            or rows[-1]["key"] == self.selected
        self.mode_select.options = options_for(MODE_CHOICES, default=self.mode.value)
        self.mode_select.placeholder = f"Editing: {self.mode.label}"

    # ── render ───────────────────────────────────────────────────────────────
    async def render(self) -> discord.Embed:
        rows = self.rows()
        if self.mode is HostingMode.FREE:
            card = theme.info(
                "🆓 Free mode has no plan list",
                "Every member gets the same limits. Edit them with **Settings** → "
                "*Free limits* and *Lifetime & renewals*.\n\n"
                "Switch to invite or paid mode with the dropdown to manage their plan lists "
                "(each mode keeps its own, whether or not it is active).",
                theme=self.theme)
            return card
        current = self.current()
        if current is None:
            card = theme.warning(
                f"{self.mode.emoji} No {self.mode.value} plans yet",
                f"{self.mode.label} cannot run without at least one plan. Press **Seed "
                f"defaults** for a ready-made list, or **Add** to write your own.",
                theme=self.theme)
            return card
        paid = self.mode is HostingMode.PAID
        active = self.mode is self.config.mode
        body = current["specs"] + "\n-# " + (
            f"**{current['index']} of {len(rows)}** • this list is live: members see it in "
            f"`{self.config.prefix}plans`" if active else
            f"**{current['index']} of {len(rows)}** • not the active mode — editing it changes "
            f"what members see after a switch")
        card = theme.embed(f"{self.mode.emoji} {current['name']}", body, "vault",
                           theme=self.theme)
        theme.add_field(card, "Cost" if not paid else "Price",
                        (f"{current['cost']} invite(s)" if not paid
                         else f"{current['price']:.2f} {current['currency']} / "
                              f"{current['period_days']}d"), True)
        theme.add_field(card, "Servers", str(current["max_servers"]), True)
        theme.add_field(card, "Lifetime",
                        f"{current['lifetime_days']}d" if current["lifetime_days"] else "never",
                        True)
        theme.add_field(card, "RAM", f"{current['ram_gb']} GB", True)
        theme.add_field(card, "vCPU", str(current["vcpu"]), True)
        theme.add_field(card, "Disk", f"{current['disk_gb']} GB", True)
        theme.add_field(card, "Ports", str(current["ports"]), True)
        theme.add_field(card, "SSH",
                        f"port {current['allow_ssh']}" if int(current["allow_ssh"]) > 1
                        else "disabled", True)
        theme.add_field(card, "Placement",
                        f"group `{current['node_group']}` • "
                        f"{'+'.join(current['allowed_types'])}", True)
        flags = current.get("extras") or []
        theme.add_field(card, f"Features ({len(flags)})",
                        util.human_list([util.inline(flag) for flag in flags], limit=6)
                        if flags else "none — basic tier", False)
        return card

    async def refresh(self, interaction: Optional[discord.Interaction] = None) -> None:
        self._sync()
        card = await self.render()
        if self.message is not None and card is not None:
            await safe_edit(self.message, embed=card, view=self)

    # ── shared submit path ───────────────────────────────────────────────────
    async def submit_plan(self, interaction: discord.Interaction,
                          changes: Dict[str, Any], *, label: str,
                          row: Optional[Dict[str, Any]] = None) -> None:
        """Merge a partial modal edit into the full record and save it.

        ``row`` is the plan the modal was opened for, and ``None`` means *create a
        new plan*.  It is passed in rather than re-read from :meth:`current`
        because ``current()`` falls back to the first plan when nothing is
        selected — deriving the base here would turn "add a plan" into "overwrite
        plan #1", silently.
        """
        current = row
        fields = _plan_values(current) if current else {}
        for key, value in changes.items():
            if value is None:
                continue
            text = str(value).strip()
            if text == "":
                continue          # an empty input means "leave this field alone"
            fields[key] = text
        await defer(interaction, ephemeral=True)
        try:
            self.services.settings.save_plan(fields, mode=self.mode,
                                             index=int(current["index"]) if current else 0,
                                             actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Plan refused")
            return
        name = str(changes.get("name") or (current or {}).get("name") or "plan")
        match = next((item for item in self.rows()
                      if item["name"].lower() == name.lower()), None)
        if match is not None:
            self.selected = match["key"]
        await respond(interaction, embed=theme.success(
            f"📦 {name} {'added' if current is None else 'saved'}",
            (f"plan #{match['index']} • " if match else "")
            + f"{label} updated • applied live",
            theme=self.theme), ephemeral=True)
        await self.refresh()

    # ── controls ─────────────────────────────────────────────────────────────
    @discord.ui.select(placeholder="Which mode's list?", min_values=1, max_values=1, row=0)
    async def mode_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.mode = HostingMode(select.values[0])
        self.selected = ""
        await interaction.response.defer()
        await self.refresh()

    @discord.ui.select(placeholder="Pick a plan", min_values=1, max_values=1, row=1)
    async def plan_select(self, interaction: discord.Interaction,
                          select: discord.ui.Select) -> None:
        if not await self.guard_interaction(interaction):
            return
        self.selected = select.values[0]
        await interaction.response.defer()
        await self.refresh()

    @discord.ui.button(label="Specs", emoji="🧮", style=discord.ButtonStyle.primary, row=2)
    async def specs_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(PlanSpecsModal(self, self.current()))

    @discord.ui.button(label="Terms", emoji="🎟️", style=discord.ButtonStyle.primary, row=2)
    async def terms_button(self, interaction: discord.Interaction,
                           button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        if self.mode is HostingMode.FREE:
            await deny(interaction, "The free mode has no plans to price.")
            return
        await interaction.response.send_modal(PlanTermsModal(self, self.current()))

    @discord.ui.button(label="Features", emoji="✨", style=discord.ButtonStyle.primary, row=2)
    async def features_button(self, interaction: discord.Interaction,
                              button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(PlanPlaceModal(self, self.current()))

    @discord.ui.button(label="↑", style=discord.ButtonStyle.secondary, row=3)
    async def up_button(self, interaction: discord.Interaction,
                        button: discord.ui.Button) -> None:
        await self._move(interaction, "up")

    @discord.ui.button(label="↓", style=discord.ButtonStyle.secondary, row=3)
    async def down_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        await self._move(interaction, "down")

    async def _move(self, interaction: discord.Interaction, direction: str) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a plan first.")
            return
        await defer(interaction, ephemeral=False)
        try:
            self.services.settings.move_plan(current["key"], direction, mode=self.mode,
                                             actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Cannot reorder")
            return
        await self.refresh()

    @discord.ui.button(label="New plan", emoji="＋", style=discord.ButtonStyle.success, row=3)
    async def new_button(self, interaction: discord.Interaction,
                         button: discord.ui.Button) -> None:
        """Create a plan.  The modal opens with no base record, so nothing is
        overwritten — an empty name is refused rather than saved."""
        if not await self.guard_interaction(interaction):
            return
        await interaction.response.send_modal(PlanSpecsModal(self, None))

    @discord.ui.button(label="Seed defaults", emoji="🌱", style=discord.ButtonStyle.secondary,
                       row=3)
    async def seed_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        await defer(interaction, ephemeral=True)
        try:
            self.services.settings.seed_plans(self.mode, actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Nothing seeded")
            return
        await respond(interaction, embed=theme.success(
            f"🌱 {self.mode.label} seeded",
            f"{len(self.rows())} plan(s) — rename and resize them to taste.",
            theme=self.theme), ephemeral=True)
        await self.refresh()

    @discord.ui.button(label="Delete", emoji="🗑️", style=discord.ButtonStyle.danger, row=3)
    async def delete_button(self, interaction: discord.Interaction,
                            button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        current = self.current()
        if current is None:
            await deny(interaction, "Pick a plan first.")
            return
        await defer(interaction, ephemeral=True)
        try:
            self.services.settings.remove_plan(current["key"], mode=self.mode,
                                               actor=interaction.user)
        except SettingsError as exc:
            await _refused(interaction, exc, title="Delete refused")
            return
        left = len(self.rows())
        await respond(interaction, embed=(theme.warning if left else theme.error)(
            f"🗑️ {current['name']} deleted",
            f"{left} plan(s) left." if left else
            "That was the last one — this mode cannot run without a plan. Seed the defaults "
            "or add one.", theme=self.theme), ephemeral=True)
        self.selected = ""
        await self.refresh()

    @discord.ui.button(label="Back", emoji="⬅️", style=discord.ButtonStyle.secondary, row=4)
    async def back_button(self, interaction: discord.Interaction,
                          button: discord.ui.Button) -> None:
        if not await self.guard_interaction(interaction):
            return
        hub = AdminHubView(self.services, self.author_id)
        await respond(interaction, embed=await hub.render(), view=hub)
        await hub.start(interaction)
        with contextlib.suppress(Exception):
            await self.close(disable=False)


# ═════════════════════════════════════════════════════════════════════════════
# Audit
# ═════════════════════════════════════════════════════════════════════════════


class AuditAdminView(Paginator):
    """The audit log, newest first, eight entries a page."""

    PER_PAGE = 8

    def __init__(self, services: Any, author_id: int, *, action: str = "",
                 timeout: int = 600) -> None:
        self.action = action
        entries = self._fetch(services, action)
        super().__init__(services, author_id,
                         title=f"📜 Audit log{f' • {action}' if action else ''}",
                         items=entries, renderer=self._page, per_page=self.PER_PAGE,
                         timeout=timeout)

    @staticmethod
    def _fetch(services: Any, action: str) -> List[Dict[str, Any]]:
        with contextlib.suppress(Exception):
            return list(services.audit.entries(limit=200, action=action or None) or [])
        return []

    def _page(self, rows: Sequence[Any], page: int, pages: int) -> discord.Embed:
        card = theme.embed(
            f"📜 Audit log{f' • {self.action}' if self.action else ''}",
            f"Page {page}/{pages} • newest first • every dashboard change is recorded with "
            f"who made it.",
            "info", theme=self.theme,
        )
        lines: List[str] = []
        for row in rows:
            mark = "✅" if int(row.get("success", 1) or 0) else "⛔"
            who = util.truncate(str(row.get("actor") or "—"), 24)
            target = f" `{row['target']}`" if row.get("target") else ""
            detail = util.truncate(str(row.get("detail") or ""), 90)
            lines.append(f"{mark} `{util.truncate(str(row.get('ts') or ''), 19)}` "
                         f"**{row.get('action', '?')}**{target}\n"
                         f"　↳ {who} — {detail or '—'}")
        theme.add_field(card, "Entries", "\n".join(lines) or "Nothing recorded yet.", False)
        return card

    async def render(self) -> Optional[discord.Embed]:
        return self.current
