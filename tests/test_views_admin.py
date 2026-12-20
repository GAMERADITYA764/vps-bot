"""
Admin panels in Discord
=======================

``/admin`` in a browser and ``!adminsettings`` on a phone have to be the same
tool, not two implementations that drift.  These tests drive the Discord views
through the same :class:`~app.settings.SettingsService` the web routes use and
assert the parts that are specific to Discord:

* a panel renders as an embed a member can actually read;
* a modal writes through to the running config, and a refusal becomes an
  ephemeral error rather than an exception in the log;
* clearing a modal input **resets** the setting instead of storing an empty one;
* panels are author-locked and staff-checked, so a stranger clicking a stale
  button gets a refusal and nothing changes;
* the shapes Discord imposes — five inputs per modal, twenty-five options per
  select — are respected, because violating them is a runtime error at send time.

Interactions are faked at the boundary the views actually use: ``response``,
``followup``, ``original_response`` and ``user``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import discord
import pytest

from app.settings import (
    BY_KEY,
    CATALOGUE,
    SettingsError,
)
from app.views.admin import (
    AdminHubView,
    AuditAdminView,
    NodeKeyModal,
    NodeModal,
    NodeMoreModal,
    NodesAdminView,
    PlanPlaceModal,
    PlanSpecsModal,
    PlanTermsModal,
    PlansAdminView,
    SettingModal,
    SettingsView,
)
from conftest import MEMBER_ID, OWNER_ID, STAFF_ROLE_ID, FakeUser

#: The shared test template's admin secret (conftest.ENV_TEMPLATE).
ADMIN_SECRET_FROM_CONFIG = "test-admin-secret-value"

#: Discord's hard limits — a violation is an error when the message is sent.
MAX_MODAL_INPUTS = 5
MAX_SELECT_OPTIONS = 25


# ══════════════════════════════════════════════════════════════════════════════
# Fakes
# ══════════════════════════════════════════════════════════════════════════════


class FakeMessage:
    """Records the edits a panel makes to its own message."""

    def __init__(self) -> None:
        self.edits: List[Dict[str, Any]] = []
        self.deleted = False

    async def edit(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)

    async def delete(self) -> None:
        self.deleted = True


class FakeResponse:
    def __init__(self, owner: "FakeInteraction") -> None:
        self.owner = owner
        self.deferred = False
        self.messages: List[Dict[str, Any]] = []
        self.modals: List[Any] = []
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self.deferred = True
        self._done = True
        self.owner.deferred_ephemeral = ephemeral

    async def send_message(self, *, content: Optional[str] = None,
                           embed: Optional[discord.Embed] = None,
                           view: Optional[discord.ui.View] = None,
                           ephemeral: bool = False, **_: Any) -> None:
        self._done = True
        self.messages.append({"content": content, "embed": embed, "view": view,
                              "ephemeral": ephemeral})

    async def send_modal(self, modal: Any) -> None:
        self._done = True
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []

    async def send(self, *, content: Optional[str] = None,
                   embed: Optional[discord.Embed] = None,
                   view: Optional[discord.ui.View] = None,
                   ephemeral: bool = False, **_: Any) -> FakeMessage:
        self.messages.append({"content": content, "embed": embed, "view": view,
                              "ephemeral": ephemeral})
        return FakeMessage()


class FakeInteraction:
    """The slice of ``discord.Interaction`` the panels touch."""

    def __init__(self, user: Optional[FakeUser] = None) -> None:
        self.user = user or FakeUser(OWNER_ID, "Owner")
        self.guild = SimpleNamespace(id=1, name="Test Guild")
        self.channel = SimpleNamespace(id=2, name="admin")
        self.client = SimpleNamespace(user=SimpleNamespace(id=999, mention="<@999>"))
        self.data: Dict[str, Any] = {}
        self.response = FakeResponse(self)
        self.followup = FakeFollowup()
        self.message = FakeMessage()
        self.deferred_ephemeral = False

    async def original_response(self) -> FakeMessage:
        return self.message

    # ── what a test wants to know ───────────────────────────────────────────
    def every_message(self) -> List[Dict[str, Any]]:
        return self.response.messages + self.followup.messages

    def last_embed(self) -> Optional[discord.Embed]:
        sent = self.every_message()
        return sent[-1]["embed"] if sent else None

    def said(self, *needles: str) -> bool:
        """Did any reply mention all of these strings (case-insensitively)?"""
        for entry in self.every_message():
            embed = entry["embed"]
            text = " ".join(filter(None, [
                entry.get("content") or "",
                getattr(embed, "title", "") or "",
                getattr(embed, "description", "") or "",
                " ".join(getattr(field, "value", "") for field in
                         getattr(embed, "fields", []) or []),
            ])).lower()
            if all(needle.lower() in text for needle in needles):
                return True
        return False


def fake_select(value: str) -> SimpleNamespace:
    """A select whose user chose ``value`` (callbacks read ``select.values[0]``)."""
    return SimpleNamespace(values=[value])


async def press(item: Any, interaction: FakeInteraction,
                value: Optional[str] = None) -> None:
    """Invoke a decorated view callback the way Discord's dispatcher does.

    ``@discord.ui.select`` wraps the method in an ``_ItemCallback`` that supplies
    the view and the item, so going through it keeps the test honest about the
    real call path — including the guard every callback starts with.
    """
    wrapper = item.callback
    select = fake_select(value) if value is not None else wrapper.item
    await wrapper.callback(wrapper.parent, interaction, select)


def set_inputs(modal: Any, **values: str) -> None:
    """Fill a modal's text inputs the way Discord does before ``on_submit``."""
    for name, value in values.items():
        item = getattr(modal, name)
        item._value = value


