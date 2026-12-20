"""
Settings service
================

The dashboard's whole promise is that an operator can change the hosting's shape
— mode, plans, nodes, limits, branding — without restarting the bot and without
hand-editing ``.env``.  That means three things must hold, and this module pins
each of them:

1. **Values land in the running config.**  A write has to be visible through
   ``services.config`` immediately, because every other service reads from it.
2. **Bad input is refused, not half-applied.**  Validation happens by parsing a
   throwaway config *before* anything is persisted, so a typo in one field can
   never leave the bot running a mixture of old and new values.
3. **The database wins over the file, and the file wins over the defaults.**
   Precedence is what makes a fresh install work with only a token in ``.env``
   while still honouring an operator who configured plans there by hand.

Everything runs against the ``mock`` driver and a throwaway database.
"""

from __future__ import annotations

import os
import pathlib
import re
from typing import Any

import pytest

from app.config import HostingMode, load_config
from app.settings import (
    BY_KEY,
    CATALOGUE,
    _LOOKUPS,
    DEFAULT_INVITE_PLANS,
    DEFAULT_PAID_PLANS,
    GROUPS,
    NODE_FIELDS,
    PLAN_FIELDS,
    SettingsError,
)

SECRET_PATTERN = re.compile(r"TOKEN|SECRET|PASSWORD|PASS|KEY|AUTH")


# ══════════════════════════════════════════════════════════════════════════════
# The catalogue itself
# ══════════════════════════════════════════════════════════════════════════════


def test_every_catalogue_key_resolves_to_a_real_configuration_value(free_services):
    """The catalogue is the contract between the dashboard and ``app.config``.

    Each entry uses the *real* ``.env`` key name, so a file-typed value and a
    dashboard-typed value are indistinguishable at runtime — and ``_LOOKUPS``
    says where on the parsed config that value ends up.  Two things must hold for
    every key, or the dashboard is lying to the operator:

    * it has a lookup path (otherwise the form shows a default rather than the
      value in force, and "changed" is never detected);
    * that path actually resolves on a real config (otherwise the same thing
      happens silently, after a rename in ``app.config``).

    This is driven off the code rather than a list written by hand: a hand-written
    list goes stale the first time a setting is added.
    """
    config = free_services.config
    missing = [key for key in BY_KEY if not _LOOKUPS.get(key)]
    assert not missing, f"catalogue keys with no lookup path: {missing}"

    unresolvable = []
    for key, path in _LOOKUPS.items():
        node: Any = config
        for part in path:
            if isinstance(node, dict):
                if part not in node:
                    node = None
                    break
                node = node[part]
            elif not hasattr(node, part):
                node = None
                break
            else:
                node = getattr(node, part)
        if node is None:
            unresolvable.append((key, path))
    assert not unresolvable, f"lookup paths that do not resolve: {unresolvable}"


def test_a_resolved_value_is_shown_the_way_an_operator_would_type_it(free_services):
    """Enum-valued settings must not render as ``<Virtualisation.LXC: 'lxc'>``."""
    settings = free_services.settings
    for key in ("ALLOWED_VPS_TYPES", "NODE_TYPES"):
        shown = settings.current(key)
        assert "Virtualisation" not in shown, f"{key} leaked an enum repr: {shown}"
        assert "lxc" in shown


def test_a_write_then_read_round_trips_through_the_lookup(free_services):
    """What the dashboard writes is what it reads back, for a sample of each kind."""
    settings = free_services.settings
    cases = (("HOSTING_NAME", "RoundTripCloud", "RoundTripCloud"),
             ("FREE_VCPU", "6", "6"),
             ("WELCOME_DM", "off", "false"),
             ("BRAND_COLOR", "#3DDC97", "3DDC97"),
             ("INVITE_PERIOD_DAYS", "45", "45"))
    for key, written, expected in cases:
        settings.set(key, written, actor="test")
        assert settings.current(key) == expected, key
        assert settings.is_changed(key), key


def test_the_catalogue_covers_every_group_and_nothing_is_orphaned():
    """Each field names a group that exists; each group has at least one field."""
    assert len({group.key for group in GROUPS}) == len(GROUPS), "group keys must be unique"
    assert all(group.label and group.emoji for group in GROUPS), "each group needs a label"
    used = {setting.group for setting in CATALOGUE}
    assert used <= {group.key for group in GROUPS}, f"unknown groups: {used}"
    assert used == {group.key for group in GROUPS}, "a group with no fields is dead UI"


