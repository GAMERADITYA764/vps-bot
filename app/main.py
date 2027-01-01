"""
Entry point
===========

``python -m app.main`` — or, once installed, ``vps-bot``.

What it does, in order:

1. parses the command line,
2. sets up logging (stdout plus a rotating file under ``data/logs``),
3. loads and **validates** ``.env`` — a bad plan line or a missing mode stops
   the bot here with a readable message instead of halfway through a deploy,
4. runs a preflight check (token, secret key, nodes, data directory, intents),
5. prints a startup banner showing exactly what will happen,
6. connects and hands over to :class:`app.bot.HostingBot`.

Useful flags
------------
``--check`` / ``--validate``
    Load the configuration, print the report, exit.  Nothing is connected.
``--selftest``
    Assemble the *entire* bot offline — services, every cog, the help registry,
    the live dashboard render — using the ``mock`` node driver, then report.
    This is the fastest way to prove an ``.env`` works before a real deploy.
``--mode invite|free|paid``
    Override ``OPERATING_MODE`` for this run only (handy for trying a mode).
``--env path``
    Read a different settings file.
``--no-web``
    Skip the web console / dashboard HTTP server.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

LOGGER = logging.getLogger("main")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BANNER = r"""
 ██╗   ██╗██████╗ ███████╗      ██████╗  ██████╗ ████████╗
 ██║   ██║██╔══██╗██╔════╝      ██╔══██╗██╔═══██╗╚══██╔══╝
 ██║   ██║██████╔╝███████╗█████╗██████╔╝██║   ██║   ██║
 ╚██╗ ██╔╝██╔═══╝ ╚════██║╚════╝██╔══██╗██║   ██║   ██║
  ╚████╔╝ ██║     ███████║      ██████╔╝╚██████╔╝   ██║
   ╚═══╝  ╚═╝     ╚══════╝      ╚═════╝  ╚═════╝    ╚═╝
"""


# ═════════════════════════════════════════════════════════════════════════════
# Logging
# ═════════════════════════════════════════════════════════════════════════════


def setup_logging(level: str = "INFO", log_dir: Optional[Path] = None) -> None:
    """Console + rotating file logging, quiet about library noise."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    for handler in list(root.handlers):
        root.removeHandler(handler)

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)-18s %(message)s", "%H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.addHandler(console)

    if log_dir is not None:
        with contextlib.suppress(OSError):
            log_dir.mkdir(parents=True, exist_ok=True)
            from logging.handlers import RotatingFileHandler

            file_handler = RotatingFileHandler(
                log_dir / "bot.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
            file_handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)-7s %(name)-18s %(message)s"))
            root.addHandler(file_handler)

    for noisy in ("discord", "discord.http", "discord.gateway", "aiohttp.access",
                  "asyncio", "discord.client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ═════════════════════════════════════════════════════════════════════════════
# Command line
# ═════════════════════════════════════════════════════════════════════════════


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="vps-bot",
        description="Discord VPS hosting bot — LXC + KVM over Tailscale.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Configuration lives in .env; run `python -m app.main --check` to validate it.",
    )
    parser.add_argument("--env", default="", help="Path to a settings file (default: .env)")
    parser.add_argument("--mode", choices=["free", "invite", "paid"], default="",
                        help="Override OPERATING_MODE for this run")
    parser.add_argument("--prefix", default="", help="Override COMMAND_PREFIX for this run")
    parser.add_argument("--check", "--validate", dest="check", action="store_true",
                        help="Validate the configuration and exit")
    parser.add_argument("--selftest", action="store_true",
                        help="Assemble the whole bot offline with mock nodes, then exit")
    parser.add_argument("--web-only", action="store_true",
                        help="Serve the web dashboard + console without connecting to Discord")
    parser.add_argument("--host", default="", help="Bind address for --web-only (default: .env)")
    parser.add_argument("--port", type=int, default=0, help="Port for --web-only (default: .env)")
    parser.add_argument("--no-web", action="store_true",
                        help="Do not start the web console / dashboard server")
    parser.add_argument("--log-level", default="", help="DEBUG, INFO, WARNING or ERROR")
    parser.add_argument("--version", action="store_true", help="Print the version and exit")
    return parser.parse_args(list(argv) if argv is not None else None)


# ═════════════════════════════════════════════════════════════════════════════
# Configuration
# ═════════════════════════════════════════════════════════════════════════════


