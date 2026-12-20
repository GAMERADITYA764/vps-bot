"""
Shared fixtures
===============

Everything here runs against the ``mock`` node driver and a throwaway database
in ``tmp_path``, so the suite needs no Discord token, no SSH, no LXC/KVM and no
network.  That is deliberate: these tests must pass on a laptop, in CI and on a
fresh VPS with nothing installed.

The fixtures mirror what the bot does at boot — ``load_config`` →
``Services(config)`` — so a test that passes means the real bot can do the same
thing.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import util                                    # noqa: E402
from app.config import load_config, set_runtime_overlay  # noqa: E402
from app.drivers import MockDriver                      # noqa: E402
from app.services import Services                       # noqa: E402

OWNER_ID = 111111111111111111
STAFF_ROLE_ID = 222222222222222222
MEMBER_ID = 333333333333333333

ENV_TEMPLATE = """
HOSTING_NAME=TestCloud
HOSTING_TAGLINE=Test tagline.
DEVELOPER=Tester
CREDIT_LINE=Powered by Tester
BOT_VERSION=9.9.9
BRAND_COLOR=0x7C5CFF
ACCENT_COLOR=#4C8DFF
SUCCESS_COLOR=3DDC97
COMMAND_PREFIX=!
OPERATING_MODE={mode}
SECRET_KEY=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
DATABASE_PATH={database}
DATA_DIR={data}
LOG_LEVEL=CRITICAL
NODE_DRIVER=mock
SIMULATED_HEALTH_CHECK=true
SIMULATED_ONLINE_CHANCE=1.0
INVITE_REWARD_PER_JOIN=1
INVITE_BONUS_PER_STAY_HOURS=24
STARTING_INVITES=0
NODE_HEALTH_INTERVAL=60
NODES=node1:100.64.0.11:22:mock:default:lxc+kvm:50:eu-west:fast, node2:node2.tailnet.ts.net:22:mock:default:lxc:0:us-east
FREE_RAM=4GB
FREE_VCPU=2
FREE_DISK=50GB
FREE_PORTS=5
FREE_MAX_SERVERS=2
FREE_MAX_GLOBAL=100
FREE_LIFETIME_DAYS=30
RENEW_DAYS=30
RENEW_WINDOW_DAYS=3
CREATE_COOLDOWN_HOURS=0
NAMING_SCHEME=slug_seq
ALLOWED_VPS_TYPES=lxc,kvm
EXPIRATION_AUTO_SUSPEND=true
EXPIRED_WIPE_DAYS=15
DASHBOARD_ENABLED=true
DASHBOARD_REFRESH=20
DASHBOARD_WEB=true
WEB_CONSOLE_ENABLED=true
WEB_CONSOLE_HOST=127.0.0.1
WEB_CONSOLE_PORT=8799
WEB_CONSOLE_PIN=true
ADMIN_WEB_ENABLED=true
ADMIN_SECRET=test-admin-secret-value
ADMIN_SESSION_HOURS=12
BOT_OWNER_ID={owner}
STAFF_ROLE_ID={staff}
GUILD_ID=
INVITE_PLAN_1=Bronze:3:1:1024:1:15:2:30:22:web_console
INVITE_PLAN_2=Silver:6:1:2048:2:30:3:30:22:web_console snapshots
INVITE_PLAN_3=Gold:12:2:4096:2:60:5:30:22:web_console snapshots live_graphs
INVITE_PLAN_4=Platinum:20:3:8192:4:120:8:45:22:web_console snapshots live_graphs resize
INVITE_PLAN_5=Diamond:35:5:16384:6:200:12:60:22:web_console snapshots live_graphs resize migrate priority_support
INVITE_PLAN_6=Obsidian:60:8:32768:8:400:20:90:22:web_console snapshots live_graphs resize migrate priority_support ipv6 nested_virt lxc+kvm
PAID_PLAN_1=Starter:2.99:1:1024:1:15:2:30:22:web_console
PAID_PLAN_2=Basic:5.99:2:2048:2:30:3:30:22:web_console snapshots
PAID_PLAN_3=Pro:11.99:3:4096:4:60:6:30:22:web_console snapshots live_graphs resize
PAID_PLAN_4=Business:24.99:5:8192:6:120:10:30:22:web_console snapshots live_graphs resize migrate priority_support
PAID_PLAN_5=Enterprise:49.99:10:16384:8:250:20:30:22:web_console snapshots live_graphs resize migrate priority_support ipv6 nested_virt lxc+kvm
{extra}
"""


class FakeUser:
    """The handful of ``discord.User`` attributes the services actually read."""

    def __init__(self, user_id: Any = MEMBER_ID, name: str = "Test Member") -> None:
        self.id = int(user_id)
        self.name = name
        self.display_name = name
        self.global_name = name
        self.mention = f"<@{self.id}>"
        self.roles: list = []
        self.bot = False
        self.created_at = util.utcnow()

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.name


class FakeBot:
    """The attributes the dashboard and web layer read from the bot."""

    latency = 0.042
    guilds: list = []
    users: list = []
    commands: list = []

    def get_channel(self, _channel_id: int) -> None:
        return None

    async def fetch_channel(self, _channel_id: int) -> None:
        return None

    def add_view(self, *_args: Any, **_kwargs: Any) -> None:
        return None


@pytest.fixture
def env_file(tmp_path):
    """Write a ``.env`` for a mode and return its path."""

    def make(mode: str = "free", *, name: str = "test", **overrides: Any) -> Path:
        extra = "\n".join(f"{key}={value}" for key, value in overrides.items())
        path = tmp_path / f"{name}.env"
        path.write_text(ENV_TEMPLATE.format(
            mode=mode,
            database=tmp_path / f"{name}.db",
            data=tmp_path / f"{name}-data",
            owner=OWNER_ID,
            staff=STAFF_ROLE_ID,
            extra=extra,
        ), encoding="utf-8")
        return path

    return make


@pytest.fixture
def config(env_file):
    """A parsed configuration factory: ``config("invite", FOO="bar")``."""

    def make(mode: str = "free", **overrides: Any):
        return load_config(env_file(mode, **overrides), require_token=False)

    return make


@pytest.fixture(autouse=True)
def reset_runtime_overlay():
    """Isolate the dashboard-owned settings between tests.

    ``app.config._RUNTIME_OVERLAY`` is process-global and beats every other
    source, so a test that stores a plan or a node would otherwise change what
    every later test in the session sees.  Clearing it on both sides keeps each
    test on the documented precedence: environment > file > default.
    """
    set_runtime_overlay({})
    yield
    set_runtime_overlay({})


@pytest.fixture
def reset_world():
    """Give every test an empty simulated cluster."""
    MockDriver._world.clear()
    yield MockDriver._world
    MockDriver._world.clear()


@pytest.fixture
async def services(config, reset_world):
    """A live :class:`Services` container factory for one mode.

    Each container gets the health pass the bot runs in ``setup_hook`` before it
    accepts a deployment, so a test never has to remember it.
    """
    made: list = []

    async def make(mode: str = "free", **overrides: Any) -> Services:
        container = Services(config(mode, **overrides))
        await container.cluster.check_all(notify=False)
        made.append(container)
        return container

    yield make
    for container in made:
        await container.stop()


@pytest.fixture
async def free_services(services) -> Services:
    """Free mode, ready to deploy."""
    return await services("free")


@pytest.fixture
async def invite_services(services) -> Services:
    """Invite mode, ready to deploy."""
    return await services("invite")


@pytest.fixture
async def paid_services(services) -> Services:
    """Paid mode, ready to deploy."""
    return await services("paid")


async def deployed(container: Services, *, kind: str = "lxc", os_key: str = "",
                   user: Optional[FakeUser] = None) -> Dict[str, Any]:
    """Deploy one server and return ``{"server": row, "credentials": …}``.

    Shared by several modules because almost every behaviour worth testing needs
    a server that exists first.
    """
    from app.models import Virtualisation
    from app.services import DeploymentRequest

    member = user or FakeUser()
    request = DeploymentRequest(
        user=member,
        kind=Virtualisation.KVM if kind.lower() == "kvm" else Virtualisation.LXC,
        os=os_key,
    )
    return await container.servers.deploy(request)