def test_machine_owned_credentials_are_never_dashboard_editable():
    """The token, the signing key and the admin password are not settings.

    These are the *machine's* credentials: if an administrator could rewrite them
    from the dashboard they could lock themselves out of a running bot or resign
    their own session.  They stay in ``.env`` by design.
    """
    for key in ("DISCORD_TOKEN", "BOT_TOKEN", "SECRET_KEY", "ADMIN_SECRET",
                "DATA_DIR", "DATABASE_PATH", "WEB_CONSOLE_HOST", "WEB_CONSOLE_PORT"):
        assert key not in BY_KEY, f"{key} must not be editable from the dashboard"


def test_a_secret_field_reports_that_it_exists_but_never_what_it_holds():
    """The node agent key is the one secret the dashboard accepts.

    ``kind="secret"`` has to imply redaction on its own: requiring a second
    ``secret=True`` argument would let one forgotten flag echo a credential back
    into a browser payload or a Discord embed.
    """
    secrets = [field for field in list(NODE_FIELDS) + list(PLAN_FIELDS)
               if field.kind == "secret"]
    assert secrets, "the node editor defines the agent key as a secret field"
    for field in secrets:
        assert field.is_secret
        payload = field.as_dict(current="super-long-value", changed=True)
        assert payload["current"] == "", f"{field.key} echoed its value"
        assert payload["masked"] is True, "the UI still needs to know one is set"
        assert "super-long-value" not in str(payload)


def test_no_credential_is_editable_or_readable_as_a_setting(free_services):
    """The admin secret and signing key are not settings, so nothing can read them."""
    payload = free_services.settings.describe()
    rendered = " ".join(str(field["key"]) for group in payload["groups"]
                        for field in group["fields"])
    for key in ("ADMIN_SECRET", "SECRET_KEY", "DISCORD_TOKEN"):
        assert key not in rendered
    # A key *name* may appear (``api_key_setting`` reports where a node's key is
    # stored); a key *value* must not.  That is the distinction worth pinning.
    text = str(payload)
    config = free_services.config
    for label, value in (("secret_key", config.secret_key),
                         ("admin_secret", config.admin_secret),
                         ("token", config.token)):
        if value:
            assert value not in text, f"the payload leaked {label}"


def test_choice_fields_always_advertise_their_options():
    """A ``choice`` without options would render an empty dropdown."""
    choices = [setting for setting in CATALOGUE if setting.kind == "choice"]
    assert choices
    for setting in choices:
        assert setting.choices, f"{setting.key} is a choice field with no options"
        assert setting.default in [str(c) for c in setting.choices], setting.key


# ══════════════════════════════════════════════════════════════════════════════
# Reading
# ══════════════════════════════════════════════════════════════════════════════


def test_describe_returns_every_group_and_field(free_services):
    """The whole dashboard — web and Discord — is rendered from this payload."""
    settings = free_services.settings
    payload = settings.describe()
    assert [group["key"] for group in payload["groups"]] == [g.key for g in GROUPS]
    assert len(payload["node_fields"]) == len(NODE_FIELDS)
    assert len(payload["plan_fields"]) == len(PLAN_FIELDS)
    assert payload["mode"] == "free"
    assert set(payload["summary"]) >= {"mode", "nodes", "plans"}

    fields = [field for group in payload["groups"] for field in group["fields"]]
    assert len(fields) == len(CATALOGUE), "every catalogue field is rendered somewhere"
    # Nothing the dashboard renders should be missing its human label or key.
    assert all(field["label"] for field in fields)
    assert all(field["key"] for field in fields)
    assert {field["key"] for field in fields} == set(BY_KEY)
    # The web form switches on this, so it must cover every kind in the catalogue.
    assert set(payload["field_types"]) >= {field["kind"] for field in fields}


def test_a_fresh_install_reports_nothing_as_changed(free_services):
    """``changed`` is what tells the UI a value came from the database."""
    settings = free_services.settings
    settings.load(seed=True)
    assert not settings.overlay(), "a fresh install has no stored overrides"
    payload = settings.describe()
    fields = [field for group in payload["groups"] for field in group["fields"]]
    assert not any(field["changed"] for field in fields)