# ══════════════════════════════════════════════════════════════════════════════
# The hub
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_hub_renders_the_state_of_the_hosting(free_services):
    view = AdminHubView(free_services, OWNER_ID)
    card = await view.render()
    assert card is not None
    assert "TestCloud" in card.title
    text = " ".join([card.description or ""] +
                    [f"{field.name} {field.value}" for field in card.fields])
    for needle in ("Mode", "Nodes", "Servers", "Plans", "Prefix"):
        assert needle in text, f"the hub should summarise {needle}"


async def test_the_hub_points_at_the_web_dashboard(free_services):
    """The two front doors point at each other, and say when one is disabled."""
    from app.webconsole import WebConsole

    console = WebConsole(free_services, free_services.config)
    console.build_app()            # where the bot creates console.admin
    free_services.web_console = console
    view = AdminHubView(free_services, OWNER_ID)
    card = await view.render()
    text = " ".join(f"{field.name} {field.value}" for field in card.fields)
    assert "/admin" in text, "the panel links to the browser dashboard"


async def test_the_hub_says_when_the_web_dashboard_is_unavailable(free_services):
    """No ``ADMIN_SECRET`` is a configuration fact the operator should be told."""
    from app.webconsole import WebConsole

    free_services.config.admin_secret = ""
    console = WebConsole(free_services, free_services.config)
    console.build_app()
    free_services.web_console = console
    card = await AdminHubView(free_services, OWNER_ID).render()
    text = " ".join(f"{field.name} {field.value}" for field in card.fields)
    assert "ADMIN_SECRET" in text
    free_services.config.admin_secret = ADMIN_SECRET_FROM_CONFIG


async def test_the_hub_offers_exactly_the_three_modes(free_services):
    view = AdminHubView(free_services, OWNER_ID)
    options = [option.value for option in view.mode_select.options]
    assert options == ["free", "invite", "paid"]
    assert len(options) <= MAX_SELECT_OPTIONS


async def test_choosing_a_mode_in_discord_switches_it_live(free_services):
    """The phone path and the browser path make the identical change."""
    view = AdminHubView(free_services, OWNER_ID)
    interaction = FakeInteraction()
    await press(view.mode_select, interaction, "paid")
    assert free_services.config.mode.value == "paid"
    assert interaction.said("paid"), "the panel confirms the new mode"
    names = [plan.name for plan in free_services.config.paid_plans]
    assert names and names[0] == "Starter", "paid mode needs its plan list"


async def test_an_invalid_mode_choice_is_refused_in_channel(free_services):
    view = AdminHubView(free_services, OWNER_ID)
    interaction = FakeInteraction()
    view.services.settings.set_mode = lambda *a, **k: (_ for _ in ()).throw(
        SettingsError("Operating mode must be one of: free, invite, paid"))
    await press(view.mode_select, interaction, "nope")
    assert interaction.said("must be one of")
    assert all(entry["ephemeral"] for entry in interaction.every_message())