def load(args: argparse.Namespace, *, require_token: bool = True) -> Any:
    """Load ``.env`` into a :class:`~app.config.Config`, applying CLI overrides."""
    from app.config import load_config

    if args.mode:
        os.environ["OPERATING_MODE"] = args.mode
    if args.prefix:
        os.environ["COMMAND_PREFIX"] = args.prefix
    if args.no_web:
        os.environ["WEB_CONSOLE_ENABLED"] = "false"
        os.environ["DASHBOARD_WEB"] = "false"
    if args.web_only:
        # Serving pages needs neither a token nor a real node.
        os.environ["DASHBOARD_WEB"] = "true"
        os.environ.setdefault("NODE_DRIVER", "mock")
        os.environ.setdefault("SIMULATED_HEALTH_CHECK", "true")
        if args.host:
            os.environ["WEB_CONSOLE_HOST"] = args.host
        if args.port:
            os.environ["WEB_CONSOLE_PORT"] = str(args.port)
    if args.selftest:
        # Offline assembly must never touch a real node or a real gateway.
        os.environ.setdefault("NODE_DRIVER", "mock")
        os.environ.setdefault("SIMULATED_HEALTH_CHECK", "true")
        os.environ.setdefault("WEB_CONSOLE_ENABLED", "false")
        os.environ.setdefault("DASHBOARD_WEB", "false")
    return load_config(Path(args.env) if args.env else None, require_token=require_token)


def preflight(config: Any) -> List[str]:
    """Return a list of human-readable problems that block a real start."""
    problems: List[str] = []
    if not config.token:
        problems.append(
            "DISCORD_TOKEN is missing. Create a bot at "
            "https://discord.com/developers/applications, copy its token into .env.")
    if not config.secret_key:
        problems.append(
            "SECRET_KEY is missing. Passwords are stored encrypted with it — generate one "
            "with `python -m app.main --selftest` output or `openssl rand -hex 32`.")
    # An empty cluster is *not* fatal any more: nodes are added from the admin
    # dashboard (or `!nodeadmin`) into the database, so the bot must be able to
    # boot with nothing but its own credentials and be configured afterwards.
    if not config.data_dir.exists():
        try:
            config.data_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            problems.append(f"DATA_DIR {config.data_dir} is not writable: {exc}")
    return problems


def warnings_for(config: Any) -> List[str]:
    """Non-fatal notes worth printing before the bot connects."""
    notes: List[str] = []
    if not config.owner_id:
        notes.append("BOT_OWNER_ID is not set — owner-only commands will refuse everybody.")
    if not config.staff_role_id and not config.admin_ids:
        notes.append("Neither STAFF_ROLE_ID nor ADMIN_IDS is set — nobody can use the "
                     "staff panel.")
    if not config.log_channel_id:
        notes.append("LOG_CHANNEL_ID is not set — staff events are not logged anywhere.")
    if config.cluster.simulated_health:
        notes.append("SIMULATED_HEALTH_CHECK=true — node states are simulated. Set it to "
                     "false once real nodes are reachable.")
    non_tailscale = [node.name for node in config.nodes if not node.is_tailscale]
    if non_tailscale:
        notes.append(f"Node(s) not on a Tailscale address: {', '.join(non_tailscale)} — "
                     f"they will need a routable IP.")
    if not config.dashboard_channel_id:
        notes.append("DASHBOARD_CHANNEL_ID is not set — the live dashboard has no channel. "
                     "Use `!dashboard here` in the channel you want.")
    if config.web_console_enabled and config.web_console_host in ("0.0.0.0",) \
            and not config.web_console_public_base:
        notes.append("The web console is bound to 0.0.0.0 with no public URL — put a "
                     "reverse proxy with TLS in front of it.")
    if not config.nodes:
        notes.append("No nodes yet — the cluster is empty, so nobody can deploy. Add one "
                     "in the admin dashboard (/admin → Nodes) or with `!nodeadmin`; it is "
                     "stored in the database and needs no restart.")
    if config.admin_web_enabled and not config.admin_secret:
        notes.append("ADMIN_SECRET is not set — /admin is not served and the web "
                     "configuration dashboard stays closed. Generate one with "
                     "`python -m scripts.setup_env` or `openssl rand -hex 24`.")
    return notes