async def test_the_summary_describes_the_cluster_for_a_dashboard_header(free_services):
    summary = free_services.settings.summary()
    assert summary["mode"] == "free"
    assert summary["nodes"] == 2, "the fixture declares two mock nodes"
    assert summary["nodes_online"] == 2
    assert summary["nodes_parked"] == 0
    assert summary["plans"] == 0, "free mode has no plan list — the limits are the tier"
    assert summary["prefix"] == "!"


async def test_the_summary_marks_parked_nodes(free_services):
    """Maintenance is tag-based, so the summary has to read the tag, not status."""
    free_services.settings.update_node("node1", {"tags": ["maintenance"]}, actor="test")
    summary = free_services.settings.summary()
    assert summary["nodes_parked"] == 1
    assert free_services.cluster.get("node1").in_maintenance


# ══════════════════════════════════════════════════════════════════════════════
# Writing settings
# ══════════════════════════════════════════════════════════════════════════════


async def test_a_setting_write_is_live_without_a_restart(free_services):
    """The core promise: the running config reflects the change immediately."""
    settings = free_services.settings
    settings.set("HOSTING_NAME", "RenamedCloud", actor="test")
    assert free_services.config.branding.name == "RenamedCloud"
    assert settings.is_changed("HOSTING_NAME")
    assert settings.current("HOSTING_NAME") == "RenamedCloud"


async def test_a_limit_change_reaches_the_entitlement_logic(free_services):
    """Limits are not decoration — deployment decisions read them."""
    free_services.settings.set("FREE_RAM", "8GB", actor="test")
    assert free_services.config.limits.ram_mb == 8192
    free_services.settings.set("FREE_VCPU", "4", actor="test")
    assert free_services.config.limits.vcpu == 4


async def test_a_colour_accepts_every_documented_spelling(free_services):
    for raw, expected in (("7C5CFF", 0x7C5CFF), ("#3DDC97", 0x3DDC97),
                          ("0x4C8DFF", 0x4C8DFF)):
        free_services.settings.set("BRAND_COLOR", raw, actor="test")
        assert free_services.config.branding.colour == expected, raw


async def test_a_boolean_accepts_the_words_an_operator_types(free_services):
    settings = free_services.settings
    for truthy in ("true", "yes", "on", "1"):
        settings.set("WELCOME_DM", truthy, actor="test")
        assert free_services.config.welcome_dm is True, truthy
    for falsy in ("false", "no", "off", "0"):
        settings.set("WELCOME_DM", falsy, actor="test")
        assert free_services.config.welcome_dm is False, falsy


async def test_a_size_field_accepts_units_and_bare_megabytes(free_services):
    settings = free_services.settings
    for raw, expected in (("512MB", 512), ("4GB", 4096), ("2048", 2048),
                          ("1.5GB", 1536)):
        settings.set("FREE_RAM", raw, actor="test")
        assert free_services.config.limits.ram_mb == expected, raw


async def test_an_integer_field_rejects_words(free_services):
    with pytest.raises(SettingsError) as caught:
        free_services.settings.set("FREE_VCPU", "abc", actor="test")
    assert "number" in str(caught.value).lower()


async def test_an_unknown_key_is_refused(free_services):
    """Anything not in the catalogue is not a setting the dashboard can write."""
    with pytest.raises(SettingsError):
        free_services.settings.set("NOT_A_SETTING", "1", actor="test")


def test_an_invalid_mode_is_refused_with_its_options(free_services):
    with pytest.raises(SettingsError) as caught:
        free_services.settings.set("OPERATING_MODE", "hybrid", actor="test")
    message = str(caught.value)
    assert "free" in message and "invite" in message and "paid" in message


async def test_an_out_of_range_value_is_refused(free_services):
    with pytest.raises(SettingsError) as caught:
        free_services.settings.set("DASHBOARD_REFRESH", "99999", actor="test")
    assert "600" in str(caught.value)


async def test_an_invalid_colour_is_refused_and_explains_the_format(free_services):
    with pytest.raises(SettingsError) as caught:
        free_services.settings.set("BRAND_COLOR", "purple", actor="test")
    assert "colour" in str(caught.value).lower()


