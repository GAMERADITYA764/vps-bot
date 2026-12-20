#!/usr/bin/env python3
"""
Setup wizard
============

Turns ``.env.example`` into a working ``.env`` without the operator having to
guess anything: it generates the secrets, asks only the questions that matter,
fills in the rest with defaults, and validates the result before finishing.

.. code-block:: bash

    python -m scripts.setup_env              # interactive
    python -m scripts.setup_env --yes        # accept every default, no prompts
    python -m scripts.setup_env --mode invite --name MyHosting --force

What it asks
------------
1. hosting name, credit line, prefix
2. operating mode (free / invite / paid)
3. the Discord ids — token, owner, staff role, guild, log channel, dashboard
4. nodes: name + Tailscale IP, repeated until you stop
5. free specs and limits
6. plans: the six invite plans or the five paid plans, editable line by line

What it generates
-----------------
``SECRET_KEY``
    32 random bytes, hex.  Encrypts stored server passwords.
``NODE_<NAME>_API_KEY``
    one per node that uses the ``agent`` driver.

It never invents a Discord token and never reads one from anywhere but you.

Safety
------
An existing ``.env`` is left alone unless ``--force`` is given, and even then the
old file is copied to ``.env.backup-<timestamp>`` first.  Values you already set
are offered as the default for each question, so re-running the wizard is a way
to edit one thing without retyping the rest.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import secrets
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EXAMPLE = ROOT / ".env.example"
TARGET = ROOT / ".env"

INVITE_PLAN_COUNT = 6
PAID_PLAN_COUNT = 5

PLAN_FIELDS = ("Name", "Cost", "MaxServers", "RAM(MB)", "vCPU", "Disk(GB)", "Ports",
               "Days", "SSH", "Extras")


# ═════════════════════════════════════════════════════════════════════════════
# Prompts
# ═════════════════════════════════════════════════════════════════════════════


class Answers:
    """Collected answers, with a non-interactive mode that never blocks."""

    def __init__(self, assume_yes: bool, existing: Dict[str, str],
                 target: Optional[Dict[str, str]] = None) -> None:
        self.assume_yes = assume_yes
        #: Template defaults with the operator's file merged over them.
        self.existing = existing
        #: Only what the operator's file said, so a fresh install can be told
        #: apart from one that was already configured.
        self.target: Dict[str, str] = dict(target or {})
        self.values: Dict[str, str] = {}

    def ask(self, key: str, question: str, default: str = "", *,
            secret: bool = False, required: bool = False,
            validate: Optional[Any] = None) -> str:
        fallback = self.existing.get(key, "") or default
        if self.assume_yes:
            self.values[key] = fallback
            return fallback
        prompt = f"  {question}"
        if secret:
            prompt += " (input hidden)"
        prompt += f" [{fallback or '—'}]: " if fallback else ": "
        while True:
            try:
                raw = (getpass(prompt) if secret else input(prompt)).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                raw = ""
            value = raw or fallback
            if not value and required:
                print("     ↳ this one is required.")
                continue
            if validate is not None and value:
                ok, message = validate(value)
                if not ok:
                    print(f"     ↳ {message}")
                    continue
            self.values[key] = value
            return value

    def confirm(self, question: str, default: bool = True) -> bool:
        if self.assume_yes:
            return default
        suffix = "Y/n" if default else "y/N"
        try:
            raw = input(f"  {question} [{suffix}]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return default
        if not raw:
            return default
        return raw in ("y", "yes")


# ═════════════════════════════════════════════════════════════════════════════
# Validators
# ═════════════════════════════════════════════════════════════════════════════


def is_id(value: str) -> Tuple[bool, str]:
    if not re.fullmatch(r"\d{15,25}", value or ""):
        return False, "a Discord id is 15–25 digits (right-click → Copy ID)."
    return True, ""


def optional_id(value: str) -> Tuple[bool, str]:
    return (True, "") if not value else is_id(value)


def is_mode(value: str) -> Tuple[bool, str]:
    if value.lower() not in ("free", "invite", "paid"):
        return False, "choose free, invite or paid."
    return True, ""


def is_node(value: str) -> Tuple[bool, str]:
    parts = [part.strip() for part in value.split(":")]
    if len(parts) < 2:
        return False, "use name:host, e.g. node1:100.64.0.11 (more fields optional)."
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,30}", parts[0]):
        return False, "the node name must be lowercase letters, digits, dot, dash."
    return True, ""


def is_size(value: str) -> Tuple[bool, str]:
    if not re.fullmatch(r"\d+\s*(MB|GB|TB)?", value.strip(), re.IGNORECASE):
        return False, "use a number with an optional unit, e.g. 4GB or 2048MB."
    return True, ""


def is_int(value: str, low: int = 0, high: int = 10 ** 9) -> Tuple[bool, str]:
    try:
        number = int(value)
    except ValueError:
        return False, "use a whole number."
    if not low <= number <= high:
        return False, f"use a number between {low} and {high}."
    return True, ""


def is_prefix(value: str) -> Tuple[bool, str]:
    if not value or len(value) > 8:
        return False, "the prefix is 1–8 characters."
    return True, ""


# ═════════════════════════════════════════════════════════════════════════════
# Reading the template
# ═════════════════════════════════════════════════════════════════════════════


def read_env(path: Path) -> Dict[str, str]:
    """Parse a dotenv file into a dict, ignoring comments and blanks."""
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        key, sep, value = stripped.partition("=")
        if not sep:
            continue
        values[key.strip()] = _strip_inline_comment(value)
    return values


def _strip_inline_comment(value: str) -> str:
    """Drop a trailing ``  # comment`` the way python-dotenv does.

    Quoted values keep everything inside the quotes; unquoted values lose a
    ``#`` that is preceded by whitespace.  Without this, re-running the wizard on
    an ``.env`` built from the commented template would fold the comment into the
    value.
    """
    text = value.strip()
    if text.startswith("#"):
        # `KEY=       # e.g. …` — the value is empty and the rest is a comment.
        # Reading the comment as the value wrote nonsense like
        # `WEB_CONSOLE_PUBLIC_URL=# e.g. https://console.example.com`.
        return ""
    if text[:1] in ("'", '"'):
        quote = text[0]
        end = text.find(quote, 1)
        if end > 0:
            return text[1:end]
        return text.strip(quote)
    match = re.search(r"\s+#", text)
    return (text[:match.start()] if match else text).strip()


def plan_defaults(kind: str) -> List[str]:
    """The plan lines from the template if it has any, else the shared built-ins.

    ``.env.example`` no longer ships plan lines — the dashboard seeds them — so
    this normally returns ``app.settings.DEFAULT_INVITE_PLANS`` /
    ``DEFAULT_PAID_PLANS``: the very lists ``seed_defaults`` stores, so ``--full``
    and the dashboard can no longer disagree about what a default plan is.
    Reading the template first still honours plans an operator put there by hand.
    """
    existing = read_env(EXAMPLE)
    prefix = "INVITE_PLAN_" if kind == "invite" else "PAID_PLAN_"
    count = INVITE_PLAN_COUNT if kind == "invite" else PAID_PLAN_COUNT
    lines = [existing.get(f"{prefix}{index}", "") for index in range(1, count + 1)]
    if all(lines):
        return lines
    # Imported here rather than at module level: app.settings imports app.config,
    # and this script must stay importable without the discord.py stack.
    from app.settings import DEFAULT_INVITE_PLANS, DEFAULT_PAID_PLANS
    return list(DEFAULT_INVITE_PLANS if kind == "invite" else DEFAULT_PAID_PLANS)


def describe_plan(line: str) -> str:
    """One readable sentence for a plan line, so the wizard shows what it means."""
    parts = [part.strip() for part in line.split(":")]
    if len(parts) < 9:
        return "  (not enough fields — expected " + " : ".join(PLAN_FIELDS) + ")"
    name, cost, servers, ram, vcpu, disk, ports, days, ssh = parts[:9]
    extras = parts[9].split("|")[0].strip() if len(parts) > 9 else ""
    ram_text = f"{int(ram) // 1024}GB" if str(ram).isdigit() and int(ram) >= 1024 else f"{ram}MB"
    lifetime = "never expires" if str(days) in ("0", "") else f"renews every {days}d"
    return (f"  {name}: {cost} → {servers} server(s), {ram_text} RAM, {vcpu} vCPU, "
            f"{disk}GB disk, {ports} port(s), {lifetime}, ssh {'yes' if ssh not in ('0', '') else 'no'}"
            + (f", +{extras}" if extras else ""))


# ═════════════════════════════════════════════════════════════════════════════
# The wizard
# ═════════════════════════════════════════════════════════════════════════════


#: Keys the minimal flow deliberately empties.  The admin dashboard owns them.
#: The template no longer ships a NODES line at all, so this now only matters for
#: an operator whose *own* .env has one — that one is carried through untouched
#: instead of being silently dropped.  A fresh install simply has no nodes.
DEFER_TO_DASHBOARD = ("NODES",)


def collect(answers: Answers, *, full: bool = False) -> Dict[str, str]:
    """Ask the questions and return the final key/value map.

    By default only the *machine-owned* keys are asked: the bot's credentials and
    the web layer, including a generated ``ADMIN_SECRET``.  Everything an
    administrator tunes is left to the dashboard, which stores it in the
    database.  ``--full`` also walks identity, mode, nodes, limits and plans for
    a file-only deployment (containers, ansible, a pinned config in git).
    """
    values: Dict[str, str] = {}

    print("\n── 1. The bot " + "─" * 58)
    print("  Create it at https://discord.com/developers/applications and enable both")
    print("  'Message Content Intent' and 'Server Members Intent'.")
    values["DISCORD_TOKEN"] = answers.ask("DISCORD_TOKEN", "Bot token", "", secret=True,
                                          required=True)
    values["BOT_OWNER_ID"] = answers.ask("BOT_OWNER_ID", "Your user id (owner)", "",
                                         validate=optional_id)
    secret = answers.existing.get("SECRET_KEY") or secrets.token_hex(32)
    if not answers.existing.get("SECRET_KEY"):
        print(f"  ↳ generated SECRET_KEY ({len(secret)} characters) — server passwords are "
              f"encrypted with it")
    values["SECRET_KEY"] = secret
    values["DATA_DIR"] = answers.ask("DATA_DIR", "Data directory", "data")
    values["DATABASE_PATH"] = answers.ask("DATABASE_PATH", "Database file",
                                          "data/hosting.db")
    values["LOG_LEVEL"] = answers.ask("LOG_LEVEL", "Log level", "INFO")

    print("\n── 2. People (optional) " + "─" * 49)
    print("  Ids only. Without a staff role or admin ids nobody but the owner can")
    print("  use the staff tools.")
    values["STAFF_ROLE_ID"] = answers.ask("STAFF_ROLE_ID", "Staff role id", "",
                                          validate=optional_id)
    values["ADMIN_IDS"] = answers.ask("ADMIN_IDS", "Extra staff user ids (comma separated)", "")
    values["GUILD_ID"] = answers.ask("GUILD_ID", "Server id (instant slash sync)", "",
                                     validate=optional_id)
    values["LOG_CHANNEL_ID"] = answers.ask("LOG_CHANNEL_ID", "Staff log channel id", "",
                                           validate=optional_id)
    values["DASHBOARD_CHANNEL_ID"] = answers.ask(
        "DASHBOARD_CHANNEL_ID", "Live dashboard channel id", "", validate=optional_id)

    print("\n── 3. Web console & admin dashboard " + "─" * 35)
    print("  One HTTP server serves the members' dashboard, the browser console and")
    print("  /admin — where the mode, plans, nodes and limits are managed.")
    values["WEB_CONSOLE_ENABLED"] = answers.ask("WEB_CONSOLE_ENABLED",
                                                "Enable the browser SSH console?", "false")
    values["WEB_CONSOLE_HOST"] = answers.ask("WEB_CONSOLE_HOST", "Bind address", "127.0.0.1")
    values["WEB_CONSOLE_PORT"] = answers.ask("WEB_CONSOLE_PORT", "Port", "8788",
                                             validate=lambda v: is_int(v, 1, 65535))
    values["WEB_CONSOLE_PUBLIC_URL"] = answers.ask("WEB_CONSOLE_PUBLIC_URL",
                                                   "Public URL (behind a proxy)", "")
    values["WEB_CONSOLE_PIN"] = answers.ask("WEB_CONSOLE_PIN",
                                            "Require a PIN for a console link?", "true")
    values["DASHBOARD_ENABLED"] = answers.ask("DASHBOARD_ENABLED",
                                              "Enable the live Discord dashboard?", "true")
    values["DASHBOARD_REFRESH"] = answers.ask("DASHBOARD_REFRESH",
                                              "Dashboard refresh (seconds)", "20")
    values["DASHBOARD_WEB"] = answers.ask("DASHBOARD_WEB", "Serve the web dashboard?", "true")

    values["ADMIN_WEB_ENABLED"] = answers.ask("ADMIN_WEB_ENABLED",
                                              "Serve the /admin dashboard?", "true")
    admin_secret = answers.existing.get("ADMIN_SECRET") or secrets.token_urlsafe(24)
    if not answers.existing.get("ADMIN_SECRET"):
        print(f"  ↳ generated ADMIN_SECRET ({len(admin_secret)} characters)")
        if not answers.assume_yes:
            print(f"     {admin_secret}")
            print("     keep it: this is how you sign in to /admin. It is written to .env.")
    values["ADMIN_SECRET"] = admin_secret
    values["ADMIN_SESSION_HOURS"] = answers.ask("ADMIN_SESSION_HOURS",
                                                "Admin session length (hours)", "12",
                                                validate=lambda v: is_int(v, 1, 720))

    if not full:
        # The dashboard owns these.  A fresh install gets no node list at all, so
        # the bot does not probe a machine that does not exist; a node the
        # operator already put in their own .env is carried through.
        for key in DEFER_TO_DASHBOARD:
            values[key] = answers.target.get(key, "")
        for key in list(answers.existing):
            if key.endswith("_API_KEY") and key.startswith("NODE_"):
                values[key] = answers.existing[key]
        print("\n── Done " + "─" * 63)
        print("  That is everything .env needs. Next, start the bot and configure it:")
        print("")
        print("      python -m app.main --check      # validate this file")
        print("      python -m app.main              # run it")
        print("")
        print("  Then open the admin dashboard and set the rest — no restart needed:")
        host = values.get("WEB_CONSOLE_HOST") or "127.0.0.1"
        shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
        url = values.get("WEB_CONSOLE_PUBLIC_URL") or \
            f"http://{shown}:{values.get('WEB_CONSOLE_PORT') or '8788'}"
        print(f"      {url.rstrip('/')}/admin")
        print("")
        print("      • Nodes    add each VPS by its Tailscale IP")
        print("      • Mode     free, invite or paid")
        print("      • Plans    seed the defaults, then rename and resize them")
        print("      • Settings limits, lifetime, branding, palette")
        print("")
        print("  The same thing is available in Discord: !adminsettings")
        print("  (run --full to write nodes, plans and limits into this file instead)")
        return values

    print("\n── 4. Identity " + "─" * 57)
    values["HOSTING_NAME"] = answers.ask("HOSTING_NAME", "Hosting name", "AtyroCloud")
    values["HOSTING_TAGLINE"] = answers.ask("HOSTING_TAGLINE", "Tagline",
                                            "Deploy a server in seconds.")
    values["DEVELOPER"] = answers.ask("DEVELOPER", "Developer name", "Gamer_Aditya764")
    values["CREDIT_LINE"] = answers.ask("CREDIT_LINE", "Credit line on every embed",
                                        "Powered by Gamer_Aditya764")
    values["BOT_VERSION"] = answers.ask("BOT_VERSION", "Version", "1.0.0")
    values["COMMAND_PREFIX"] = answers.ask("COMMAND_PREFIX", "Command prefix", "!",
                                           validate=is_prefix)

    print("\n── 5. Mode " + "─" * 62)
    print("  free    members deploy directly with the specs from step 7")
    print("  invite  members earn invites and claim one of 6 plans")
    print("  paid    members buy one of 5 plans, staff approves the order")
    values["OPERATING_MODE"] = answers.ask("OPERATING_MODE", "Operating mode", "free",
                                           validate=is_mode).lower()

    print("\n── 6. Nodes " + "─" * 61)
    print("  The bot reaches nodes over Tailscale, so no public IPv4 is needed.")
    print("  On each node:  curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up")
    print("  Then use the address from:  tailscale ip -4")
    print("  Format: name:host[:port:driver:group:types:max:region]")
    nodes: List[str] = []
    default_nodes = answers.existing.get("NODES", "")
    if default_nodes:
        nodes = [part.strip() for part in default_nodes.split(",") if part.strip()]
    # Each node is asked under its own throwaway key so an existing NODES line is
    # offered as the current list rather than appended to it a second time.
    index = len(nodes) + 1
    while True:
        shown = ", ".join(nodes) if nodes else "none yet"
        raw = answers.ask(f"__node{index}", f"Node ({shown}) — blank to finish", "",
                          validate=is_node)
        if not raw:
            break
        nodes.append(raw)
        index += 1
        if answers.assume_yes:
            break
    if not nodes:
        nodes = ["node1:100.64.0.11:22:ssh:default:lxc+kvm:50:eu-west"]
        print("  ↳ no nodes given; using a placeholder you must edit later.")
    values["NODES"] = ", ".join(nodes)
    values["NODE_DRIVER"] = answers.ask("NODE_DRIVER", "Default driver", "ssh")
    values["NODE_USER"] = answers.ask("NODE_USER", "SSH user on the nodes", "root")
    values["NODE_HEALTH_INTERVAL"] = answers.ask("NODE_HEALTH_INTERVAL",
                                                 "Health check every (seconds)", "60")
    simulated_default = answers.existing.get("SIMULATED_HEALTH_CHECK", "true")
    values["SIMULATED_HEALTH_CHECK"] = answers.ask(
        "SIMULATED_HEALTH_CHECK", "Simulate health checks? (true until real nodes answer)",
        simulated_default)

    agent_nodes = [node for node in nodes
                   if (node.split(":")[3:4] or [values["NODE_DRIVER"]])[0] == "agent"]
    for node in agent_nodes:
        name = node.split(":")[0]
        key_name = f"NODE_{name.upper().replace('-', '_')}_API_KEY"
        if not answers.existing.get(key_name):
            values[key_name] = secrets.token_hex(32)
            print(f"  ↳ generated {key_name}")
        else:
            values[key_name] = answers.existing[key_name]

    print("\n── 7. Free specs & limits " + "─" * 45)
    values["FREE_RAM"] = answers.ask("FREE_RAM", "RAM per server", "4GB", validate=is_size)
    values["FREE_VCPU"] = answers.ask("FREE_VCPU", "vCPU per server", "2")
    values["FREE_DISK"] = answers.ask("FREE_DISK", "Disk per server", "50GB", validate=is_size)
    values["FREE_PORTS"] = answers.ask("FREE_PORTS", "Port forwards per member", "5")
    values["FREE_MAX_SERVERS"] = answers.ask("FREE_MAX_SERVERS", "Servers per member", "2")
    values["FREE_MAX_GLOBAL"] = answers.ask("FREE_MAX_GLOBAL", "Servers across the hosting",
                                            "100")
    values["FREE_LIFETIME_DAYS"] = answers.ask("FREE_LIFETIME_DAYS",
                                               "Lifetime in days (0 = never)", "30")
    values["NAMING_SCHEME"] = answers.ask("NAMING_SCHEME", "Naming (slug_seq or brand_seq)",
                                          "slug_seq")

    print("\n── 8. Plans " + "─" * 61)
    mode = values["OPERATING_MODE"]
    if mode == "invite":
        kind, count, label = "invite", INVITE_PLAN_COUNT, "invite cost"
    elif mode == "paid":
        kind, count, label = "paid", PAID_PLAN_COUNT, "price"
    else:
        kind, count, label = "", 0, ""
    if kind:
        prefix = "INVITE_PLAN_" if kind == "invite" else "PAID_PLAN_"
        print(f"  {count} {kind} plans. Fields: " + " : ".join(PLAN_FIELDS))
        print(f"  Field 2 is the {label}. Press Enter to keep a line as it is.")
        defaults = plan_defaults(kind)
        for index in range(count):
            key = f"{prefix}{index + 1}"
            default = answers.existing.get(key) or defaults[index]
            print(describe_plan(default))
            line = answers.ask(key, f"{key}", default)
            values[key] = line
            print(describe_plan(line))
    else:
        print("  free mode has no plans — the specs above are the tier.")
    return values


# ═════════════════════════════════════════════════════════════════════════════
# Writing
# ═════════════════════════════════════════════════════════════════════════════


def render(template: str, values: Dict[str, str]) -> str:
    """Replace the value of every key we collected, keeping all comments."""
    lines: List[str] = []
    seen: set = set()
    for line in template.splitlines():
        stripped = line.strip()
        commented = stripped.startswith("#")
        after_hash = stripped[1:] if commented else stripped
        body = after_hash.strip()
        # A commented line counts as a key only when the name sits flush against
        # the `#`.  `#NODE_X_API_KEY=` documents a real spelling and must be
        # uncommented once a value exists, but the header's indented illustration
        # (`#      SECRET_KEY=…`) is prose: substituting it wrote a *second* live
        # SECRET_KEY and ADMIN_SECRET into the middle of the explanation, and an
        # operator who rotated the first copy they found was silently ignored,
        # because the later assignment is the one that wins.
        flush = not after_hash[:1].isspace()
        match = re.match(r"([A-Z0-9_]+)\s*=(.*)$", body)
        if match and match.group(1) in values and (not commented or flush):
            key = match.group(1)
            seen.add(key)
            value = str(values[key] or "")
            if value.startswith("#"):        # never write a comment as a value
                value = ""
            new = f"{key}={value}"
            # Keep an inline comment that followed the value.
            trailing = re.search(r"\s{2,}(#.*)$", match.group(2))
            if trailing and not value:
                new += "  " + trailing.group(1)
            # A commented-out template line (``#NODE_NODE1_API_KEY=``) documents
            # the spelling; once there is a real value for it, it must be written
            # uncommented or the setting silently does nothing.
            lines.append(("#" + new) if (commented and not values[key]) else new)
        else:
            lines.append(line)
    # Anything collected that the template does not mention is appended.
    missing = [(key, value) for key, value in values.items() if key not in seen and value]
    if missing:
        lines.append("")
        lines.append("# ── added by scripts/setup_env.py ──")
        for key, value in missing:
            lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


def write_env(path: Path, text: str, *, force: bool) -> bool:
    if path.exists() and not force:
        print(f"\n⛔ {path} already exists. Re-run with --force to overwrite it "
              f"(a backup is kept).")
        return False
    if path.exists():
        backup = path.with_name(f".env.backup-{int(time.time())}")
        shutil.copy2(path, backup)
        print(f"  ↳ kept the old file as {backup.name}")
    path.write_text(text, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return True


def validate(path: Path) -> int:
    """Load the written file with the real parser and report problems."""
    try:
        from app.config import ConfigError, load_config

        config = load_config(path, require_token=False)
    except ConfigError as exc:
        print(f"\n⛔ The new .env is not valid yet:\n\n   {exc}\n")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"\n⛔ Could not read the new .env: {type(exc).__name__}: {exc}\n")
        return 1
    print(f"\n✅ .env is valid: {config.branding.name} • {config.mode.label} • "
          f"{len(config.nodes)} node(s)")
    if config.mode.value == "invite":
        names = ", ".join(p.name for p in config.invite_plans)
        print(f"   invite plans: {names}" if names else
              "   invite plans: none in this file — seed them in /admin → 📦 Plans")
    elif config.mode.value == "paid":
        names = ", ".join(p.name for p in config.paid_plans)
        print(f"   paid plans: {names}" if names else
              "   paid plans: none in this file — seed them in /admin → 📦 Plans")
    if not config.token:
        print("   ⚠️  DISCORD_TOKEN is still empty — the bot cannot connect without it.")
    tailscale = sum(1 for node in config.nodes if node.is_tailscale)
    print(f"   nodes on Tailscale: {tailscale}/{len(config.nodes)}")
    return 0


# ═════════════════════════════════════════════════════════════════════════════
# Entry point
# ═════════════════════════════════════════════════════════════════════════════


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="setup_env",
        description="Build a working .env from .env.example. By default only the "
                    "bot's own credentials and the web layer are written; the mode, "
                    "nodes, plans, limits and branding are managed afterwards in the "
                    "admin dashboard (/admin) or with !adminsettings.")
    parser.add_argument("--yes", "-y", action="store_true",
                        help="Accept every default without prompting")
    parser.add_argument("--force", "-f", action="store_true",
                        help="Overwrite an existing .env (a backup is kept)")
    parser.add_argument("--mode", choices=["free", "invite", "paid"], default="",
                        help="Set OPERATING_MODE without prompting")
    parser.add_argument("--name", default="", help="Set HOSTING_NAME without prompting")
    parser.add_argument("--out", default="", help="Write somewhere other than .env")
    parser.add_argument("--check-only", action="store_true",
                        help="Validate the existing .env and exit")
    parser.add_argument("--full", action="store_true",
                        help="Also ask for identity, mode, nodes, limits and plans, writing "
                             "them into .env instead of leaving them to the admin dashboard")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    target = Path(args.out) if args.out else TARGET

    if args.check_only:
        if not target.exists():
            print(f"⛔ {target} does not exist. Run the wizard first.")
            return 2
        return validate(target)

    if not EXAMPLE.exists():
        print(f"⛔ {EXAMPLE} is missing — cannot build a .env without the template.")
        return 2

    # The template supplies the recommended defaults; an existing .env wins over
    # it, so re-running the wizard edits one value without retyping the rest.
    target_values = read_env(target)
    existing = read_env(EXAMPLE)
    existing.update(target_values)
    if args.mode:
        existing["OPERATING_MODE"] = args.mode
    if args.name:
        existing["HOSTING_NAME"] = args.name

    print("═" * 72)
    print("  VPS hosting bot — .env setup")
    print("═" * 72)
    if args.full:
        print("  full mode: nodes, plans and limits go into .env as well.")
    else:
        print("  writing only what the machine owns: the bot and the web layer.")
        print("  mode, nodes, plans, limits and branding are set afterwards in /admin.")
    if args.yes:
        print("  non-interactive: taking every default.")

    answers = Answers(args.yes, existing, target_values)
    try:
        asked = collect(answers, full=args.full)
    except KeyboardInterrupt:
        print("\nCancelled — nothing was written.")
        return 130

    # The wizard only asks about the machine-owned keys now, but ``render``
    # rebuilds the whole file from the template.  Carrying the operator's current
    # values forward means re-running it never discards a key it did not ask
    # about — a plan list, a palette, a node they typed into .env by hand.
    carry = {key: value for key, value in existing.items()
             if not key.startswith("__node") and value != ""}
    values = {**carry, **asked}

    template = EXAMPLE.read_text(encoding="utf-8")
    text = render(template, values)
    if not write_env(target, text, force=args.force or not target.exists()):
        return 1
    print(f"\n  ↳ wrote {target}")
    return validate(target)


if __name__ == "__main__":
    raise SystemExit(main())
