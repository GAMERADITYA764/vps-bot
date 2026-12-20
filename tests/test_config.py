"""
Configuration parsing
=====================

The ``.env`` file is the whole product surface an operator touches, so these
tests pin the contract: what a node line means, how plans are shaped per mode,
which values are validated and which are simply defaulted.
"""

from __future__ import annotations

import os

import pytest

from app.config import ConfigError, NodeSpec, load_config
from app.models import Virtualisation


# ── branding & palette ────────────────────────────────────────────────────────


def test_branding_defaults_are_purple_blue(config):
    branding = config("free").branding
    assert branding.name == "TestCloud"
    assert branding.colour == 0x7C5CFF, "brand must stay electric purple"
    assert branding.accent == 0x4C8DFF, "accent must stay azure blue"
    assert branding.dashboard == 0x5B4BFF
    assert "Tester" in branding.footer


@pytest.mark.parametrize("raw", ["0x7C5CFF", "#7C5CFF", "7C5CFF", "0X7c5cff"])
def test_colour_accepts_every_hex_spelling(env_file, raw):
    parsed = load_config(env_file("free", BRAND_COLOR=raw), require_token=False)
    assert parsed.branding.colour == 0x7C5CFF


def test_bad_colour_is_rejected_with_a_useful_message(env_file):
    with pytest.raises(ConfigError) as info:
        load_config(env_file("free", BRAND_COLOR="purple"), require_token=False)
    assert "hex" in str(info.value)


# ── mode ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode,label", [
    ("free", "Open deployment"),
    ("invite", "Invite based"),
    ("paid", "Paid plans"),
])
def test_mode_labels(config, mode, label):
    assert config(mode).mode.label == label


def test_unknown_mode_is_refused(env_file):
    with pytest.raises(ConfigError) as info:
        load_config(env_file("nonsense"), require_token=False)
    assert "free, invite, paid" in str(info.value)


def test_only_the_active_modes_plans_are_exposed(config):
    invite = config("invite")
    assert [plan.name for plan in invite.plans] == [
        "Bronze", "Silver", "Gold", "Platinum", "Diamond", "Obsidian"]
    assert invite.paid_plans, "paid plans stay parsed for staff tooling"

    paid = config("paid")
    assert [plan.name for plan in paid.plans] == [
        "Starter", "Basic", "Pro", "Business", "Enterprise"]

    free = config("free")
    assert free.plans == [] or free.plans[0].key == "free"


def test_plan_fields_are_typed(config):
    gold = config("invite").plan("gold")
    assert gold is not None
    assert gold.name == "Gold"
    assert gold.cost == 12
    assert gold.max_servers == 2
    assert gold.ram_mb == 4096
    assert gold.vcpu == 2
    assert gold.disk_gb == 60
    assert gold.ports == 5
    assert gold.lifetime_days == 30
    assert gold.allow_ssh == 22
    assert gold.extras == ("web_console", "snapshots", "live_graphs")
    assert gold.specs == "4 GB RAM • 2 vCPU • 60 GB disk"


def test_paid_plan_price_is_a_float(config):
    pro = config("paid").plan("pro")
    assert pro is not None
    assert pro.price == pytest.approx(11.99)


def test_short_plan_line_is_padded_with_defaults(config):
    gold = config("invite", INVITE_PLAN_3="Gold:12:2").plan("gold")
    assert gold is not None
    assert (gold.cost, gold.max_servers) == (12, 2)
    assert gold.ram_mb == 1024 and gold.vcpu == 1 and gold.disk_gb == 10
    assert gold.ports == 2 and gold.lifetime_days == 0


def test_duplicate_plan_names_are_reported(env_file):
    with pytest.raises(ConfigError) as info:
        load_config(env_file("invite", INVITE_PLAN_2="Gold:6:1:2048:2:30:3:30:22:x"),
                    require_token=False)
    assert "Duplicate" in str(info.value)


# ── nodes ─────────────────────────────────────────────────────────────────────