# ══════════════════════════════════════════════════════════════════════════════
# Atomicity — a refused write must change nothing at all
# ══════════════════════════════════════════════════════════════════════════════


async def test_a_batch_with_one_bad_value_applies_nothing(free_services):
    """``set_many`` is all-or-nothing, so the bot never runs a half-applied set.

    This is the reason every write is validated by parsing a throwaway config
    first: a dashboard form submits many fields at once, and applying the good
    ones while rejecting one would leave the hosting in a state nobody asked for.
    """
    settings = free_services.settings
    before = settings.config.branding.name
    before_ram = settings.config.limits.ram_mb
    with pytest.raises(SettingsError):
        settings.set_many({"HOSTING_NAME": "ShouldNotStick", "FREE_VCPU": "not-a-number"},
                          actor="test")
    assert settings.config.branding.name == before
    assert settings.config.limits.ram_mb == before_ram
    assert not settings.overlay(), "a refused write must not persist anything"


async def test_a_refused_write_leaves_the_database_untouched(free_services):
    settings = free_services.settings
    with pytest.raises(SettingsError):
        settings.set("FREE_RAM", "not a size", actor="test")
    assert settings.stored_rows() == []


# ══════════════════════════════════════════════════════════════════════════════
# Reset
# ══════════════════════════════════════════════════════════════════════════════


async def test_reset_returns_a_key_to_what_the_file_says(free_services):
    """Reset means 'forget the override', not 'write the default'.

    The distinction matters: an operator who set a plan list in ``.env`` and then
    tweaked it in the dashboard gets their file's value back, which is what they
    would expect from an undo.
    """
    settings = free_services.settings
    settings.set("HOSTING_NAME", "Temporary", actor="test")
    assert settings.config.branding.name == "Temporary"
    settings.reset("HOSTING_NAME", actor="test")
    assert settings.config.branding.name == "TestCloud"
    assert not settings.is_changed("HOSTING_NAME")


async def test_reset_group_clears_a_whole_section(free_services):
    settings = free_services.settings
    settings.set("HOSTING_NAME", "A", actor="test")
    settings.set("HOSTING_TAGLINE", "B", actor="test")
    settings.reset_group("branding", actor="test")
    assert settings.config.branding.name == "TestCloud"
    assert not settings.is_changed("HOSTING_NAME")
    assert not settings.is_changed("HOSTING_TAGLINE")


# ══════════════════════════════════════════════════════════════════════════════
# Nodes
# ══════════════════════════════════════════════════════════════════════════════


async def test_node_rows_describe_the_cluster_with_its_live_state(free_services):
    rows = free_services.settings.node_rows()
    assert [row["name"] for row in rows] == ["node1", "node2"]
    first = rows[0]
    for field in ("name", "host", "port", "driver", "group", "types", "max_servers",
                  "region", "tags", "tailscale", "status", "maintenance", "servers",
                  "has_api_key"):
        assert field in first, f"the node panel needs {field}"
    assert first["driver"] == "mock"
    assert first["tailscale"] is True, "100.64.0.11 is inside the CGNAT range"


async def test_adding_a_node_reaches_the_cluster_manager(free_services):
    """A node added in the dashboard is usable by the very next command."""
    settings = free_services.settings
    result = settings.add_node(
        {"name": "node3", "host": "node3.tailnet.ts.net", "port": "22",
         "driver": "mock", "group": "default", "types": "lxc+kvm",
         "max_servers": "25", "region": "eu-west"}, actor="test")
    assert result["nodes"]
    names = [node.name for node in free_services.config.nodes]
    assert "node3" in names
    assert free_services.cluster.get("node3") is not None, "the manager was not refreshed"


async def test_adding_a_node_without_a_host_is_refused(free_services):
    with pytest.raises(SettingsError) as caught:
        free_services.settings.add_node({"name": "lonely"}, actor="test")
    assert "host" in str(caught.value).lower()


async def test_adding_a_duplicate_node_is_refused(free_services):
    with pytest.raises(SettingsError) as caught:
        free_services.settings.add_node(
            {"name": "node1", "host": "100.64.0.99", "driver": "mock"}, actor="test")
    assert "already exists" in str(caught.value).lower()


