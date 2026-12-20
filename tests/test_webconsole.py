"""
Web console & dashboard data
============================

The browser terminal is the one place where a guest's shell meets the internet,
so the rules that keep it safe are tested here: short-lived single-server tokens,
a PIN that is never stored in plain text, a use counter, and a refusal to run
anything on a server that is not running.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app import util
from app.dashboard import DashboardService
from app.views.dashboard import DashboardPanel
from app.webconsole import TOKEN_MINUTES, ConsoleSession, WebConsole
from conftest import MEMBER_ID, FakeBot, FakeUser, deployed


@pytest.fixture
async def console(free_services) -> WebConsole:
    return WebConsole(free_services, free_services.config)


@pytest.fixture
async def server_row(free_services):
    outcome = await deployed(free_services, user=FakeUser(MEMBER_ID))
    return outcome["server"]


# ── tokens ────────────────────────────────────────────────────────────────────


async def test_a_token_is_issued_for_one_server(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    assert issued is not None
    assert issued["server"] == server_row["name"]
    assert issued["token"] in issued["url"]
    assert issued["url"].startswith("http://")
    assert issued["expires_in"] == TOKEN_MINUTES
    assert issued["max_uses"] >= 1


async def test_a_pin_is_given_once_and_stored_hashed(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    pin = issued["pin"]
    assert len(pin) == 6 and pin.isdigit()

    record = await console._lookup(issued["token"])
    assert record is not None
    assert pin not in json.dumps(record, default=str), "the PIN must not be stored raw"
    assert record["pin_hash"] == util.fingerprint(pin, length=64)


async def test_the_server_password_is_never_in_the_token(console, free_services, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    password = free_services.servers.stored_password(server_row)
    assert password
    assert password not in json.dumps(record, default=str)
    assert record["password"] == ""


async def test_an_unknown_or_expired_token_looks_like_no_token(console):
    assert await console._lookup("nope") is None


async def test_the_use_counter_retires_a_token(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID, max_uses=2)
    token = issued["token"]
    assert await console._lookup(token) is not None
    await console._consume(token)
    await console._consume(token)
    assert await console._lookup(token) is None, "a used-up link must stop working"


async def test_revoking_a_token_works(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    assert await console.revoke(issued["token"]) is True
    assert await console._lookup(issued["token"]) is None


async def test_a_disabled_console_issues_nothing(services):
    container = await services("free", WEB_CONSOLE_ENABLED="false", DASHBOARD_WEB="false")
    console = WebConsole(container, container.config)
    assert console.enabled is False
    row = (await deployed(container, user=FakeUser(MEMBER_ID)))["server"]
    assert await console.issue(row, user_id=MEMBER_ID) is None


async def test_the_web_dashboard_alone_is_enough_to_serve(services):
    container = await services("free", WEB_CONSOLE_ENABLED="false", DASHBOARD_WEB="true")
    console = WebConsole(container, container.config)
    assert console.enabled is True, "the read-only dashboard shares the server"


# ── sessions ──────────────────────────────────────────────────────────────────


async def test_a_session_starts_locked_and_unlocks_with_the_pin(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    assert session.unlocked is False
    assert session.server == server_row["name"]

    await session.handle_text(json.dumps({"type": "unlock", "pin": "000000"}))
    assert session.unlocked is False, "a wrong PIN must not unlock anything"

    await session.handle_text(json.dumps({"type": "unlock", "pin": issued["pin"]}))
    assert session.unlocked is True


async def test_a_locked_session_refuses_to_run_commands(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    sent: list = []

    async def capture(payload):
        sent.append(payload)

    session.send = capture
    await session.handle_text(json.dumps({"type": "input", "data": "whoami"}))
    assert any(item["type"] == "locked" for item in sent)
    assert not any(item["type"] == "output" for item in sent)


async def test_a_running_command_reaches_the_guest(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    session.unlocked = True
    result = await session.run("uptime")
    assert result.ok
    assert result.stdout.strip()


async def test_a_stopped_server_refuses_commands(console, free_services, server_row):
    member = FakeUser(MEMBER_ID)
    await free_services.servers.power(server_row, "stop", actor=member)
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    session.unlocked = True
    result = await session.run("uptime")
    assert result.ok is False
    assert "start it" in result.detail.lower()


async def test_console_builtins_answer_without_touching_the_server(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    help_text = await session._builtin("help")
    assert help_text and "exit" in help_text
    assert console.config.branding.credit in help_text
    assert await session._builtin("clear") == "\x1b[2J\x1b[H"
    assert server_row["name"] in await session._builtin("server")
    assert await session._builtin("uptime") is None, "everything else runs for real"


async def test_an_absurdly_long_command_is_refused(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    session.unlocked = True
    sent: list = []

    async def capture(payload):
        sent.append(payload)

    session.send = capture
    await session.handle_text(json.dumps({"type": "input", "data": "x" * 5000}))
    assert any(item["type"] == "error" for item in sent)


async def test_ping_and_exit_are_handled(console, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    sent: list = []

    async def capture(payload):
        sent.append(payload)

    session.send = capture
    await session.handle_text(json.dumps({"type": "ping"}))
    assert sent[-1]["type"] == "pong"
    await session.handle_text("not json at all")   # treated as input, not a crash
    assert sent[-1]["type"] == "locked"


async def test_every_command_is_audited(console, free_services, server_row):
    issued = await console.issue(server_row, user_id=MEMBER_ID)
    record = await console._lookup(issued["token"])
    session = ConsoleSession(console, issued["token"], record)
    session.unlocked = True
    await session.run("uptime")
    entries = free_services.repo.db.all(
        "SELECT * FROM audit_log WHERE action = 'console.exec'")
    assert entries
    assert entries[-1]["target"] == server_row["name"]


async def test_purging_removes_expired_tokens_only(console, free_services, server_row):
    fresh = await console.issue(server_row, user_id=MEMBER_ID, minutes=30)
    stale = await console.issue(server_row, user_id=MEMBER_ID, minutes=1)
    free_services.repo.db.write(
        "UPDATE console_tokens SET expires_at = ? WHERE token = ?",
        ((util.utcnow() - timedelta(minutes=5)).isoformat(), stale["token"]),
    )
    removed = await console.purge()
    assert removed >= 1
    assert await console._lookup(fresh["token"]) is not None
    assert await console._lookup(stale["token"]) is None


async def test_console_stats_describe_the_backend(console):
    stats = console.stats()
    assert stats["enabled"] is True
    assert stats["interactive"] is False, "no PTY backend is installed in the test env"
    assert stats["base_url"]


# ── dashboard data ────────────────────────────────────────────────────────────


async def test_the_snapshot_carries_the_whole_cluster(free_services, server_row):
    dashboard = DashboardService(FakeBot(), free_services)
    snapshot = await dashboard.snapshot()
    assert snapshot["branding"]["name"] == "TestCloud"
    assert snapshot["mode"]["value"] == "free"
    assert snapshot["totals"]["nodes"] == 2
    assert snapshot["totals"]["servers"] == 1
    assert snapshot["totals"]["online"] == 2
    assert len(snapshot["nodes"]) == 2
    assert snapshot["health_line"]


async def test_the_snapshot_is_json_serialisable(free_services):
    # The web dashboard ships this straight to the browser; a datetime that the
    # encoder cannot handle turns a 200 into a 500.
    snapshot = await DashboardService(FakeBot(), free_services).snapshot()
    text = util.json_dumps(snapshot)
    assert json.loads(text)["totals"]["nodes"] == 2


async def test_the_snapshot_never_leaks_credentials(free_services):
    await deployed(free_services, user=FakeUser(MEMBER_ID))
    text = util.json_dumps(await DashboardService(FakeBot(), free_services).snapshot())
    for row in free_services.repo.all_servers():
        password = free_services.servers.stored_password(row)
        assert password not in text
    assert "ssh_key" not in text


async def test_the_snapshot_records_the_node_transport(free_services):
    snapshot = await DashboardService(FakeBot(), free_services).snapshot()
    assert snapshot["tailscale_coverage"] == pytest.approx(100.0)
    assert all(node["tailscale"] for node in snapshot["nodes"])


async def test_the_panel_renders_an_embed_with_buttons(free_services):
    panel = DashboardPanel(free_services, FakeBot(), interval=20.0)
    card = await panel.render()
    assert card.title
    assert card.fields, "a dashboard with no fields is not a dashboard"
    assert len(card.fields) <= 25
    assert all(len(field.value) <= 1024 for field in card.fields)
    assert panel.children, "the panel must offer the management buttons"
    labels = {getattr(child, "label", "") or "" for child in panel.children}
    assert "Refresh" in labels or any("SSH" in label for label in labels)


async def test_the_panel_has_no_close_button(free_services):
    panel = DashboardPanel(free_services, FakeBot())
    labels = [str(getattr(child, "label", "") or "") for child in panel.children]
    assert not any("Close" in label for label in labels), \
        "a channel-resident dashboard must not be closable by a passer-by"