# ══════════════════════════════════════════════════════════════════════════════
# Permissions
# ══════════════════════════════════════════════════════════════════════════════


async def test_a_panel_is_locked_to_the_person_who_opened_it(free_services):
    view = AdminHubView(free_services, OWNER_ID)
    assert view.lock_to_author is True
    stranger = FakeInteraction(FakeUser(MEMBER_ID, "Stranger"))
    await press(view.mode_select, stranger, "paid")
    assert free_services.config.mode.value == "free", "the stranger changed nothing"
    assert stranger.said("somebody else") or stranger.said("not your panel")


async def test_staff_may_use_a_panel_the_owner_opened(free_services):
    """Staff share the panel — the owner is not the only one who can administer."""
    view = AdminHubView(free_services, OWNER_ID)
    staff = FakeUser(STAFF_ROLE_ID, "Staff")
    staff.roles = [SimpleNamespace(id=free_services.config.staff_role_id)]
    await press(view.mode_select, FakeInteraction(staff), "invite")
    assert free_services.config.mode.value == "invite"


# ══════════════════════════════════════════════════════════════════════════════
# The settings panel
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_settings_panel_lists_a_group_at_a_time(free_services):
    view = SettingsView(free_services, OWNER_ID)
    card = await view.render()
    assert card is not None
    # One page holds a bounded number of fields, or the embed would not fit.
    assert len(card.fields) <= 12 + 2
    assert view.group


async def test_every_group_can_be_selected_and_rendered(free_services):
    """A group the panel cannot render is a dead entry in its dropdown."""
    view = SettingsView(free_services, OWNER_ID)
    for group in [option.value for option in view.group_select.options]:
        if not group or group.startswith("__"):
            continue
        view.group = group
        view.page = 0
        card = await view.render()
        assert card is not None, f"{group} rendered nothing"


async def test_the_group_dropdown_fits_discords_option_limit(free_services):
    view = SettingsView(free_services, OWNER_ID)
    assert len(view.group_select.options) <= MAX_SELECT_OPTIONS
    assert len(view.setting_select.options) <= MAX_SELECT_OPTIONS


async def test_paging_walks_a_long_group(free_services):
    """The branding group has more fields than one embed page holds."""
    view = SettingsView(free_services, OWNER_ID)
    view.group = "branding"
    view.page = 0
    first = await view.render()
    interaction = FakeInteraction()
    await press(view.next_button, interaction)
    second = await view.render()
    assert first is not None and second is not None
    assert view.page >= 1 or len(view.group_select.options) == 0


async def test_choosing_a_setting_opens_a_modal_for_it(free_services):
    view = SettingsView(free_services, OWNER_ID)
    interaction = FakeInteraction()
    await press(view.setting_select, interaction, "FREE_RAM")
    assert interaction.response.modals, "a setting is edited in a modal"
    modal = interaction.response.modals[0]
    assert isinstance(modal, SettingModal)
    assert modal.setting.key == "FREE_RAM"


async def test_a_secret_setting_is_never_pre_filled(free_services):
    """The modal shows that a value exists, not the value itself."""
    view = SettingsView(free_services, OWNER_ID)
    secret = next((item for item in CATALOGUE if item.is_secret), None)
    if secret is None:
        pytest.skip("no secret field in the catalogue — machine-owned secrets stay in .env")
    interaction = FakeInteraction()
    await press(view.setting_select, interaction, secret.key)
    modal = interaction.response.modals[0]
    assert modal.value_input.value in ("", None)


# ══════════════════════════════════════════════════════════════════════════════
# The setting modal
# ══════════════════════════════════════════════════════════════════════════════


def modal_for(free_services, key: str, current: str = "") -> SettingModal:
    view = SettingsView(free_services, OWNER_ID)
    return SettingModal(view, BY_KEY[key], current)


async def test_a_modal_write_reaches_the_running_config(free_services):
    modal = modal_for(free_services, "HOSTING_NAME", "TestCloud")
    interaction = FakeInteraction()
    set_inputs(modal, value_input="DiscordCloud")
    await modal.on_submit(interaction)
    assert free_services.config.branding.name == "DiscordCloud"
    assert interaction.said("DiscordCloud"), "the confirmation names the new value"
    assert all(entry["ephemeral"] for entry in interaction.every_message())