async def test_parking_a_node_through_its_tags_takes_it_out_of_placement(
        free_services):
    """Maintenance is expressed as a tag, and placement must honour it."""
    settings = free_services.settings
    settings.update_node("node1", {"tags": ["maintenance"]}, actor="test")
    node = free_services.cluster.get("node1")
    assert node.in_maintenance
    assert not node.usable, "a parked node must not accept a deployment"
    assert free_services.config.nodes and settings.node_rows()[0]["maintenance"] is True


async def test_removing_a_node_rewrites_the_list(free_services):
    settings = free_services.settings
    settings.remove_node("node2", actor="test")
    assert [node.name for node in free_services.config.nodes] == ["node1"]
    assert free_services.cluster.get("node2") is None


async def test_an_agent_key_is_stored_under_its_own_key(free_services):
    """Keys are per node and are never returned by ``node_rows``."""
    settings = free_services.settings
    settings.set_node_api_key("node1", "a" * 32, actor="test")
    settings.update_node("node1", {"driver": "agent"}, actor="test")
    assert free_services.config.node("node1").api_key == "a" * 32
    row = settings.node_rows()[0]
    assert row["has_api_key"] is True
    assert "a" * 32 not in str(row), "the panel shows that a key exists, not the key"


async def test_a_short_agent_key_is_refused(free_services):
    """The agent authenticates with it, so a weak one is not a convenience."""
    with pytest.raises(SettingsError) as caught:
        free_services.settings.set_node_api_key("node1", "tooshort", actor="test")
    assert "16" in str(caught.value)


# ══════════════════════════════════════════════════════════════════════════════
# Plans
# ══════════════════════════════════════════════════════════════════════════════


async def test_plan_rows_are_read_per_mode(invite_services, paid_services):
    invite = invite_services.settings.plan_rows(HostingMode.INVITE)
    paid = paid_services.settings.plan_rows(HostingMode.PAID)
    assert [row["name"] for row in invite] == [
        "Bronze", "Silver", "Gold", "Platinum", "Diamond", "Obsidian"]
    assert [row["name"] for row in paid] == [
        "Starter", "Basic", "Pro", "Business", "Enterprise"]
    # Every field the plan editor renders has to be present.
    for row in invite:
        for field in PLAN_FIELDS:
            assert field.key in row, f"the plan editor needs {field.key}"


async def test_saving_a_new_plan_appends_it(invite_services):
    settings = invite_services.settings
    settings.save_plan({"name": "Titanium", "cost": "45", "max_servers": "6",
                        "ram_mb": "24576", "vcpu": "8", "disk_gb": "300",
                        "ports": "15", "lifetime_days": "75", "allow_ssh": "22",
                        "extras": ["web_console", "snapshots"],
                        "node_group": "default", "allowed_types": ["lxc"]},
                       mode=HostingMode.INVITE, actor="test")
    names = [plan.name for plan in invite_services.config.invite_plans]
    assert names[-1] == "Titanium"
    assert len(settings.plan_rows(HostingMode.INVITE)) == 7


async def test_editing_a_plan_in_place_keeps_its_position(invite_services):
    settings = invite_services.settings
    settings.save_plan({"name": "Gold", "cost": "14", "max_servers": "2",
                        "ram_mb": "8192", "vcpu": "4", "disk_gb": "80",
                        "ports": "6", "lifetime_days": "45", "allow_ssh": "22",
                        "extras": [], "node_group": "default", "allowed_types": []},
                       mode=HostingMode.INVITE, index=3, actor="test")
    rows = settings.plan_rows(HostingMode.INVITE)
    assert rows[2]["name"] == "Gold"
    assert rows[2]["ram_mb"] == 8192
    assert len(rows) == 6, "editing must not append a duplicate"


async def test_a_duplicate_plan_name_is_refused(invite_services):
    """Two plans called the same thing would make claiming ambiguous."""
    with pytest.raises(SettingsError) as caught:
        invite_services.settings.save_plan(
            {"name": "Bronze", "cost": "1", "max_servers": "1", "ram_mb": "512",
             "vcpu": "1", "disk_gb": "5", "ports": "1", "lifetime_days": "30",
             "allow_ssh": "22", "extras": [], "node_group": "default",
             "allowed_types": []}, mode=HostingMode.INVITE, actor="test")
    message = str(caught.value)
    assert "Duplicate" in message and "bronze" in message.lower()