def test_node_line_fields(config):
    node = config("free").node("node1")
    assert isinstance(node, NodeSpec)
    assert node.host == "100.64.0.11"
    assert node.port == 22
    assert node.driver == "mock"
    assert node.group == "default"
    assert node.region == "eu-west"
    assert node.max_servers == 50
    assert node.types == (Virtualisation.LXC, Virtualisation.KVM)
    assert node.tags == ("fast",)
    assert node.supports_lxc and node.supports_kvm


def test_tailscale_addresses_are_recognised(config):
    parsed = config("free")
    assert parsed.node("node1").is_tailscale, "100.64.0.0/10 is the tailnet range"
    assert parsed.node("node2").is_tailscale, "*.ts.net is a tailnet name"
    assert parsed.node("node2").host == "node2.tailnet.ts.net"


@pytest.mark.parametrize("host,expected", [
    ("100.64.0.11", True),
    ("100.127.255.254", True),
    ("box.tailnet.ts.net", True),
    ("100.63.0.1", False),
    ("100.128.0.1", False),
    ("192.168.1.5", False),
    ("203.0.113.9", False),
])
def test_tailscale_detection(host, expected):
    assert NodeSpec(name="n", host=host).is_tailscale is expected


def test_short_node_line_takes_the_defaults(env_file):
    node = load_config(env_file("free", NODES="solo:10.0.0.5"),
                       require_token=False).node("solo")
    assert node is not None
    assert node.port == 22
    assert node.driver == "mock", "NODE_DRIVER is the fallback driver"
    assert node.group == "default"
    assert node.max_servers == 0, "0 means unlimited"


def test_duplicate_node_names_are_refused(env_file):
    with pytest.raises(ConfigError) as info:
        load_config(env_file("free", NODES="node1:10.0.0.1, node1:10.0.0.2"),
                    require_token=False)
    assert "twice" in str(info.value)


def test_node_entry_without_a_host_is_refused(env_file):
    with pytest.raises(ConfigError):
        load_config(env_file("free", NODES="lonely"), require_token=False)


def test_agent_url_is_built_from_host_and_port():
    spec = NodeSpec(name="n", host="100.64.0.11", port=8790, driver="agent", api_key="k")
    assert spec.agent_url == "http://100.64.0.11:8790"


# ── agent key precedence ──────────────────────────────────────────────────────


@pytest.fixture
def startup_env(monkeypatch):
    """A clean process environment, re-snapshotted for one test.

    ``_STARTUP_ENV`` is captured once per process, on the first parse, so a test
    that wants to inject an environment variable has to take a fresh snapshot —
    and must restore the old one, or every later test in the session would read a
    snapshot taken mid-suite.

    Ambient ``*_API_KEY`` variables are dropped first: an earlier test's
    ``load_dotenv`` exported them into ``os.environ``, where they would otherwise
    be mistaken for this test's process environment.
    """
    from app import config as config_module

    for key in [k for k in os.environ if k.endswith("_API_KEY")]:
        monkeypatch.delenv(key, raising=False)
    previous = config_module._STARTUP_ENV
    config_module._STARTUP_ENV = None
    try:
        yield config_module
    finally:
        config_module._STARTUP_ENV = previous


def test_an_agent_key_injected_in_the_environment_beats_the_file(
        env_file, monkeypatch, startup_env):
    """The documented precedence holds for keys too: process env > file."""
    path = env_file("free", NODE_NODE1_API_KEY="k" * 32)
    monkeypatch.setenv("NODE_NODE1_API_KEY", "e" * 32)
    config = load_config(path, require_token=False)
    assert config.node("node1").api_key == "e" * 32


def test_a_key_exported_by_an_earlier_parse_does_not_follow_the_node(
        env_file, startup_env):
    """Regression: reading live ``os.environ`` leaked keys between configurations.

    ``populate_config`` calls ``load_dotenv``, which exports the file it just read
    into the process environment.  Because the agent keys were collected from live
    ``os.environ`` afterwards, a key read from one ``.env`` was still present when
    a *different* ``.env`` was parsed — so an unrelated node of the same name
    inherited somebody else's credential.
    """
    first = env_file("free", name="leaky", NODE_NODE1_API_KEY="f" * 32)
    load_config(first, require_token=False)

    # A second configuration that never mentions the key at all.
    second = env_file("free", name="clean")
    config = load_config(second, require_token=False)
    assert config.node("node1").api_key == "", "the key came from the other file"