def print_report(config: Any, problems: Sequence[str], notes: Sequence[str]) -> None:
    """The startup banner: exactly what this configuration will do."""
    from app import theme, util

    print(BANNER)
    print(f"  {config.branding.name} v{config.branding.version}")
    print(f"  {config.branding.credit}")
    print()
    rows = [
        ("mode", f"{config.mode.emoji} {config.mode.label}"),
        ("prefix", repr(config.prefix)),
        ("nodes", f"{len(config.nodes)}"),
        ("tailscale", f"{sum(1 for n in config.nodes if n.is_tailscale)}/{len(config.nodes)}"),
        ("driver", config.cluster.default_driver),
        ("health", f"every {config.cluster.health_interval}s "
                   f"({'simulated' if config.cluster.simulated_health else 'live'})"),
        ("naming", config.naming_scheme),
        ("free limits", f"{util.mb_to_text(config.limits.ram_mb)} RAM • "
                        f"{config.limits.vcpu} vCPU • {config.limits.disk_gb} GB • "
                        f"{config.limits.max_servers_per_user} server(s)"),
        ("database", str(config.database_path)),
        ("dashboard", f"{'channel ' + str(config.dashboard_channel_id) if config.dashboard_channel_id else 'not placed'}"
                      f" • refresh {config.dashboard_refresh}s"),
        ("web console", "enabled" if config.web_console_enabled else "disabled"),
    ]
    if config.mode.value == "invite":
        rows.append(("invite plans", f"{len(config.invite_plans)} — "
                     + ", ".join(f"{p.name}({p.cost})" for p in config.invite_plans)))
    elif config.mode.value == "paid":
        rows.append(("paid plans", f"{len(config.paid_plans)} — "
                     + ", ".join(f"{p.name}({p.price:g})" for p in config.paid_plans)))
    width = max(len(key) for key, _ in rows)
    for key, value in rows:
        print(f"  {key.ljust(width)}  {value}")
    print()
    if config.nodes:
        print("  nodes")
        for node in config.nodes:
            print(f"    • {node.name:<12} {node.host:<22} {node.spec.types_label:<10} "
                  f"{node.driver:<6} {'tailscale' if node.is_tailscale else 'lan'}")
        print()
    for note in notes:
        print(f"  ⚠️  {note}")
    if notes:
        print()
    for problem in problems:
        print(f"  ⛔ {problem}")
    if problems:
        print()
    _ = theme.DEFAULT_THEME  # imported for the util helpers above


# ═════════════════════════════════════════════════════════════════════════════
# Self test
# ═════════════════════════════════════════════════════════════════════════════


async def selftest(config: Any) -> int:
    """Assemble the whole bot offline and report.  Returns a process exit code."""
    from app.bot import HostingBot
    from app.services import Services
    from app.views.dashboard import dashboard_embed

    print("  assembling…")
    services = Services(config)
    bot = HostingBot(config, services=services)
    failures: List[str] = []

    try:
        await bot.setup_hook()
    except Exception as exc:  # noqa: BLE001 - the point is to report anything
        LOGGER.exception("setup_hook failed")
        failures.append(f"setup_hook: {exc}")

    report: Dict[str, Any] = bot.load_report or {}
    loaded = report.get("loaded", [])
    print(f"  cogs        {len(loaded)} — "
          + ", ".join(f"{item['cog']}({item['commands']}+{item['slash']}s)" for item in loaded))
    print(f"  prefix cmds {len(bot.commands)}")
    with contextlib.suppress(Exception):
        print(f"  slash cmds  {len(bot.tree.get_commands())}")
    print(f"  hidden      {len(report.get('hidden', []))} command(s) of other modes"
          + (f": {', '.join(report['hidden'])}" if report.get("hidden") else ""))
    print(f"  help        {len(bot.help_registry)} entries, categories "
          + ", ".join(f"{name}:{count}" for name, count in
                      bot.help_registry.categories(mode=config.mode)))

    for label, mode in (("free", "free"), ("invite", "invite"), ("paid", "paid")):
        visible = [entry.name for entry in bot.help_registry.entries(
            mode=__import__("app.config", fromlist=["HostingMode"]).HostingMode(mode))]
        others = {
            "free": ["invites", "claim", "orders"],
            "invite": ["tier"],
            "paid": ["invites", "claim", "tier"],
        }[label]
        leaked = [name for name in others if name in visible]
        print(f"  mode {label:<7} {len(visible):>3} visible entries"
              + (f"  ⛔ leaked: {leaked}" if leaked else "  ✅ no other-mode entries"))
        if leaked:
            failures.append(f"mode {label} leaked {leaked}")

    try:
        card = await dashboard_embed(services, bot=bot)
        print(f"  dashboard   renders {len(card.fields)} field(s), "
              f"{len(card.description or '')} chars")
    except Exception as exc:  # noqa: BLE001 - a selftest must report, not hide
        LOGGER.exception("dashboard render failed")
        failures.append(f"dashboard: {type(exc).__name__}: {exc}")

    try:
        overview = services.nodes.overview()
        print(f"  cluster     {overview['online']}/{overview['total_nodes']} online • "
              f"{overview['servers']} server(s) • {overview['health_line']}")
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("overview failed")
        failures.append(f"overview: {type(exc).__name__}: {exc}")

    try:
        entitlement = services.entitlements.for_user(1, username="selftest")
        print(f"  entitlement {entitlement.plan.name}: {entitlement.specs_line()}")
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("entitlement failed")
        failures.append(f"entitlement: {type(exc).__name__}: {exc}")

    with contextlib.suppress(Exception):
        await bot.close()

    print()
    if failures:
        print(f"  ⛔ selftest FAILED ({len(failures)})")
        for item in failures:
            print(f"     - {item}")
        return 1
    print("  ✅ selftest passed — this configuration assembles cleanly")
    return 0