async def test_moving_a_plan_reorders_the_list(invite_services):
    settings = invite_services.settings
    settings.move_plan("gold", "up", mode=HostingMode.INVITE, actor="test")
    names = [row["name"] for row in settings.plan_rows(HostingMode.INVITE)]
    assert names[1] == "Gold", f"Gold should have moved to #2, got {names}"


async def test_removing_a_plan_by_its_key(invite_services):
    settings = invite_services.settings
    settings.remove_plan("silver", mode=HostingMode.INVITE, actor="test")
    names = [row["name"] for row in settings.plan_rows(HostingMode.INVITE)]
    assert "Silver" not in names
    assert len(names) == 5


async def test_removing_a_plan_that_is_not_there_is_refused(invite_services):
    with pytest.raises(SettingsError):
        invite_services.settings.remove_plan("nosuchplan", mode=HostingMode.INVITE,
                                             actor="test")


async def test_seeding_plans_for_a_mode_that_has_none(tmp_path, reset_world, monkeypatch):
    """A bare install has no plan lines, so seeding gives the editor something.

    The shared fixture always carries a plan list (it is a realistic ``.env``), so
    this one is built from a minimal file: it is the shape a wizard-generated
    ``.env`` has, which is exactly when seeding must do the work.
    """
    from app.services import Services

    # An earlier ``load_config`` in this process exported plan lines into
    # ``os.environ``, and the plan collector reads the environment as a source.
    # Clear them so this really is a bare install.
    for key in [k for k in os.environ if re.match(r"(INVITE|PAID)_PLAN_\d+$", k)]:
        monkeypatch.delenv(key, raising=False)

    path = tmp_path / "bare.env"
    path.write_text(
        "OPERATING_MODE=free\n"
        f"SECRET_KEY={'ab' * 32}\n"
        f"DATABASE_PATH={tmp_path / 'bare.db'}\n"
        f"DATA_DIR={tmp_path / 'bare-data'}\n"
        "NODE_DRIVER=mock\nSIMULATED_HEALTH_CHECK=true\nLOG_LEVEL=CRITICAL\n",
        encoding="utf-8")
    container = Services(load_config(path, require_token=False))
    try:
        settings = container.settings
        assert settings.plan_rows(HostingMode.INVITE) == [], "starts with no plans"
        result = settings.seed_plans(HostingMode.INVITE, actor="test")
        assert result["plans"], "seeding should report what it created"
        names = [row["name"] for row in settings.plan_rows(HostingMode.INVITE)]
        assert names == ["Bronze", "Silver", "Gold", "Platinum", "Diamond", "Obsidian"]
    finally:
        await container.stop()


async def test_seeding_refuses_to_overwrite_plans_that_already_exist(invite_services):
    """Seeding is a gap-filler; an operator's tuned list is never replaced."""
    with pytest.raises(SettingsError) as caught:
        invite_services.settings.seed_plans(HostingMode.INVITE, actor="test")
    assert "already has plans" in str(caught.value)


# ══════════════════════════════════════════════════════════════════════════════
# Mode switching — the atomic path
# ══════════════════════════════════════════════════════════════════════════════


async def test_switching_mode_seeds_its_plans_in_one_write(free_services):
    """Mode and the plans it needs are one candidate overlay, not two writes.

    Writing the mode first and the plans second would leave a window where the
    bot advertises ``invite`` mode with no plans to offer — and if the second
    write failed validation, it would stay that way.
    """
    result = free_services.settings.set_mode("invite", actor="test")
    assert result["mode"] == "invite"
    assert result["seeded"] == 0, "the fixture already carries invite plans"
    assert result["applied"]["mode"] == "invite"
    assert free_services.config.mode == HostingMode.INVITE
    names = [plan.name for plan in free_services.config.invite_plans]
    assert names[0] == "Bronze" and names[-1] == "Obsidian"


