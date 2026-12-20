"""
Bot assembly
============

The strongest offline check available: build the real :class:`HostingBot` for
each operating mode, run its ``setup_hook`` (cogs, help registry, cluster,
web console, background loops, dashboard) and assert nothing broke.  Command
name and alias collisions only surface here — they are raised by ``add_cog``,
never by an import — which is why this runs for all three modes.
"""

from __future__ import annotations

import pytest

from app.main import preflight, selftest, warnings_for


@pytest.mark.parametrize("mode", ["free", "invite", "paid"])
async def test_the_whole_bot_assembles(config, mode, capsys):
    code = await selftest(config(mode))
    report = capsys.readouterr().out
    assert code == 0, report
    assert "selftest passed" in report


@pytest.mark.parametrize("mode", ["free", "invite", "paid"])
async def test_no_command_name_or_alias_collides(config, mode):
    from app.bot import HostingBot
    from app.services import Services

    services = Services(config(mode))
    bot = HostingBot(services.config, services=services)
    await bot.setup_hook()
    try:
        names: list = []
        for command in bot.walk_commands():
            names.extend([command.name, *command.aliases])
        duplicates = sorted({name for name in names if names.count(name) > 1})
        assert not duplicates, f"{mode} mode registers {duplicates} twice"
        assert len(names) > 50, "a mode that lost most of its commands is a bug too"
    finally:
        await bot.close()


async def test_the_other_modes_commands_stay_hidden(config):
    from app.bot import HostingBot
    from app.services import Services

    services = Services(config("free"))
    bot = HostingBot(services.config, services=services)
    await bot.setup_hook()
    try:
        registered = {command.name for command in bot.walk_commands()}
        for invite_only in ("invites", "claim"):
            assert invite_only not in registered
        assert "deploy" in registered and "dashboard" in registered
    finally:
        await bot.close()


async def test_invite_mode_registers_the_invite_commands(config):
    from app.bot import HostingBot
    from app.services import Services

    services = Services(config("invite"))
    bot = HostingBot(services.config, services=services)
    await bot.setup_hook()
    try:
        registered = {command.name for command in bot.walk_commands()}
        assert {"invites", "claim", "plans"} <= registered
    finally:
        await bot.close()


async def test_paid_mode_registers_the_order_commands(config):
    from app.bot import HostingBot
    from app.services import Services

    services = Services(config("paid"))
    bot = HostingBot(services.config, services=services)
    await bot.setup_hook()
    try:
        registered = {command.name for command in bot.walk_commands()}
        assert "plans" in registered
        assert "invites" not in registered
    finally:
        await bot.close()


# ── preflight ─────────────────────────────────────────────────────────────────


def test_preflight_blocks_a_start_without_a_token(config):
    problems = preflight(config("free"))
    assert any("DISCORD_TOKEN" in item for item in problems)


def test_preflight_passes_with_a_token(config):
    assert preflight(config("free", DISCORD_TOKEN="x" * 70)) == []


def test_preflight_complains_about_an_unusable_data_dir(config, tmp_path):
    # A directory *inside a file* cannot be created — the mistake an operator
    # makes by pointing DATA_DIR at the database file itself.
    blocker = tmp_path / "hosting.db"
    blocker.write_text("not a directory", encoding="utf-8")
    problems = preflight(config("free", DATA_DIR=str(blocker / "data"),
                                DATABASE_PATH=str(blocker / "data" / "x.db")))
    assert any("DATA_DIR" in item for item in problems)


def test_warnings_mention_the_things_an_operator_should_fix(config):
    notes = warnings_for(config("free"))
    assert any("SIMULATED_HEALTH_CHECK" in note for note in notes)
    assert any("LOG_CHANNEL_ID" in note for note in notes)


def test_warnings_flag_a_config_nobody_can_administer(env_file):
    from app.config import load_config

    path = env_file("free", BOT_OWNER_ID="", STAFF_ROLE_ID="", ADMIN_IDS="")
    notes = warnings_for(load_config(path, require_token=False))
    assert any("BOT_OWNER_ID" in note for note in notes)
    assert any("staff panel" in note for note in notes)


def test_warnings_stay_quiet_about_a_node_that_is_not_on_a_tailnet(config):
    notes = warnings_for(config("free", NODES="node1:100.64.0.11:22:mock"))
    assert not any("not on a Tailscale address" in note for note in notes)
    notes = warnings_for(config("free", NODES="node1:192.168.1.20:22:mock"))
    assert any("Tailscale" in note for note in notes)


def test_warnings_cover_the_dashboard_channel(config):
    assert any("dashboard" in note.lower() for note in warnings_for(config("free")))
    notes = warnings_for(config("free", DASHBOARD_CHANNEL_ID="123456789012345678"))
    assert not any("DASHBOARD_CHANNEL_ID" in note for note in notes)