# ═════════════════════════════════════════════════════════════════════════════
# Run
# ═════════════════════════════════════════════════════════════════════════════


async def serve_web(config: Any) -> int:
    """Serve the web dashboard and console with no Discord connection.

    Useful for checking the look of the dashboard, for a status page on a LAN,
    and for development.  The cluster health loop runs, so node states move.
    """
    from app.dashboard import DashboardService
    from app.services import Services
    from app.webconsole import WebConsole

    services = Services(config)
    services.start()

    class _Offline:
        """The two attributes the web layer reads from the bot."""

        latency = 0.0
        guilds: List[Any] = []
        users: List[Any] = []
        commands: List[Any] = []

        def get_channel(self, _channel_id: int) -> None:
            return None

        def add_view(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    holder = _Offline()
    dashboard = DashboardService(holder, services)
    console = WebConsole(services, config)
    console.dashboard = dashboard
    services.web_console = console
    if not await console.start():
        print("⛔ the web server could not start (is aiohttp installed, "
              "is the port free?)", file=sys.stderr)
        await services.stop()
        return 2
    print(f"  🌐 dashboard  {console.base_url}/dashboard")
    print(f"  🌐 admin      {console.base_url}/admin"
          + ("" if console.admin and console.admin.enabled
             else "   (needs ADMIN_SECRET in .env)"))
    print(f"  🌐 api        {console.base_url}/api/cluster")
    print(f"  🌐 health     {console.base_url}/healthz")
    print("  press Ctrl+C to stop")
    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await console.stop()
        await services.stop()
    return 0


def run(args: argparse.Namespace) -> int:
    from app.config import ConfigError

    checking = args.check or args.selftest or args.web_only
    try:
        config = load(args, require_token=not checking)
    except ConfigError as exc:
        print(f"\n⛔ Your .env is not usable yet:\n\n   {exc}\n", file=sys.stderr)
        return 2

    setup_logging(args.log_level or config.log_level, config.data_dir / "logs")
    problems = [] if checking else preflight(config)
    notes = warnings_for(config)
    print_report(config, problems, notes)

    if args.check:
        return 1 if problems else 0
    if args.selftest:
        return asyncio.run(selftest(config))
    if args.web_only:
        return asyncio.run(serve_web(config))
    if problems:
        print("Fix the items marked ⛔ above and start again.", file=sys.stderr)
        return 2

    from app.bot import HostingBot

    bot = HostingBot(config)
    try:
        bot.run(config.token, log_handler=None)
    except discord_login_error() as exc:  # type: ignore[misc]
        print(f"\n⛔ Discord refused the connection:\n\n   {exc}\n", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0
    return 0


def discord_login_error() -> Any:
    """Import Discord's login errors lazily so ``--check`` works without them."""
    import discord

    return (discord.LoginFailure, discord.PrivilegedIntentsRequired, discord.HTTPException)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.version:
        from app import __version__

        print(f"vps-bot {__version__}")
        return 0
    try:
        return run(args)
    except Exception as exc:  # noqa: BLE001 - last-resort report
        LOGGER.exception("fatal")
        print(f"\n⛔ {type(exc).__name__}: {exc}\n", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
