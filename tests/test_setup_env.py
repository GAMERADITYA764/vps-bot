"""
Setup wizard
============

``python -m scripts.setup_env`` is how an operator gets from a fresh clone to a
running bot, so it is tested the way it is used: as a subprocess, against a
throwaway output path, with the real configuration parser as the judge.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import load_config

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / ".env.example"


#: Only the variables a Python subprocess genuinely needs.  Anything the test
#: session exported (an earlier ``load_config`` calls ``load_dotenv``, which
#: writes into ``os.environ``) would otherwise outrank the file under test,
#: because "the environment wins" is the documented precedence.
SAFE_ENVIRONMENT = {
    key: value for key, value in os.environ.items()
    if key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP",
               "SYSTEMROOT", "PYTHONPATH", "PYTHONIOENCODING", "VIRTUAL_ENV")
}


def wizard(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "scripts.setup_env", *args],
        capture_output=True, text=True, cwd=str(ROOT), timeout=180,
        env=SAFE_ENVIRONMENT,
    )


def generate(tmp_path: Path, *args: str) -> Path:
    out = tmp_path / ".env"
    done = wizard("--yes", "--out", str(out), *args)
    assert done.returncode == 0, done.stdout + done.stderr
    assert out.exists()
    return out


# ── the template itself ───────────────────────────────────────────────────────


def test_the_shipped_example_is_a_valid_configuration():
    # A template that the parser rejects would make every quick start fail.
    config = load_config(EXAMPLE, require_token=False)
    assert config.branding.name
    # The free limits are still in the template, so the file supplies them rather
    # than the built-in default falling through.
    assert config.limits.ram_mb == 4096


def test_the_template_ships_no_nodes_and_no_plans():
    """The reason those keys were removed, pinned so they cannot come back.

    ``_plan_lines`` adopts whatever the file produced and ``seed_plans`` then
    refuses with "already has plans — clear them first", so a template that
    shipped plan lines made every fresh install file-owned by accident: the
    dashboard could show the plans but never seed or replace them.  A placeholder
    node was worse — the bot probed a machine that does not exist on first boot.
    """
    text = EXAMPLE.read_text(encoding="utf-8")
    config = load_config(EXAMPLE, require_token=False)
    assert not config.nodes
    assert not config.invite_plans
    assert not config.paid_plans
    gone = ("NODES=", "NODE_DRIVER=", "NODE_USER=", "NODE_REGION=", "NODE_TYPES=",
            "NODE_HEALTH_INTERVAL=", "NODE_HEALTH_TIMEOUT=", "NODE_HEALTH_FAILS=",
            "FREE_PLAN_NAME=", "FREE_EXTRAS=", "INVITE_PLAN_1=", "PAID_PLAN_1=")
    for key in gone:
        assert not re.search(rf"^#?{re.escape(key)}", text, re.M), f"{key} is back"
    # What must survive: command timeouts, SSH options, IPv6, simulated health.
    for key in ("COMMAND_TIMEOUT=", "PROVISIONING_TIMEOUT=", "SSH_KEY_PATH=",
                "IPV6_ENABLED=", "SIMULATED_HEALTH_CHECK=", "FREE_RAM="):
        assert re.search(rf"^{re.escape(key)}", text, re.M), f"{key} was removed"
    # …and the sections still say where the rest went.
    assert "!nodeadmin" in text and "!manageplans" in text


def test_the_example_holds_no_real_secret():
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "DISCORD_TOKEN=\n" in text, "the token line must stay empty"
    assert "SECRET_KEY=\n" in text, "the secret key must stay empty"
    assert not re.search(r"NODE_\w+_API_KEY=[0-9a-f]{16,}", text)


# ── generating ────────────────────────────────────────────────────────────────


def test_a_free_mode_env_is_generated_and_valid(tmp_path):
    path = generate(tmp_path, "--mode", "free")
    config = load_config(path, require_token=False)
    assert config.mode.value == "free"
    assert config.limits.ram_mb == 4096


def test_the_default_wizard_writes_only_what_the_machine_owns(tmp_path):
    """The new contract: .env carries the bot and the web layer, nothing else.

    A fresh install deliberately has *no* nodes and no dashboard-owned overrides:
    those are added afterwards in /admin, which stores them in the database.
    """
    path = generate(tmp_path)
    text = path.read_text(encoding="utf-8")
    config = load_config(path, require_token=False)
    # The two credentials the wizard must mint rather than ask for.
    assert len(config.secret_key) >= 32, "SECRET_KEY should be generated"
    assert len(config.admin_secret) >= 16, "ADMIN_SECRET should be generated"
    assert re.search(r"^ADMIN_SECRET=\S+", text, re.M)
    # No node list at all — not even an empty one — so nothing bogus is probed.
    assert not re.search(r"^NODES=", text, re.M)
    assert not config.nodes
    # Machine-owned web keys are present.
    assert config.web_console_port == 8788
    assert config.admin_session_hours == 12
    # The wizard tells the operator where to go next.
    assert "/admin" in text or "/admin" in _stdout_of(path)


def _stdout_of(path: Path) -> str:
    """Re-run the wizard against an existing file to capture its guidance."""
    done = wizard("--yes", "--out", str(path), "--force")
    return done.stdout


def test_the_full_wizard_still_writes_nodes_plans_and_limits(tmp_path):
    """--full is the file-only deployment path (containers, ansible, pinned git)."""
    path = generate(tmp_path, "--full", "--mode", "invite", "--name", "FullCloud")
    config = load_config(path, require_token=False)
    assert config.branding.name == "FullCloud"
    assert config.mode.value == "invite"
    assert config.nodes, "--full asks for nodes, so one is written"
    assert len(config.invite_plans) == 6
    # …and they are the same six the dashboard seeds, not a private copy of the
    # list that used to live in the template.
    assert [plan.name for plan in config.invite_plans] == [
        "Bronze", "Silver", "Gold", "Platinum", "Diamond", "Obsidian"]


def test_an_invite_mode_env_needs_no_plan_lines(tmp_path):
    """The minimal flow writes no plans, and that must still be a valid file.

    ``load_config`` used to raise "OPERATING_MODE=invite but no invite plans are
    defined", which is exactly what made a template without plan lines unusable.
    The list is left *empty* rather than filled from the built-ins on purpose:
    ``seed_defaults`` and ``set_mode(seed=True)`` both skip a mode that already
    has plans, so a parse-time fallback would stop the database ever being
    seeded.  tests/test_settings.py pins the other half — that seeding an empty
    list yields Bronze…Obsidian.
    """
    out = tmp_path / ".env"
    done = wizard("--yes", "--out", str(out), "--mode", "invite")
    assert done.returncode == 0, done.stdout + done.stderr
    text = out.read_text(encoding="utf-8")
    config = load_config(out, require_token=False)
    assert config.mode.value == "invite"
    assert not re.search(r"^INVITE_PLAN_", text, re.M), "the file owns no plans"
    assert config.invite_plans == [], "and none are invented at parse time"
    assert "seed them in /admin" in done.stdout


def test_a_paid_mode_env_needs_no_plan_lines(tmp_path):
    out = tmp_path / ".env"
    done = wizard("--yes", "--out", str(out), "--mode", "paid")
    assert done.returncode == 0, done.stdout + done.stderr
    config = load_config(out, require_token=False)
    assert config.mode.value == "paid"
    assert not re.search(r"^PAID_PLAN_", out.read_text(encoding="utf-8"), re.M)
    assert config.paid_plans == []
    assert "seed them in /admin" in done.stdout


def test_a_secret_key_is_generated(tmp_path):
    path = generate(tmp_path, "--mode", "free")
    config = load_config(path, require_token=False)
    assert re.fullmatch(r"[0-9a-f]{64}", config.secret_key), "32 bytes of hex"


def test_two_runs_generate_different_secrets(tmp_path):
    first = load_config(generate(tmp_path, "--mode", "free"), require_token=False)
    second_path = tmp_path / "second.env"
    assert wizard("--yes", "--out", str(second_path), "--mode", "free").returncode == 0
    second = load_config(second_path, require_token=False)
    assert first.secret_key != second.secret_key


def test_the_hosting_name_can_be_set_from_the_command_line(tmp_path):
    path = generate(tmp_path, "--mode", "free", "--name", "MyHosting")
    assert load_config(path, require_token=False).branding.name == "MyHosting"


def test_the_generated_file_keeps_the_explanations(tmp_path):
    text = generate(tmp_path, "--mode", "invite").read_text(encoding="utf-8")
    assert "# " in text and "NODES" in text
    assert "Tailscale" in text, "the note about tailnet addressing must survive"
    # The minimal flow writes no plan lines, but it must still say where they went.
    assert not re.search(r"^INVITE_PLAN_\d+=\S", text, re.M)
    assert "!manageplans" in text and "/admin" in text


def test_the_headers_illustration_is_not_written_as_a_second_secret(tmp_path):
    """The header shows the four lines a fresh install needs, as a comment.

    ``render()`` used to treat *any* commented ``KEY=`` as a substitutable key, so
    that illustration came out as live assignments — the generated file carried a
    second ``SECRET_KEY`` and ``ADMIN_SECRET`` up in the explanation, ahead of the
    real ones.  Both copies held the same value so nothing broke visibly, but an
    operator rotating the first copy they found would have been silently ignored:
    the later assignment is the one the parser keeps.
    """
    text = generate(tmp_path, "--mode", "free").read_text(encoding="utf-8")
    for key in ("DISCORD_TOKEN", "BOT_OWNER_ID", "SECRET_KEY", "ADMIN_SECRET"):
        assert len(re.findall(rf"^{key}=", text, re.M)) <= 1, f"{key} written twice"
    # The illustration itself survives, still commented out.
    assert "#      DISCORD_TOKEN=..." in text
    assert "#      SECRET_KEY=..." in text
    assert "#      ADMIN_SECRET=..." in text


def test_no_token_is_invented(tmp_path):
    text = generate(tmp_path, "--mode", "free").read_text(encoding="utf-8")
    assert re.search(r"^DISCORD_TOKEN=$", text, re.MULTILINE)
    done = wizard("--yes", "--out", str(tmp_path / "x.env"), "--mode", "free")
    assert "DISCORD_TOKEN is still empty" in done.stdout


def test_no_comment_is_ever_written_as_a_value(tmp_path):
    # The template documents values with trailing comments.  A value that is
    # *only* a comment (`WEB_CONSOLE_PUBLIC_URL=   # e.g. …`) must stay empty,
    # or the bot starts handing out "# e.g. https://…" as its public URL.
    path = generate(tmp_path, "--mode", "free")
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        raw = line.split("=", 1)[1]
        # `KEY=  # note` is an empty value with a comment; `KEY=# note` is not —
        # dotenv reads the comment as the value, which is the bug being guarded.
        assert not raw.startswith("#"), line
    config = load_config(path, require_token=False)
    assert config.web_console_public_base == ""
    assert config.web_console_host == "127.0.0.1"
    assert config.branding.colour == 0x7C5CFF, "a trailing comment must not break a colour"


def test_an_agent_node_gets_a_key(tmp_path):
    out = tmp_path / ".env"
    # Nodes are only asked for in --full: the default flow leaves them to /admin.
    done = wizard("--yes", "--out", str(out), "--full", "--mode", "free",
                  "--name", "AgentCloud")
    assert done.returncode == 0
    # Rewrite NODES to use the agent driver and regenerate: the wizard must mint
    # a key for it rather than leave the node unusable.
    text = out.read_text(encoding="utf-8").replace(
        "NODES=node1:100.64.0.11:22:ssh", "NODES=node1:100.64.0.11:8790:agent")
    out.write_text(text, encoding="utf-8")
    assert wizard("--yes", "--out", str(out), "--full", "--mode", "free",
                  "--force").returncode == 0
    config = load_config(out, require_token=False)
    assert config.node("node1").api_key, "an agent node without a key cannot be called"


# ── safety ────────────────────────────────────────────────────────────────────


def test_an_existing_env_is_not_clobbered_without_force(tmp_path):
    path = generate(tmp_path, "--mode", "free")
    before = path.read_text(encoding="utf-8")
    done = wizard("--yes", "--out", str(path), "--mode", "paid")
    assert done.returncode == 1
    assert "--force" in done.stdout
    assert path.read_text(encoding="utf-8") == before


def test_force_keeps_a_backup(tmp_path):
    path = generate(tmp_path, "--mode", "free")
    done = wizard("--yes", "--out", str(path), "--mode", "paid", "--force")
    assert done.returncode == 0
    backups = list(tmp_path.glob(".env.backup-*"))
    assert backups, "the old file must be kept"
    assert load_config(path, require_token=False).mode.value == "paid"
    assert load_config(backups[0], require_token=False).mode.value == "free"


def test_regen_keeps_values_the_operator_already_set(tmp_path):
    path = generate(tmp_path, "--mode", "free")
    text = path.read_text(encoding="utf-8").replace(
        "HOSTING_NAME=AtyroCloud", "HOSTING_NAME=KeptName")
    path.write_text(text, encoding="utf-8")
    assert wizard("--yes", "--out", str(path), "--force").returncode == 0
    assert load_config(path, require_token=False).branding.name == "KeptName"


def test_check_only_accepts_a_good_file(tmp_path):
    path = generate(tmp_path, "--mode", "invite")
    done = wizard("--check-only", "--out", str(path))
    assert done.returncode == 0
    assert "valid" in done.stdout


def test_check_only_rejects_a_broken_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text("OPERATING_MODE=nonsense\nNODES=node1:100.64.0.11\n", encoding="utf-8")
    done = wizard("--check-only", "--out", str(path))
    assert done.returncode == 1
    assert "not valid" in done.stdout


def test_check_only_without_a_file_explains(tmp_path):
    done = wizard("--check-only", "--out", str(tmp_path / "missing.env"))
    assert done.returncode == 2
    assert "does not exist" in done.stdout