def test_the_file_still_supplies_a_key_the_environment_does_not_have(
        env_file, startup_env):
    path = env_file("free", NODE_NODE1_API_KEY="d" * 32)
    config = load_config(path, require_token=False)
    assert config.node("node1").api_key == "d" * 32


# ── plan list precedence ──────────────────────────────────────────────────────


def test_a_plan_list_removed_from_the_file_does_not_resurrect(
        tmp_path, monkeypatch, startup_env):
    """Regression: ``_collect_plans`` seeded itself from the live environment.

    ``load_config`` exports the file it just parsed into ``os.environ``, so the
    *previous* file's plan lines were still there when the next one was parsed.
    Deleting ``INVITE_PLAN_1 …`` from ``.env`` — which is exactly what handing the
    plans over to the admin dashboard means, and what ``.env.example`` now does —
    brought them all back on the next reload, and ``seed_defaults`` then kept
    refusing to store its own list because the mode "already has plans".  Same bug
    class as the agent key leak above; ``get()`` documents why the live
    environment is never consulted.
    """
    for key in [k for k in os.environ if k.startswith(("INVITE_PLAN_", "PAID_PLAN_"))]:
        monkeypatch.delenv(key, raising=False)

    common = f"SECRET_KEY={'ab' * 32}\nOPERATING_MODE=invite\nLOG_LEVEL=CRITICAL\n"
    with_plans = tmp_path / "with-plans.env"
    with_plans.write_text(
        common
        + "INVITE_PLAN_1=Bronze:3:1:1024:1:15:2:30:22:web_console\n"
        + "INVITE_PLAN_2=Silver:6:1:2048:2:30:3:30:22:web_console\n",
        encoding="utf-8")
    assert [plan.name for plan in
            load_config(with_plans, require_token=False).invite_plans] == [
                "Bronze", "Silver"]

    # The same deployment with the plans removed, so the dashboard owns them.
    without = tmp_path / "without-plans.env"
    without.write_text(common, encoding="utf-8")
    assert load_config(without, require_token=False).invite_plans == [], \
        "the deleted plans came back out of os.environ"


# ── limits & sizes ────────────────────────────────────────────────────────────


def test_free_specs_are_parsed_into_megabytes(config):
    limits = config("free").limits
    assert limits.ram_mb == 4096, "4GB must become 4096 MB"
    assert limits.vcpu == 2
    assert limits.disk_gb == 50
    assert limits.ports == 5
    assert limits.max_servers_per_user == 2
    assert limits.max_servers_global == 100
    assert limits.lifetime_days == 30
    assert limits.allowed_types == (Virtualisation.LXC, Virtualisation.KVM)


@pytest.mark.parametrize("raw,expected", [
    ("512MB", 512), ("512mb", 512), ("4GB", 4096), ("4gb", 4096),
    ("2048", 2048), (" 8 GB ", 8192), ("1.5GB", 1536),
])
def test_ram_spelling(config, raw, expected):
    assert config("free", FREE_RAM=raw).limits.ram_mb == expected


def test_dashboard_refresh_is_bounded(config, env_file):
    assert config("free", DASHBOARD_REFRESH="45").dashboard_refresh == 45
    for bad in ("1", "99999", "soon"):
        with pytest.raises(ConfigError):
            load_config(env_file("free", DASHBOARD_REFRESH=bad), require_token=False)


def test_token_is_required_only_when_asked(env_file):
    path = env_file("free")
    assert load_config(path, require_token=False).token == ""
    with pytest.raises(ConfigError) as info:
        load_config(path, require_token=True)
    assert "DISCORD_TOKEN" in str(info.value)


def test_summary_is_serialisable_and_mentions_the_mode(config):
    summary = config("invite").summary()
    assert summary["mode"] == "invite"
    assert summary["nodes"] == 2
    import json
    json.dumps(summary, default=str)