async def test_an_empty_modal_resets_rather_than_stores_nothing(free_services):
    """Clearing the field means 'go back to .env', not 'set it to empty'."""
    free_services.settings.set("HOSTING_NAME", "Temporary", actor="test")
    assert free_services.config.branding.name == "Temporary"

    modal = modal_for(free_services, "HOSTING_NAME", "Temporary")
    interaction = FakeInteraction()
    set_inputs(modal, value_input="")
    await modal.on_submit(interaction)
    assert free_services.config.branding.name == "TestCloud"
    assert interaction.said("reset")
    assert not free_services.settings.is_changed("HOSTING_NAME")


async def test_a_refused_value_is_reported_and_changes_nothing(free_services):
    modal = modal_for(free_services, "FREE_VCPU", "2")
    interaction = FakeInteraction()
    set_inputs(modal, value_input="seventeen")
    await modal.on_submit(interaction)
    assert free_services.config.limits.vcpu == 2
    assert interaction.said("refused") or interaction.said("number")


async def test_the_modal_label_carries_the_key_and_its_unit(free_services):
    """An administrator types into a field labelled with the real ``.env`` key."""
    modal = modal_for(free_services, "FREE_DISK", "50")
    label = str(modal.value_input.to_component_dict().get("label", ""))
    assert "FREE_DISK" in label
    assert "GB" in label


async def test_a_size_can_be_typed_with_its_unit_in_discord_too(free_services):
    """Both doors accept ``50GB``; only one accepting it would be a trap."""
    modal = modal_for(free_services, "FREE_DISK", "50")
    interaction = FakeInteraction()
    set_inputs(modal, value_input="80GB")
    await modal.on_submit(interaction)
    assert free_services.config.limits.disk_gb == 80


async def test_no_modal_exceeds_discords_five_input_limit(free_services, invite_services):
    """Discord rejects an over-long modal *when it is sent*, not when it is built.

    That makes it an untestable-at-runtime failure in production, so every modal
    the panels can open is built here and counted.  It is also why a node and a
    plan are edited through several small modals instead of one big form.
    """
    settings_view = SettingsView(free_services, OWNER_ID)
    nodes_view = NodesAdminView(free_services, OWNER_ID)
    plans_view = PlansAdminView(invite_services, OWNER_ID)
    node_row = free_services.settings.node_rows()[0]
    plan_row = invite_services.settings.plan_rows("invite")[0]

    modals: List[Any] = [SettingModal(settings_view, setting, "") for setting in CATALOGUE]
    modals += [
        NodeModal(nodes_view), NodeModal(nodes_view, node_row),
        NodeMoreModal(nodes_view, node_row), NodeKeyModal(nodes_view, node_row),
        PlanSpecsModal(plans_view, None), PlanSpecsModal(plans_view, plan_row),
        PlanTermsModal(plans_view, None), PlanTermsModal(plans_view, plan_row),
        PlanPlaceModal(plans_view, None), PlanPlaceModal(plans_view, plan_row),
    ]
    for modal in modals:
        inputs = [child for child in modal.children
                  if isinstance(child, discord.ui.TextInput)]
        assert inputs, f"{type(modal).__name__} has no input at all"
        assert len(inputs) <= MAX_MODAL_INPUTS, \
            f"{type(modal).__name__} has {len(inputs)} inputs; Discord allows 5"


# ══════════════════════════════════════════════════════════════════════════════
# The node panels
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_node_panel_details_one_node_and_lists_the_rest(free_services):
    """A card shows the selected node; the dropdown carries the whole cluster."""
    view = NodesAdminView(free_services, OWNER_ID)
    card = await view.render()
    assert card is not None
    assert "node1" in card.title, "the selected node is named in the title"
    options = [option.value for option in view.node_select.options]
    assert options == ["node1", "node2"], "every node is reachable from the panel"
    text = " ".join([card.description or ""] +
                    [f"{field.name} {field.value}" for field in card.fields])
    assert "100.64.0.11" in text and "mock" in text


async def test_the_node_modal_adds_a_node(free_services):
    view = NodesAdminView(free_services, OWNER_ID)
    modal = NodeModal(view)
    interaction = FakeInteraction()
    set_inputs(modal, name="node3", host="node3.tailnet.ts.net", driver="mock",
               port="22", types="lxc+kvm")
    await modal.on_submit(interaction)
    assert "node3" in [node.name for node in free_services.config.nodes]
    assert free_services.cluster.get("node3") is not None
    assert interaction.said("node3")