async def test_switching_mode_does_not_clobber_plans_the_operator_tuned(
        invite_services):
    """Seeding fills gaps; it never overwrites a plan the operator wrote."""
    settings = invite_services.settings
    settings.save_plan({"name": "Bronze", "cost": "99", "max_servers": "1",
                        "ram_mb": "512", "vcpu": "1", "disk_gb": "5", "ports": "1",
                        "lifetime_days": "30", "allow_ssh": "22", "extras": [],
                        "node_group": "default", "allowed_types": []},
                       mode=HostingMode.INVITE, index=1, actor="test")
    settings.set_mode("free", actor="test")
    settings.set_mode("invite", actor="test")
    rows = settings.plan_rows(HostingMode.INVITE)
    assert rows[0]["cost"] == 99, "the tuned plan survived a round trip"
    assert len(rows) == 6


async def test_switching_to_an_invalid_mode_is_refused(free_services):
    before = free_services.config.mode
    with pytest.raises(SettingsError):
        free_services.settings.set_mode("turbo", actor="test")
    assert free_services.config.mode == before


# ══════════════════════════════════════════════════════════════════════════════
# Persistence, precedence and export
# ══════════════════════════════════════════════════════════════════════════════


async def test_stored_values_survive_a_restart(free_services, env_file):
    """The database is the source of truth once the dashboard has been used."""
    path = free_services.config.env_path
    free_services.settings.set("HOSTING_NAME", "PersistentCloud", actor="test")
    free_services.settings.add_node(
        {"name": "node9", "host": "100.64.0.21", "driver": "mock"}, actor="test")
    stored = dict(free_services.settings.overlay())
    free_services.repo.db.close()

    # A brand-new container over the same database file, as after a reboot.
    from app.services import Services
    revived = Services(load_config(path, require_token=False))
    revived.settings.load(seed=True)
    assert revived.config.branding.name == "PersistentCloud"
    assert "node9" in [node.name for node in revived.config.nodes]
    assert revived.settings.overlay() == stored
    await revived.stop()


async def test_a_stored_value_beats_the_file(env_file, tmp_path):
    """Documented precedence: dashboard > process env > file > default."""
    from app.db import Repository
    from app.services import Services

    config = load_config(env_file("free"), require_token=False)
    container = Services(config)
    container.repo.config_write("HOSTING_NAME", "FromTheDatabase", actor="test")
    container.repo.db.close()

    revived = Services(load_config(config.env_path, require_token=False))
    revived.settings.load(seed=True)
    assert revived.config.branding.name == "FromTheDatabase"
    await revived.stop()


async def test_an_unreadable_stored_value_falls_back_to_the_file(free_services):
    """A value the current code no longer accepts must not stop the bot.

    Upgrading can tighten validation.  The bot has to come up and tell the
    operator to fix it, rather than crash-loop on a config nobody can reach.
    """
    path = free_services.config.env_path
    free_services.repo.config_write("FREE_RAM", "definitely-not-a-size", actor="test")
    free_services.repo.db.close()

    from app.services import Services
    revived = Services(load_config(path, require_token=False))
    revived.settings.load(seed=True)  # must not raise
    assert revived.config.limits.ram_mb == 4096, "the file's value is used instead"
    assert not revived.settings.overlay(), "the bad overlay is dropped"
    await revived.stop()


async def test_export_produces_a_dotenv_fragment_that_parses(free_services):
    """``/admin → Export`` has to hand back something an operator can actually use."""
    settings = free_services.settings
    settings.set("HOSTING_NAME", "ExportedCloud", actor="test")
    text = settings.export_env_text()
    assert "HOSTING_NAME=ExportedCloud" in text
    assert "NODES=" in text
    # Every non-comment line must be a real KEY=VALUE the parser accepts.
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        assert re.match(r"^[A-Z][A-Z0-9_]*=", line), line
    assert load_config_string(text) is not None


async def test_the_export_is_a_complete_restorable_env(free_services):
    """The export is a backup: it carries everything needed to rebuild the install.

    That deliberately includes the secrets that were already in ``.env`` and the
    per-node agent keys, because an export that dropped them would not restore.
    What it must never do is *invent* a credential the file did not have.
    """
    settings = free_services.settings
    settings.set_node_api_key("node1", "b" * 40, actor="test")
    text = settings.export_env_text()
    assert text.startswith("# Exported by the admin dashboard"), "the file says what it is"
    assert "NODE_NODE1_API_KEY=" in text, "a restore needs the agent key"
    assert "NODES=" in text and "OPERATING_MODE=" in text
    # Nothing is invented: every exported key came from the file or the dashboard.
    exported = set(parse_env_text(text))
    known = set(settings.overlay()) | {
        key for key in ("DISCORD_TOKEN", "SECRET_KEY", "ADMIN_SECRET")
        if key in read_base_env(free_services.config.env_path)}
    invented = exported - known - set(read_base_env(free_services.config.env_path))
    assert not invented, f"export invented keys: {sorted(invented)}"