async def test_the_node_modal_reports_a_duplicate(free_services):
    view = NodesAdminView(free_services, OWNER_ID)
    modal = NodeModal(view)
    interaction = FakeInteraction()
    set_inputs(modal, name="node1", host="100.64.0.99", driver="mock", port="22",
               types="lxc")
    await modal.on_submit(interaction)
    assert interaction.said("already exists")
    assert len(free_services.config.nodes) == 2, "nothing was added"


async def test_the_node_modal_needs_a_host(free_services):
    view = NodesAdminView(free_services, OWNER_ID)
    modal = NodeModal(view)
    interaction = FakeInteraction()
    set_inputs(modal, name="lonely", host="", driver="mock", port="22", types="lxc")
    await modal.on_submit(interaction)
    assert interaction.said("host")
    assert "lonely" not in [node.name for node in free_services.config.nodes]


async def test_the_more_modal_parks_a_node(free_services):
    """``maintenance`` is a tag, and parking has to reach placement at once."""
    view = NodesAdminView(free_services, OWNER_ID)
    row = free_services.settings.node_rows()[0]
    modal = NodeMoreModal(view, row)
    interaction = FakeInteraction()
    set_inputs(modal, max_servers="40", group="default", region="eu-west",
               tags="maintenance")
    await modal.on_submit(interaction)
    node = free_services.cluster.get("node1")
    assert node.in_maintenance and not node.usable


async def test_the_key_modal_stores_an_agent_key(free_services):
    view = NodesAdminView(free_services, OWNER_ID)
    modal = NodeKeyModal(view, free_services.settings.node_rows()[0])
    interaction = FakeInteraction()
    set_inputs(modal, key="c" * 40)
    await modal.on_submit(interaction)
    assert free_services.config.node("node1").api_key == "c" * 40
    # The confirmation must not repeat the credential into the channel.
    assert not interaction.said("c" * 40)


async def test_the_key_modal_refuses_a_weak_key(free_services):
    view = NodesAdminView(free_services, OWNER_ID)
    modal = NodeKeyModal(view, free_services.settings.node_rows()[0])
    interaction = FakeInteraction()
    set_inputs(modal, key="short")
    await modal.on_submit(interaction)
    assert interaction.said("16")
    assert not free_services.config.node("node1").api_key


# ══════════════════════════════════════════════════════════════════════════════
# The plan panels
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_plan_panel_lists_the_active_modes_plans(invite_services):
    view = PlansAdminView(invite_services, OWNER_ID)
    card = await view.render()
    assert card is not None
    assert "Bronze" in card.title, "the selected plan is named in the title"
    labels = [option.label for option in view.plan_select.options]
    for name in ("Bronze", "Gold", "Obsidian"):
        assert any(name in label for label in labels), f"{name} is not in the dropdown"
    text = " ".join([card.description or ""] +
                    [f"{field.name} {field.value}" for field in card.fields])
    assert "RAM" in text and "vCPU" in text, "the card shows the plan's specs"


async def test_the_plan_modal_saves_a_new_plan(invite_services):
    view = PlansAdminView(invite_services, OWNER_ID)
    modal = PlanSpecsModal(view, None)
    interaction = FakeInteraction()
    set_inputs(modal, name="Titanium", ram="24576", vcpu="8", disk="300", ports="15")
    await modal.on_submit(interaction)
    names = [row["name"] for row in invite_services.settings.plan_rows("invite")]
    assert "Titanium" in names


async def test_a_new_plan_cannot_take_an_existing_name(invite_services):
    """Appending a second Bronze is refused by the parser, and nothing is stored."""
    view = PlansAdminView(invite_services, OWNER_ID)
    modal = PlanSpecsModal(view, None)
    interaction = FakeInteraction()
    set_inputs(modal, name="Bronze", ram="1024", vcpu="1", disk="10", ports="2")
    await modal.on_submit(interaction)
    assert interaction.said("duplicate") or interaction.said("unique")
    assert len(invite_services.settings.plan_rows("invite")) == 6


async def test_editing_the_selected_plan_updates_it_in_place(invite_services):
    """The edit path must not append a twin of the plan being edited."""
    view = PlansAdminView(invite_services, OWNER_ID)
    row = view.current()
    modal = PlanSpecsModal(view, row)
    interaction = FakeInteraction()
    set_inputs(modal, name=row["name"], ram="9999", vcpu="", disk="", ports="")
    await modal.on_submit(interaction)
    rows = invite_services.settings.plan_rows("invite")
    assert len(rows) == 6, "no duplicate was appended"
    assert rows[row["index"] - 1]["ram_mb"] == 9999


async def test_a_new_plan_needs_a_name(invite_services):
    """An empty modal must not create a nameless plan."""
    view = PlansAdminView(invite_services, OWNER_ID)
    modal = PlanSpecsModal(view, None)
    interaction = FakeInteraction()
    set_inputs(modal, name="", ram="", vcpu="", disk="", ports="")
    await modal.on_submit(interaction)
    assert len(invite_services.settings.plan_rows("invite")) == 6


async def test_the_plan_modal_accepts_sizes_with_units(invite_services):
    view = PlansAdminView(invite_services, OWNER_ID)
    modal = PlanSpecsModal(view, None)
    interaction = FakeInteraction()
    set_inputs(modal, name="Readable", ram="4GB", vcpu="2", disk="50GB", ports="2")
    await modal.on_submit(interaction)
    row = next(r for r in invite_services.settings.plan_rows("invite")
               if r["name"] == "Readable")
    assert row["ram_mb"] == 4096
    assert row["disk_gb"] == 50


# ══════════════════════════════════════════════════════════════════════════════
# The audit panel
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_audit_panel_shows_who_changed_what(free_services):
    free_services.settings.set("FREE_RAM", "6GB", actor="discord:111")
    view = AuditAdminView(free_services, OWNER_ID)
    card = await view.render()
    assert card is not None
    text = " ".join([card.description or ""] +
                    [f"{field.name} {field.value}" for field in card.fields])
    assert "settings.set" in text


async def test_the_audit_panel_survives_an_empty_log(free_services):
    """A brand new install has no entries; the panel must still render."""
    view = AuditAdminView(free_services, OWNER_ID)
    card = await view.render()
    assert card is not None


# ══════════════════════════════════════════════════════════════════════════════
# Shared shape
# ══════════════════════════════════════════════════════════════════════════════


async def test_every_panel_can_be_rendered_from_a_cold_start(free_services):
    """The views are also what ``--selftest`` assembles; none may need network."""
    for factory in (AdminHubView, SettingsView, NodesAdminView, PlansAdminView,
                    AuditAdminView):
        view = factory(free_services, OWNER_ID)
        card = await view.render()
        assert card is not None, factory.__name__
        assert card.title or card.description, factory.__name__


async def test_no_panel_exceeds_discords_component_limits(free_services, invite_services):
    """Discord rejects an over-full message *when it is sent*.

    Five action rows, five buttons per row, twenty-five components in total: any
    of these is a production-time failure with no local symptom, so every panel is
    built and counted here.
    """
    views = [AdminHubView(free_services, OWNER_ID),
             SettingsView(free_services, OWNER_ID),
             NodesAdminView(free_services, OWNER_ID),
             PlansAdminView(invite_services, OWNER_ID),
             AuditAdminView(free_services, OWNER_ID)]
    for view in views:
        name = type(view).__name__
        assert len(view.children) <= 25, f"{name} has too many components"
        rows: Dict[int, int] = {}
        for child in view.children:
            # ``row is None`` is Discord's auto-placement, which is fine; an
            # explicit row must be one of the five a message actually has.
            if child.row is None:
                continue
            assert 0 <= child.row <= 4, f"{name} has a child on row {child.row}"
            rows[child.row] = rows.get(child.row, 0) + 1
        for row, count in rows.items():
            assert count <= 5, f"{name} row {row} holds {count} items"


async def test_a_panel_refresh_rewrites_its_own_message(free_services):
    view = AdminHubView(free_services, OWNER_ID)
    view.message = FakeMessage()
    free_services.settings.set("HOSTING_NAME", "Refreshed", actor="test")
    await view.refresh()
    assert view.message.edits, "refresh() should edit the message in place"
    assert "Refreshed" in view.message.edits[-1]["embed"].title