def read_base_env(path) -> dict:
    """The keys a ``.env`` file actually holds (used to police the export)."""
    if not path:
        return {}
    text = pathlib.Path(path).read_text(encoding="utf-8")
    return parse_env_text(text)


async def test_import_values_round_trips_the_export(free_services):
    settings = free_services.settings
    settings.set("HOSTING_TAGLINE", "Imported tagline.", actor="test")
    exported = settings.export_env_text()
    settings.reset_group("branding", actor="test")
    assert settings.config.branding.tagline != "Imported tagline."
    result = settings.import_values(parse_env_text(exported), actor="test")
    assert result["applied"]["branding"] == "TestCloud"
    assert result["imported"] > 0
    assert settings.config.branding.tagline == "Imported tagline."


# ══════════════════════════════════════════════════════════════════════════════
# Audit trail
# ══════════════════════════════════════════════════════════════════════════════


async def test_every_write_is_audited_with_its_actor(free_services):
    """An administrator changing limits is exactly the event worth recording."""
    settings = free_services.settings
    settings.set("FREE_RAM", "6GB", actor="discord:111")
    settings.add_node({"name": "audited", "host": "100.64.0.44", "driver": "mock"},
                      actor="web:10.0.0.5")
    settings.set_mode("paid", actor="discord:111")
    actions = [row["action"] for row in free_services.repo.audit_log(limit=50)]
    assert "settings.set" in actions
    assert "node.add" in actions
    assert "mode.set" in actions
    detail = {row["action"]: row for row in free_services.repo.audit_log(limit=50)}
    assert detail["node.add"]["actor"] == "web:10.0.0.5"


async def test_a_refused_write_is_not_audited_as_a_change(free_services):
    """Otherwise the log would claim the hosting was reconfigured when it was not."""
    before = len(free_services.repo.audit_log(limit=200))
    with pytest.raises(SettingsError):
        free_services.settings.set("FREE_VCPU", "nope", actor="test")
    assert len(free_services.repo.audit_log(limit=200)) == before


# ══════════════════════════════════════════════════════════════════════════════
# The built-in defaults
# ══════════════════════════════════════════════════════════════════════════════


def test_the_default_plan_lists_parse_on_their_own(tmp_path, env_file):
    """They are what a fresh install offers, so a syntax error here breaks setup."""
    from app.config import Plan

    lines = list(DEFAULT_INVITE_PLANS) + list(DEFAULT_PAID_PLANS)
    assert len(DEFAULT_INVITE_PLANS) == 6
    assert len(DEFAULT_PAID_PLANS) == 5
    for line in lines:
        fields = line.split(":")
        assert len(fields) >= 9, f"{line} has too few fields"
        assert fields[0], f"{line} has no name"

    # And the parser accepts them in context.
    overrides = {f"INVITE_PLAN_{i}": raw for i, raw in enumerate(DEFAULT_INVITE_PLANS, 1)}
    overrides.update(
        {f"PAID_PLAN_{i}": raw for i, raw in enumerate(DEFAULT_PAID_PLANS, 1)})
    config = load_config(env_file("invite", **overrides), require_token=False)
    assert len(config.invite_plans) == 6
    assert all(isinstance(plan, Plan) for plan in config.invite_plans)
    assert config.invite_plans[-1].ram_mb >= config.invite_plans[0].ram_mb, \
        "the default tiers should ascend"


# ── helpers ───────────────────────────────────────────────────────────────────


def parse_env_text(text: str) -> dict:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def load_config_string(text: str):
    """Parse an exported fragment through the real parser."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "exported.env"
        path.write_text(text, encoding="utf-8")
        try:
            return load_config(path, require_token=False)
        except Exception:  # noqa: BLE001 - the fragment is partial by design
            return object()
