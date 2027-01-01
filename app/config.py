"""
Configuration
=============

Every knob of the hosting bot lives in ``.env``.  Nothing about the deployment
is hard-coded: the hosting name, the operating mode, the nodes that make up the
cluster, the invite/paid plans and the default specs for free servers all come
from the environment.

The module is deliberately *strict*.  A typo in a node list or a plan that is
missing a limit is a configuration bug that would otherwise surface three weeks
later as a half-created server, so :func:`load_config` validates the file and
raises :class:`ConfigError` with a precise message pointing at the offending
line.

Layout of the settings file (see ``.env.example`` for a copy-pasteable version)::

    # ── identity ─────────────────────────────────────────────
    HOSTING_NAME=MyHosting
    BOT_OWNER_ID=123456789012345678
    STAFF_ROLE_ID=123456789012345678
    OPERATING_MODE=free

    # ── cluster (one entry per node) ─────────────────────────
    NODES=node1:100.64.0.11:22:...
    NODE_<NAME>_API_KEY=...

    # ── plans (only the active mode's plans are used) ────────
    INVITE_PLAN_1=Bronze:5:...
    PAID_PLAN_1=Starter:3.99:...
"""

from __future__ import annotations

import logging
import os
import re
import socket
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:  # python-dotenv is optional; a plain environment works just as well.
    from dotenv import dotenv_values, load_dotenv
except Exception:  # pragma: no cover - exercised only without dotenv
    dotenv_values = None  # type: ignore[assignment]

    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:  # type: ignore[misc]
        return False


LOGGER = logging.getLogger("config")

# Repository root (``app/config.py`` -> ``app/`` -> repo root).
ROOT_DIR = Path(__file__).resolve().parent.parent

DEFAULT_BRAND = "Powered by Gamer_Aditya764"
DEFAULT_COMMAND_PREFIX = "!"

# The three ways the hosting can sell capacity.  Only the mode named in
# ``OPERATING_MODE`` exposes its commands and plans; the other two stay hidden.
OPERATING_MODES: Tuple[str, ...] = ("free", "invite", "paid", "hybrid")

# Virtualisation back-ends a node can offer.
VPS_TYPES: Tuple[str, ...] = ("lxc", "kvm")

# Where the name of a server comes from.
NAMING_SCHEMES: Tuple[str, ...] = ("slug_seq", "brand_seq")

# Plans that must always exist even if the operator forgets them: the free
# tier of the invite/paid modes and the baseline entitlements of paid users.
_FALLBACK_INVITE_PLAN = "Free:0:1:512:1:10:0:0:22:1"
_FALLBACK_PAID_PLAN = "Free:0:1:512:1:10:0:0:22:1"


class ConfigError(Exception):
    """Raised for a malformed ``.env`` — the message is meant to be readable."""


class HostingMode(str, Enum):
    """The commercial model the bot runs in."""

    FREE = "free"      # anybody can deploy, specs and limits from .env
    INVITE = "invite"  # servers are claimed by spending invites
    PAID = "paid"      # servers are tied to a paid plan
    HYBRID = "hybrid"  # free base tier + optional paid plan upgrades

    def __str__(self) -> str:  # nicer in logs and embeds
        return self.value

    @property
    def label(self) -> str:
        return {
            HostingMode.FREE: "Open deployment",
            HostingMode.INVITE: "Invite based",
            HostingMode.PAID: "Paid plans",
            HostingMode.HYBRID: "Hybrid (Free + Paid)",
        }[self]

    @property
    def emoji(self) -> str:
        return {
            HostingMode.FREE: "🆓",
            HostingMode.INVITE: "🎟️",
            HostingMode.PAID: "💳",
            HostingMode.HYBRID: "⚡",
        }[self]


class Virtualisation(str, Enum):
    """What a server actually is on the node."""

    LXC = "lxc"  # system container: seconds to boot, shares the kernel
    KVM = "kvm"  # virtual machine: own kernel, nested virtualisation possible

    def __str__(self) -> str:
        return self.value

    @property
    def label(self) -> str:
        return "LXC container" if self is Virtualisation.LXC else "KVM virtual machine"

    @property
    def emoji(self) -> str:
        return "📦" if self is Virtualisation.LXC else "🖥️"

    @property
    def boot_seconds(self) -> int:
        """Rough expected boot time, used for progress estimates."""
        return 25 if self is Virtualisation.LXC else 90


class NodeStatus(str, Enum):
    """Health of a node as seen by the cluster manager."""

    ONLINE = "online"
    OFFLINE = "offline"
    DEGRADED = "degraded"  # reachable, but the driver refused to answer
    UNKNOWN = "unknown"    # never checked yet

    def __str__(self) -> str:
        return self.value

    @property
    def pill(self) -> str:
        return {
            NodeStatus.ONLINE: "🟢 `ONLINE`",
            NodeStatus.DEGRADED: "🟠 `DEGRADED`",
            NodeStatus.OFFLINE: "🔴 `OFFLINE`",
            NodeStatus.UNKNOWN: "⚪ `UNKNOWN`",
        }[self]


# ═════════════════════════════════════════════════════════════════════════════
# Small typed helpers
# ═════════════════════════════════════════════════════════════════════════════


def _clean(raw: Any) -> str:
    """Normalise an environment value: strip whitespace and stray quotes."""
    if raw is None:
        return ""
    text = str(raw).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    return text


def _truthy(value: Any, default: bool = False) -> bool:
    text = _clean(value).lower()
    if not text:
        return default
    if text in ("1", "true", "yes", "y", "on", "enable", "enabled"):
        return True
    if text in ("0", "false", "no", "n", "off", "disable", "disabled"):
        return False
    raise ConfigError(
        f"Expected a yes/no value, got {value!r}. Use one of: true, false, 1, 0, yes, no, on, off."
    )


def _integer(value: Any, default: int, *, key: str, minimum: Optional[int] = None,
             maximum: Optional[int] = None) -> int:
    text = _clean(value)
    if text == "":
        number = default
    else:
        try:
            number = int(text)
        except ValueError:
            raise ConfigError(f"{key} must be a whole number, got {text!r}") from None
    if minimum is not None and number < minimum:
        raise ConfigError(f"{key} must be at least {minimum}, got {number}")
    if maximum is not None and number > maximum:
        raise ConfigError(f"{key} must be at most {maximum}, got {number}")
    return number


def _float(value: Any, default: float, *, key: str, minimum: Optional[float] = None,
           maximum: Optional[float] = None) -> float:
    text = _clean(value)
    if text == "":
        number = default
    else:
        try:
            number = float(text)
        except ValueError:
            raise ConfigError(f"{key} must be a number, got {text!r}") from None
    if minimum is not None and number < minimum:
        raise ConfigError(f"{key} must be at least {minimum}, got {number}")
    if maximum is not None and number > maximum:
        raise ConfigError(f"{key} must be at most {maximum}, got {number}")
    return number


def _colour(value: Any, default: int) -> int:
    """``0x5865F2``, ``#5865F2`` and ``5865F2`` are all accepted."""
    text = _clean(value).strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    text = text.lstrip("#")
    if not text:
        return default
    if not re.fullmatch(r"[0-9a-f]{1,8}", text):
        raise ConfigError(f"Colour must be hex (e.g. 0x5865F2), got {value!r}")
    return int(text, 16)


def _split(text: str, sep: str = ",") -> List[str]:
    """Split on ``sep`` but keep ``:`` separated fields intact.

    Node and plan lines mix two separators (`,` between records, `:` inside a
    record), so records are split on commas only when the comma is not inside
    a quoted span.  Quoting is optional but handy when a label contains a comma.
    """
    parts: List[str] = []
    buffer: List[str] = []
    quote: Optional[str] = None
    for char in text:
        if quote:
            buffer.append(char)
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            buffer.append(char)
            continue
        if char == sep:
            parts.append("".join(buffer))
            buffer = []
            continue
        buffer.append(char)
    parts.append("".join(buffer))
    return [part.strip() for part in parts if part.strip()]


def _record_fields(record: str, count: int, *, what: str) -> List[str]:
    """Split one ``:`` separated record and check its arity."""
    fields = [part.strip().strip("'\"") for part in record.split(":")]
    if len(fields) < count:
        fields += [""] * (count - len(fields))
    if len(fields) > count:
        # Allow trailing commas inside a label only if it was quoted; otherwise
        # the record simply has too many fields and the operator should know.
        raise ConfigError(
            f"{what} has {len(fields)} fields separated by ':' but needs exactly {count}: {record!r}"
        )
    return fields


# ═════════════════════════════════════════════════════════════════════════════
# Plan
# ═════════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Plan:
    """One purchasable/claimable tier.

    The same shape serves both the invite mode (``INVITE_PLAN_n``) and the paid
    mode (``PAID_PLAN_n``); only ``price`` and ``invites_required`` differ in
    meaning.

    Fields, in the order they appear in ``.env``::

        Name : Cost : MaxServers : RAM(MB) : vCPU : Disk(GB) : Ports : Days : SSH : Extras

    ``Extras`` is a space separated list of feature flags that unlock the
    premium management tools::

        priority_support ipv6 backups snapshots ssh_keys web_console live_graphs
        custom_hostname nested_virt suspend_instead_of_delete port_range bulk_actions
    """

    key: str
    name: str
    cost: int = 0                    # invites required (invite mode)
    price: float = 0.0               # currency amount per period (paid mode)
    currency: str = "USD"
    period_days: int = 30
    max_servers: int = 1
    ram_mb: int = 1024
    vcpu: int = 1
    disk_gb: int = 10
    ports: int = 2
    lifetime_days: int = 0           # 0 = never expires
    allow_ssh: int = 22              # 0/1 = no, otherwise the SSH port
    extras: Tuple[str, ...] = ()
    node_group: str = "default"      # which nodes the plan may land on
    allowed_types: Tuple[Virtualisation, ...] = (Virtualisation.LXC,)
    pinned_node: str = ""            # optional specific node name for this plan
    auto_manage: bool = False        # auto-rebalance / auto-manage resources
    is_fallback: bool = False

    # ── derived ──────────────────────────────────────────────────────────────
    @property
    def ram_gb(self) -> float:
        return round(self.ram_mb / 1024, 2)

    @property
    def specs(self) -> str:
        ram = f"{self.ram_gb:g} GB" if self.ram_mb >= 1024 else f"{self.ram_mb} MB"
        return f"{ram} RAM • {self.vcpu} vCPU • {self.disk_gb} GB disk"

    @property
    def features(self) -> Tuple[str, ...]:
        base = ["Start / stop / restart", "Port forwarding", "Console output"]
        if self.allow_ssh:
            base.append(f"SSH on port {self.allow_ssh}")
        if self.lifetime_days:
            base.append(f"{self.lifetime_days} day renewal cycle")
        else:
            base.append("No expiration")
        return tuple(base)

    @property
    def premium_features(self) -> Tuple[str, ...]:
        labels = {
            "priority_support": "Priority support queue",
            "ipv6": "Dedicated IPv6 address",
            "backups": "On-demand backups",
            "snapshots": "Snapshots & rollback",
            "ssh_keys": "SSH key management",
            "web_console": "Browser SSH terminal",
            "live_graphs": "Live usage graphs",
            "custom_hostname": "Custom hostname & MOTD",
            "nested_virt": "Nested virtualisation (KVM)",
            "suspend_instead_of_delete": "Suspend instead of delete",
            "port_range": "Port ranges (bulk forwards)",
            "bulk_actions": "Bulk actions on all servers",
            "resize": "Resize while running",
            "migrate": "Migrate between nodes",
        }
        return tuple(labels.get(flag, flag.replace("_", " ").title()) for flag in self.extras)

    def allows(self, flag: str) -> bool:
        """Whether this plan unlocks ``flag``."""
        return flag in self.extras

    def allows_type(self, kind: Virtualisation) -> bool:
        return kind in self.allowed_types

    def on_nodes(self, node_group: str) -> bool:
        if self.node_group in ("", "default", "all", "*"):
            return True
        return node_group in _split(self.node_group)

    def as_env_value(self) -> str:
        """Round-trip the plan back into ``.env`` syntax (used by the setup wizard)."""
        extras = " ".join(self.extras)
        types = "+".join(t.value for t in self.allowed_types)
        tail = f" | {self.node_group} | {types}" if (self.node_group != "default" or types != "lxc") else ""
        return (
            f"{self.name}:{self.cost}:{self.max_servers}:{self.ram_mb}:{self.vcpu}:"
            f"{self.disk_gb}:{self.ports}:{self.lifetime_days}:{self.allow_ssh}:{extras}{tail}"
        )


def parse_plan(raw: str, *, kind: str, index: int, currency: str = "USD",
               period_days: int = 30, price: Optional[float] = None) -> Plan:
    """Parse one ``INVITE_PLAN_n`` / ``PAID_PLAN_n`` value.

    Accepted shapes (later fields are optional and fall back to sane defaults)::

        Name:Cost:MaxServers:RAM:vCPU:Disk:Ports:Days:SSH:Extras [| group | types]
        Name=Price:MaxServers:RAM:vCPU:Disk:Ports:Days:SSH:Extras [| group | types]
    """
    text = _clean(raw)
    if not text:
        raise ConfigError(f"{kind.upper()}_PLAN_{index} is empty")

    body, _, tail = text.partition("|")
    group = "default"
    types: Tuple[Virtualisation, ...] = (Virtualisation.LXC,)
    pinned_node = ""
    auto_manage = False
    if tail.strip():
        tail_fields = [part.strip() for part in tail.strip().split("|")]
        if tail_fields and tail_fields[0]:
            group = tail_fields[0]
        if len(tail_fields) > 1 and tail_fields[1]:
            types = tuple(_parse_virtualisation(part) for part in re.split(r"[+/ ]", tail_fields[1]) if part.strip())
        if len(tail_fields) > 2 and tail_fields[2]:
            pinned_node = tail_fields[2].lower()
        if len(tail_fields) > 3 and tail_fields[3]:
            auto_manage = _truthy(tail_fields[3], False)

    fields = [part.strip() for part in body.split(":")]
    if len(fields) < 2:
        raise ConfigError(f"{kind.upper()}_PLAN_{index} needs at least Name and Cost: {text!r}")
    if len(fields) > 10:
        raise ConfigError(
            f"{kind.upper()}_PLAN_{index} has {len(fields)} ':' separated fields but accepts at most 10: {text!r}"
        )
    fields += [""] * (10 - len(fields))

    name = fields[0] or f"Plan {index}"
    cost_field, rest = fields[1], fields[2:]

    plan_price = float(price) if price is not None else 0.0
    if kind == "paid":
        # ``Starter=3.99`` or ``Starter:3.99`` — both mean a price.
        cost_field = cost_field.replace("=", ":")
        price_parts = cost_field.split(":")
        head = price_parts[0].strip()
        if head:
            try:
                plan_price = float(head)
            except ValueError:
                raise ConfigError(
                    f"{kind.upper()}_PLAN_{index}: {head!r} is not a valid price. Use e.g. Starter:3.99:..."
                ) from None
        invites_required = 0
        if len(price_parts) > 1 and price_parts[1].strip():
            # An explicit invite cost is allowed for hybrid setups.
            invites_required = _integer(price_parts[1], 0, key=f"{kind.upper()}_PLAN_{index}", minimum=0)
        max_servers = _integer(rest[0], 1, key=f"{kind.upper()}_PLAN_{index} MaxServers", minimum=1)
        remaining = rest[1:]
    else:
        invites_required = _integer(cost_field.replace("=", ":"), 0,
                                    key=f"{kind.upper()}_PLAN_{index} Cost", minimum=0)
        max_servers = _integer(rest[0], 1, key=f"{kind.upper()}_PLAN_{index} MaxServers", minimum=1)
        remaining = rest[1:]

    ram_mb = _parse_ram(remaining[0], default=1024, key=f"{kind.upper()}_PLAN_{index} RAM")
    vcpu = _integer(remaining[1], 1, key=f"{kind.upper()}_PLAN_{index} vCPU", minimum=1, maximum=256)
    disk_gb = _integer(remaining[2], 10, key=f"{kind.upper()}_PLAN_{index} Disk", minimum=1)
    ports = _integer(remaining[3], 2, key=f"{kind.upper()}_PLAN_{index} Ports", minimum=0, maximum=512)
    days = _integer(remaining[4], 0, key=f"{kind.upper()}_PLAN_{index} Days", minimum=0, maximum=3650)
    ssh = _parse_ssh_flag(remaining[5])
    extras = tuple(flag.lower() for flag in re.split(r"[,; ]+", remaining[6]) if flag)

    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or f"plan_{index}"
    return Plan(
        key=f"{kind}_{slug}",
        name=name,
        cost=invites_required,
        price=plan_price,
        currency=currency,
        period_days=period_days,
        max_servers=max_servers,
        ram_mb=ram_mb,
        vcpu=vcpu,
        disk_gb=disk_gb,
        ports=ports,
        lifetime_days=days,
        allow_ssh=ssh,
        extras=extras,
        node_group=group,
        allowed_types=types or (Virtualisation.LXC,),
        pinned_node=pinned_node,
        auto_manage=auto_manage,
    )


def _parse_ram(text: str, *, default: int, key: str) -> int:
    """``2GB``, ``2``, ``2048MB`` and ``512`` all become megabytes."""
    value = _clean(text)
    if not value:
        return default
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(gb|g|mb|m)?", value, flags=re.I)
    if not match:
        raise ConfigError(f"{key}: {text!r} is not a RAM size. Use e.g. 2GB or 2048MB")
    number = float(match.group(1))
    unit = (match.group(2) or "mb").lower()
    if unit.startswith("g"):
        number *= 1024
    return max(64, int(round(number)))


def _parse_size_gb(text: str, *, default: int, key: str) -> int:
    """``50``, ``50GB`` and ``50gb`` all become a whole number of gigabytes."""
    value = _clean(text)
    if not value:
        return default
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(gb|g|tb|t)?", value, flags=re.I)
    if not match:
        raise ConfigError(f"{key}: {text!r} is not a disk size. Use e.g. 50 or 50GB")
    number = float(match.group(1))
    if (match.group(2) or "").lower().startswith("t"):
        number *= 1024
    return max(1, int(round(number)))


def _parse_ssh_flag(text: str) -> int:
    """``22``, ``yes``, ``no``/``0`` -> the SSH port to open, or 0 for none."""
    value = _clean(text).lower()
    if value in ("", "no", "n", "false", "0", "off", "none"):
        return 0
    if value in ("yes", "y", "true", "on", "ssh"):
        return 22
    return _integer(value, 0, key="SSH port", minimum=0, maximum=65535)


def _parse_virtualisation(text: str) -> Virtualisation:
    value = _clean(text).lower()
    if value in ("lxc", "container", "ct", "lxd", "incus"):
        return Virtualisation.LXC
    if value in ("kvm", "vm", "qemu", "libvirt", "virtual"):
        return Virtualisation.KVM
    raise ConfigError(f"Unknown virtualisation type {text!r}. Use lxc or kvm.")


# ═════════════════════════════════════════════════════════════════════════════
# Node
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class NodeSpec:
    """A machine in the cluster, as declared in ``.env``.

    ``host`` is normally the node's **Tailscale IP** (``100.64.0.0/10``) or a
    MagicDNS name such as ``node1.tail-net.ts.net``.  Because the transport is
    Tailscale, no node needs a public IPv4 address at all.

    ``driver`` selects how servers are created:

    ``ssh``
        The bot connects over SSH (through Tailscale) and runs the node's own
        tooling: ``lxc``/``incus`` for containers, ``virsh``/``qemu-img`` for
        KVM guests.  No agent needs to be installed.
    ``agent``
        The node runs the bundled HTTP agent (``agent/node_agent.py``) and the
        bot talks to it.  Use this when you would rather not hand SSH keys to
        the bot.
    ``mock``
        Nothing is executed.  The node behaves like a real one but only in
        memory — used by the test-suite and to demo the bot without hardware.
    """

    name: str
    host: str
    port: int = 22
    driver: str = "ssh"
    api_key: str = ""
    user: str = "root"
    region: str = ""
    group: str = "default"
    types: Tuple[Virtualisation, ...] = (Virtualisation.LXC,)
    panel: str = "bot"                 # future: "panel:<url>" when a node opts in
    max_servers: int = 0               # 0 = unlimited
    ipv6_prefix: str = ""
    tags: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.name = self.name.strip().lower()
        self.host = self.host.strip()
        self.driver = (self.driver or "ssh").strip().lower()
        self.group = (self.group or "default").strip().lower() or "default"
        self.panel = (self.panel or "bot").strip().lower()
        if not self.name:
            raise ConfigError("A node needs a name")
        if not self.host:
            raise ConfigError(f"Node {self.name!r} has no host/Tailscale IP")
        if self.driver not in ("ssh", "agent", "mock"):
            raise ConfigError(
                f"Node {self.name!r} uses driver {self.driver!r}; valid drivers are ssh, agent, mock"
            )
        if not self.types:
            self.types = (Virtualisation.LXC,)
        if self.driver == "agent" and not self.api_key:
            raise ConfigError(
                f"Node {self.name!r} uses the agent driver but NODE_{self.name.upper()}_API_KEY is empty"
            )

    # ── derived ──────────────────────────────────────────────────────────────
    @property
    def agent_url(self) -> str:
        """HTTP base URL for the agent driver."""
        scheme = "https" if self.port in (443, 8443) else "http"
        return f"{scheme}://{self.host}:{self.port}"

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def supports_lxc(self) -> bool:
        return Virtualisation.LXC in self.types

    @property
    def supports_kvm(self) -> bool:
        return Virtualisation.KVM in self.types

    @property
    def types_label(self) -> str:
        return " + ".join(t.value.upper() for t in self.types)

    @property
    def is_tailscale(self) -> bool:
        """True when the host sits in the Tailscale CGNAT range or is MagicDNS."""
        if self.host.endswith(".ts.net"):
            return True
        match = re.fullmatch(r"100\.(\d{1,3})\.\d{1,3}\.\d{1,3}", self.host)
        return bool(match and 64 <= int(match.group(1)) <= 127)

    def accepts(self, kind: Virtualisation, group: str = "default") -> bool:
        if kind not in self.types:
            return False
        return group in ("", "default", "all", "*") or self.group == group or group == self.name

    def as_env_value(self) -> str:
        """Round-trip back into ``NODES`` syntax.

        The admin dashboard stores the cluster as a list of these strings, so a
        node edited through a form comes back byte-identical to one typed into
        ``.env`` — one grammar, two front doors.  The API key is *not* part of
        this string; it lives in its own ``NODE_<NAME>_API_KEY`` setting.
        """
        types = "+".join(t.value for t in self.types) or "lxc"
        # ";" not ",": a comma would end this record early, because NODES itself
        # is a comma-separated list.  parse_node splits tags on [,; ] so either
        # reads back the same, but only one survives the round trip.
        tags = ";".join(self.tags)
        return (f"{self.name}:{self.host}:{self.port}:{self.driver}:{self.group}:"
                f"{types}:{self.max_servers}:{self.region}:{tags}")

    @property
    def api_key_setting(self) -> str:
        """The setting name that holds this node's agent key."""
        return f"NODE_{self.name.upper().replace('-', '_')}_API_KEY"


_NODE_FIELDS = 8  # host port driver group types max_servers region tags


def parse_node(raw: str, *, index: int, api_keys: Dict[str, str],
               default_user: str = "root", default_region: str = "",
               default_types: Tuple[Virtualisation, ...] = (Virtualisation.LXC,),
               default_driver: str = "agent") -> NodeSpec:
    """Parse one entry of ``NODES``.

    Full form (``:`` separated, later fields optional)::

        name:host:port:driver:group:types:max_servers:region:tags

    Shorthand forms are accepted too::

        node1:100.64.0.11
        node1=100.64.0.11
    """
    text = _clean(raw)
    if not text:
        raise ConfigError(f"NODES entry #{index} is empty")

    # ``name=host`` shorthand, used when a line carries no other fields.
    if text.count(":") == 0 and "=" in text:
        name, _, host = text.partition("=")
        text = f"{name.strip()}:{host.strip()}"

    fields = [part.strip().strip("'\"") for part in text.split(":")]
    if len(fields) < 2:
        raise ConfigError(
            f"NODES entry #{index} needs at least name:host, got {raw!r}. "
            f"Example: node1:100.64.0.11:22:ssh"
        )
    if len(fields) > 9:
        raise ConfigError(f"NODES entry #{index} has too many ':' separated fields: {raw!r}")
    fields += [""] * (9 - len(fields))

    name, host, port, driver, group, types, max_servers, region, tags = fields
    name = name or f"node{index}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", name):
        raise ConfigError(
            f"NODES entry #{index}: {name!r} is not a valid node name "
            f"(letters, digits, dot, dash, underscore; max 32 chars)"
        )

    key_variants = (
        f"NODE_{name.upper().replace('-', '_')}_API_KEY",
        f"NODE_{name.upper()}_API_KEY",
        f"{name.upper()}_API_KEY",
    )
    api_key = next((api_keys[variant] for variant in key_variants if api_keys.get(variant)), "")

    return NodeSpec(
        name=name,
        host=host,
        port=_integer(port, 22 if driver != "agent" else 8787,
                      key=f"NODES entry #{index} port", minimum=1, maximum=65535),
        driver=(driver or default_driver).strip().lower(),
        api_key=api_key,
        user=default_user,
        region=(region or default_region).strip(),
        group=(group or "default").strip().lower(),
        types=tuple(_parse_virtualisation(part) for part in re.split(r"[+/ ]", types) if part.strip())
              or default_types,
        max_servers=_integer(max_servers, 0, key=f"NODES entry #{index} max_servers", minimum=0),
        tags=tuple(tag.strip().lower() for tag in re.split(r"[,; ]+", tags) if tag.strip()),
    )


# ═════════════════════════════════════════════════════════════════════════════
# Config
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class Branding:
    """Cosmetic identity of the hosting."""

    name: str = "Vector Node"
    tagline: str = "Deploy a server in seconds."
    developer: str = "Gamer_Aditya764"
    credit: str = DEFAULT_BRAND
    version: str = "1.0.0"

    # Professional purple / blue identity.  Every embed, panel and web page
    # derives from these nine values, so re-skinning the whole bot is one block.
    colour: int = 0x7C5CFF          # brand — electric purple
    accent: int = 0x4C8DFF          # secondary — azure blue
    success: int = 0x3DDC97         # mint green (kept distinct from accent)
    danger: int = 0xFF5C7A
    warning: int = 0xFFC24B
    info: int = 0x5AA9FF
    network: int = 0x37C8E8         # cyan-blue for Tailscale / networking
    node_colour: int = 0xA86BFF     # light purple for nodes
    vault: int = 0xC77DFF           # lilac for secrets, plans, snapshots
    dark: int = 0x1B1B2F            # deep indigo for raw output
    dashboard: int = 0x5B4BFF       # live dashboard header
    plum: int = 0x2E2A5C            # panel background accent
    banner_url: str = ""
    icon_url: str = ""
    footer_logo_url: str = ""
    support_url: str = ""
    website: str = ""
    emojis: Dict[str, str] = field(default_factory=dict)

    @property
    def footer(self) -> str:
        return f"{self.name} v{self.version} • {self.credit}"

    @property
    def colours(self) -> Dict[str, int]:
        return {
            "brand": self.colour,
            "accent": self.accent,
            "success": self.success,
            "danger": self.danger,
            "warning": self.warning,
            "info": self.info,
            "network": self.network,
            "node": self.node_colour,
            "vault": self.vault,
            "dark": self.dark,
            "dashboard": self.dashboard,
            "plum": self.plum,
            "loading": self.info,
        }


@dataclass
class Limits:
    """Default entitlements for a server that has no plan (free mode)."""

    max_servers_per_user: int = 1
    max_servers_global: int = 100
    ram_mb: int = 4096
    vcpu: int = 2
    disk_gb: int = 50
    ports: int = 5
    lifetime_days: int = 30
    renew_days: int = 30
    renew_window_days: int = 3
    cooldown_hours: int = 24
    min_port: int = 1024
    max_port: int = 65535
    allowed_types: Tuple[Virtualisation, ...] = (Virtualisation.LXC, Virtualisation.KVM)
    autosuspend_on_expiry: bool = True
    wipe_after_days: int = 15


@dataclass
class ClusterOptions:
    """How the cluster manager talks to nodes."""

    health_interval: int = 60
    health_timeout: float = 4.0
    health_offline_after: int = 3
    simulated_health: bool = True
    simulated_online_chance: float = 0.9
    default_driver: str = "agent"
    default_types: Tuple[Virtualisation, ...] = (Virtualisation.LXC,)
    default_user: str = "root"
    default_region: str = ""
    command_timeout: int = 120
    provisioning_timeout: int = 600
    ssh_key_path: str = ""
    known_hosts_path: str = ""
    strict_host_keys: bool = False
    ipv6_enabled: bool = False
    ipv6_prefix: str = ""


@dataclass
class Config:
    """The fully validated runtime configuration."""

    branding: Branding = field(default_factory=Branding)
    mode: HostingMode = HostingMode.FREE
    nodes: List[NodeSpec] = field(default_factory=list)
    cluster: ClusterOptions = field(default_factory=ClusterOptions)
    limits: Limits = field(default_factory=Limits)
    invite_plans: List[Plan] = field(default_factory=list)
    paid_plans: List[Plan] = field(default_factory=list)
    fallback_plan: Plan = field(default_factory=lambda: Plan(key="free", name="Free"))

    owner_id: int = 0
    staff_role_id: int = 0
    vps_user_role_id: int = 0
    free_vps_role_id: int = 0
    paid_vps_role_id: int = 0
    guild_id: int = 0
    log_channel_id: int = 0
    admin_ids: Tuple[int, ...] = ()
    prefix: str = DEFAULT_COMMAND_PREFIX

    token: str = ""
    secret_key: str = ""
    database_path: Path = ROOT_DIR / "data" / "hosting.db"
    data_dir: Path = ROOT_DIR / "data"
    log_level: str = "INFO"
    timezone: str = "UTC"
    currency: str = "USD"
    naming_scheme: str = "slug_seq"
    invite_reward_per_join: int = 1
    invite_bonus_per_stay_hours: int = 0
    starting_invites: int = 0
    max_invites_per_user: int = 100000
    #: Billing period, in days, stamped onto every plan of its kind.  Held on the
    #: config as well as on the plans so the admin dashboard can show the value in
    #: force rather than only what one plan happens to carry.
    invite_period_days: int = 30
    paid_period_days: int = 30

    # Live dashboard: one pinned message in a channel that shows the cluster and
    # lets staff and members drive their servers with buttons.
    dashboard_enabled: bool = True
    dashboard_channel_id: int = 0
    dashboard_refresh: int = 20
    dashboard_title: str = "Live cluster dashboard"
    dashboard_web: bool = True
    snapshot_retention_days: int = 14
    audit_retention_days: int = 90
    default_storage_pool: str = "default"
    node_max_alloc_pct: int = 90

    web_console_enabled: bool = False
    web_console_host: str = "127.0.0.1"
    web_console_port: int = 8788
    web_console_public_base: str = ""
    web_console_pin: bool = False

    # Admin dashboard.  The secret is a *credential*, so it stays in .env with
    # the token: everything an administrator tunes lives in the database instead.
    # Without a secret the admin pages are not served at all — fail closed.
    admin_web_enabled: bool = True
    admin_username: str = "admin"
    admin_password: str = ""
    admin_secret: str = ""
    admin_session_hours: int = 12
    admin_max_attempts: int = 8

    discord_client_id: str = ""
    discord_client_secret: str = ""

    motd: str = ""
    maintenance_mode: bool = False
    maintenance_reason: str = ""
    free_tier_enabled: bool = True
    invite_plans_enabled: bool = False
    paid_plans_enabled: bool = False
    plan_channel_id: int = 0
    welcome_dm: bool = True
    dm_credentials: bool = True

    # Anything the operator put in .env that we do not model explicitly.
    extra: Dict[str, str] = field(default_factory=dict)

    #: The file this configuration was parsed from, so it can reload itself.
    env_path: Optional[Path] = None
    #: Called after a successful in-place reload (the settings store uses it to
    #: tell the cluster and the dashboard that the world just changed).
    reload_listeners: List[Any] = field(default_factory=list, repr=False, compare=False)

    # ── live reload ──────────────────────────────────────────────────────────
    def reload(self, env_path: Optional[Path] = None) -> "Config":
        """Re-parse every source into *this* object and notify listeners.

        Reloading in place is what makes the admin dashboard possible: cogs,
        services, views and the cluster manager all hold a reference to this one
        ``Config``, so a plan or node edited through the web UI takes effect
        without a restart and without a hunt for stale copies.
        """
        populate_config(self, env_path or self.env_path)
        for listener in list(self.reload_listeners):
            try:
                listener(self)
            except Exception as exc:  # pragma: no cover - a bad listener must not
                LOGGER.warning("reload listener failed: %s", exc)  # break the reload
        return self

    def on_reload(self, listener: Any) -> Any:
        """Register ``listener(config)``; returns it so it can be used inline."""
        if listener not in self.reload_listeners:
            self.reload_listeners.append(listener)
        return listener

    # ── lookups ──────────────────────────────────────────────────────────────
    @property
    def plans(self) -> List[Plan]:
        """Plans that apply to the active mode (the others are hidden)."""
        if self.mode is HostingMode.INVITE:
            return list(self.invite_plans)
        if self.mode in (HostingMode.PAID, HostingMode.HYBRID):
            return list(self.paid_plans)
        return []

    def plan(self, key: str) -> Optional[Plan]:
        wanted = _clean(key).lower()
        for plan in self.plans + [self.fallback_plan]:
            if plan.key.lower() == wanted or plan.name.lower() == wanted:
                return plan
        return None

    def plan_by_index(self, index: int) -> Optional[Plan]:
        plans = self.plans
        if 1 <= index <= len(plans):
            return plans[index - 1]
        return None

    def node(self, name: str) -> Optional[NodeSpec]:
        wanted = _clean(name).lower()
        for node in self.nodes:
            if node.name == wanted:
                return node
        return None

    def nodes_for(self, kind: Virtualisation, group: str = "default") -> List[NodeSpec]:
        return [node for node in self.nodes if node.accepts(kind, group)]

    def is_staff_id(self, user_id: int) -> bool:
        return int(user_id) in self.admin_ids or int(user_id) == self.owner_id

    @property
    def default_os(self) -> str:
        return self.extra.get("DEFAULT_OS", "ubuntu:24.04")

    def summary(self) -> Dict[str, Any]:
        """One-glance description used by ``!config`` and the startup banner."""
        return {
            "hosting": self.branding.name,
            "version": self.branding.version,
            "mode": self.mode.value,
            "nodes": len(self.nodes),
            "tailscale_nodes": sum(1 for n in self.nodes if n.is_tailscale),
            "invite_plans": len(self.invite_plans) if self.mode is HostingMode.INVITE else 0,
            "paid_plans": len(self.paid_plans) if self.mode in (HostingMode.PAID, HostingMode.HYBRID) else 0,
            "maintenance_mode": self.maintenance_mode,
            "max_servers_per_user": self.limits.max_servers_per_user,
            "prefix": self.prefix,
            "health": "simulated" if self.cluster.simulated_health else "live",
        }


# ═════════════════════════════════════════════════════════════════════════════
# Loading
# ═════════════════════════════════════════════════════════════════════════════


def _read_env_file(path: Path) -> Dict[str, str]:
    if not path.exists():
        return {}
    if dotenv_values is not None:
        try:
            return {k: v for k, v in dotenv_values(path).items() if v is not None}
        except Exception as exc:  # pragma: no cover - malformed file
            raise ConfigError(f"Could not parse {path.name}: {exc}") from exc
    values: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


#: Environment as seen before the first ``load_config`` of this process.
_STARTUP_ENV: Optional[Dict[str, str]] = None

#: Everything an administrator changed through the dashboard — web or Discord.
#: These live in the database (``app.settings``), beat every other source, and
#: are re-applied on every parse, so a plan edited at 3am survives a restart
#: without anybody touching ``.env``.  An empty string means "cleared": the key
#: is then resolved from its default, never from the file, so the dashboard can
#: always undo itself.
_RUNTIME_OVERLAY: Dict[str, str] = {}


def runtime_overlay() -> Dict[str, str]:
    """A copy of the dashboard-owned settings currently in force."""
    return dict(_RUNTIME_OVERLAY)


def set_runtime_overlay(values: Optional[Dict[str, Any]]) -> None:
    """Replace the dashboard overlay wholesale (used at startup and on reload)."""
    _RUNTIME_OVERLAY.clear()
    for key, value in (values or {}).items():
        _RUNTIME_OVERLAY[str(key)] = _clean(value)


def update_runtime_overlay(**pairs: Any) -> None:
    """Merge single settings into the overlay; ``None`` removes the key."""
    for key, value in pairs.items():
        if value is None:
            _RUNTIME_OVERLAY.pop(key, None)
        else:
            _RUNTIME_OVERLAY[key] = _clean(value)


def load_config(env_path: Optional[Path] = None, *, require_token: bool = False) -> Config:
    """Read and validate the configuration into a fresh :class:`Config`."""
    return populate_config(Config(), env_path, require_token=require_token)


def populate_config(config: Config, env_path: Optional[Path] = None, *,
                    require_token: bool = False) -> Config:
    """Parse every source into ``config`` **in place** and validate it.

    Parameters
    ----------
    config:
        The object to fill.  Passing an already-live ``Config`` reloads it: every
        holder of that reference — cogs, services, the cluster manager, views —
        sees the new values immediately, which is what makes dashboard edits
        take effect without a restart.
    env_path:
        Settings file to read.  Defaults to ``.env`` in the repository root.
        The dashboard overlay wins, then values that were already in the process
        environment *when the bot started* (so container/systemd deployments
        work without a file), then this file, then the built-in default.  Values
        this function itself exported on an earlier call do not: otherwise
        ``Services.reload_config`` would re-read the old file forever.
    require_token:
        When ``True`` a missing ``DISCORD_TOKEN`` raises :class:`ConfigError`.
        The entry point passes ``True``; the test-suite and ``--check-config``
        do not, so the rest of the file can still be validated.
    """
    path = Path(env_path) if env_path else (config.env_path or ROOT_DIR / ".env")
    file_values = _read_env_file(path)
    # Remember the environment as it was before this process ever read a .env,
    # so "the environment wins" means systemd/docker, not our own earlier load.
    global _STARTUP_ENV
    if _STARTUP_ENV is None:
        _STARTUP_ENV = dict(os.environ)
    if dotenv_values is not None and path.exists():
        try:
            load_dotenv(path, override=False)
        except Exception:  # pragma: no cover
            pass

    def get(key: str, default: str = "") -> str:
        # Precedence: the admin dashboard (database), then the environment as it
        # was when the process started (so `--mode` and a systemd unit both win),
        # then this file, then the default.  The *current* os.environ is
        # deliberately not consulted: this function exports the file into it, so
        # reading it back would resurrect values from a previously loaded file —
        # an empty line in .env must mean "use the default", and a reload must be
        # able to unset something.  A key present in the overlay stops there even
        # when its value is empty, so clearing a setting in the dashboard really
        # does clear it.
        if key in _RUNTIME_OVERLAY:
            return _clean(_RUNTIME_OVERLAY[key]) or _clean(default)
        value = _STARTUP_ENV.get(key) or ""
        if not value:
            value = file_values.get(key) or ""
        return _clean(value) or _clean(default)

    known_keys = set(file_values) | set(_RUNTIME_OVERLAY) | {
        k for k in os.environ if k.isupper() or k.startswith(("NODE_", "INVITE_", "PAID_"))
    }

    config.env_path = path

    # ── identity / branding ──────────────────────────────────────────────────
    branding = Branding()
    branding.name = get("HOSTING_NAME", branding.name) or branding.name
    branding.tagline = get("HOSTING_TAGLINE", branding.tagline)
    # Developer credit is intentionally locked and cannot be overridden.
    branding.developer = "Gamer_Aditya764"
    branding.credit = DEFAULT_BRAND
    branding.version = get("BOT_VERSION", branding.version)
    branding.colour = _colour(get("BRAND_COLOR"), branding.colour)
    branding.accent = _colour(get("ACCENT_COLOR", get("SECONDARY_COLOR")), branding.accent)
    branding.success = _colour(get("SUCCESS_COLOR"), branding.success)
    branding.danger = _colour(get("DANGER_COLOR"), branding.danger)
    branding.warning = _colour(get("WARNING_COLOR"), branding.warning)
    branding.info = _colour(get("INFO_COLOR"), branding.info)
    branding.network = _colour(get("NETWORK_COLOR"), branding.network)
    branding.node_colour = _colour(get("NODE_COLOR"), branding.node_colour)
    branding.vault = _colour(get("VAULT_COLOR"), branding.vault)
    branding.dark = _colour(get("DARK_COLOR"), branding.dark)
    branding.dashboard = _colour(get("DASHBOARD_COLOR"), branding.dashboard)
    branding.plum = _colour(get("PLUM_COLOR"), branding.plum)
    branding.banner_url = get("BANNER_URL", branding.banner_url)
    branding.icon_url = get("ICON_URL", get("BOT_ICON_URL", branding.icon_url))
    branding.footer_logo_url = get("FOOTER_LOGO_URL", branding.footer_logo_url)
    branding.support_url = get("SUPPORT_URL", branding.support_url)
    branding.website = get("WEBSITE", branding.website)
    if not branding.credit:
        branding.credit = DEFAULT_BRAND
    emoji_defaults = {
        "success": "✦", "error": "⛔", "warning": "⚠️", "info": "◈", "loading": "◌",
        "online": "🟢", "offline": "🔴", "node": "🖥️", "vps": "📦", "network": "⚡",
    }
    branding.emojis = {k: (get(f"EMOJI_{k.upper()}", "").strip() or v)
                       for k, v in emoji_defaults.items()}
    config.branding = branding

    # ── mode ─────────────────────────────────────────────────────────────────
    raw_mode = get("OPERATING_MODE", get("HOSTING_MODE", "free")).lower()
    if raw_mode not in OPERATING_MODES:
        raise ConfigError(
            f"OPERATING_MODE={raw_mode!r} is not valid. Choose one of: {', '.join(OPERATING_MODES)}"
        )
    config.mode = HostingMode(raw_mode)
    config.maintenance_mode = _truthy(get("MAINTENANCE_MODE"), False)
    config.maintenance_reason = get("MAINTENANCE_REASON", "")
    config.discord_client_id = get("DISCORD_CLIENT_ID", "")
    config.discord_client_secret = get("DISCORD_CLIENT_SECRET", "")
    config.snapshot_retention_days = _integer(get("SNAPSHOT_RETENTION_DAYS"), 14, key="SNAPSHOT_RETENTION_DAYS", minimum=0, maximum=365)
    config.audit_retention_days = _integer(get("AUDIT_RETENTION_DAYS"), 90, key="AUDIT_RETENTION_DAYS", minimum=0, maximum=3650)
    config.default_storage_pool = get("DEFAULT_STORAGE_POOL", "default") or "default"
    config.node_max_alloc_pct = _integer(get("NODE_MAX_ALLOC_PCT"), 90, key="NODE_MAX_ALLOC_PCT", minimum=50, maximum=100)

    # ── people / discord ─────────────────────────────────────────────────────
    config.token = get("DISCORD_TOKEN")
    if require_token and not config.token:
        raise ConfigError(
            "DISCORD_TOKEN is missing. Put your bot token in .env "
            "(Discord Developer Portal → Bot → Reset Token)."
        )
    config.owner_id = _integer(get("BOT_OWNER_ID", get("OWNER_ID")), 0, key="BOT_OWNER_ID", minimum=0)
    config.staff_role_id = _integer(get("STAFF_ROLE_ID", get("STAFF_ROLE")), 0, key="STAFF_ROLE_ID", minimum=0)
    config.vps_user_role_id = _integer(get("VPS_USER_ROLE_ID"), 0, key="VPS_USER_ROLE_ID", minimum=0)
    config.free_vps_role_id = _integer(get("FREE_VPS_ROLE_ID"), 0, key="FREE_VPS_ROLE_ID", minimum=0)
    config.paid_vps_role_id = _integer(get("PAID_VPS_ROLE_ID"), 0, key="PAID_VPS_ROLE_ID", minimum=0)
    config.guild_id = _integer(get("GUILD_ID", get("HOME_GUILD_ID")), 0, key="GUILD_ID", minimum=0)
    config.log_channel_id = _integer(get("LOG_CHANNEL_ID"), 0, key="LOG_CHANNEL_ID", minimum=0)
    admin_ids: List[int] = []
    for raw in _split(get("ADMIN_IDS", get("EXTRA_ADMINS", ""))):
        admin_ids.append(_integer(raw, 0, key="ADMIN_IDS", minimum=0))
    if config.owner_id:
        admin_ids.insert(0, config.owner_id)
    config.admin_ids = tuple(dict.fromkeys(i for i in admin_ids if i))
    config.prefix = get("COMMAND_PREFIX", DEFAULT_COMMAND_PREFIX)[:8] or DEFAULT_COMMAND_PREFIX

    # ── secrets / storage ────────────────────────────────────────────────────
    config.secret_key = get("SECRET_KEY")
    data_dir = get("DATA_DIR", str(ROOT_DIR / "data"))
    config.data_dir = Path(data_dir).expanduser()
    if not config.data_dir.is_absolute():
        config.data_dir = ROOT_DIR / config.data_dir
    config.database_path = Path(get("DATABASE_PATH", str(config.data_dir / "hosting.db"))).expanduser()
    if not config.database_path.is_absolute():
        config.database_path = ROOT_DIR / config.database_path
    config.log_level = get("LOG_LEVEL", "INFO").upper()
    if config.log_level not in ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"):
        raise ConfigError(f"LOG_LEVEL={config.log_level!r} is not a valid level")
    config.timezone = get("TIMEZONE", "UTC")
    config.currency = get("CURRENCY", "USD").upper()[:8] or "USD"

    # ── naming ───────────────────────────────────────────────────────────────
    config.naming_scheme = get("NAMING_SCHEME", "slug_seq").lower()
    if config.naming_scheme not in NAMING_SCHEMES:
        raise ConfigError(
            f"NAMING_SCHEME={config.naming_scheme!r} is not valid. "
            f"Choose one of: {', '.join(NAMING_SCHEMES)}"
        )

    # ── cluster ──────────────────────────────────────────────────────────────
    cluster = ClusterOptions()
    cluster.default_driver = get("NODE_DRIVER", "agent").lower()
    if cluster.default_driver not in ("ssh", "agent", "mock"):
        raise ConfigError(f"NODE_DRIVER={cluster.default_driver!r} must be ssh, agent or mock")
    cluster.default_user = get("NODE_USER", "root") or "root"
    cluster.default_region = get("NODE_REGION", "")
    cluster.default_types = tuple(
        _parse_virtualisation(part)
        for part in re.split(r"[+,/ ]", get("NODE_TYPES", "lxc,kvm")) if part.strip()
    ) or (Virtualisation.LXC,)
    cluster.health_interval = _integer(get("NODE_HEALTH_INTERVAL"), 60,
                                       key="NODE_HEALTH_INTERVAL", minimum=10, maximum=3600)
    cluster.health_timeout = _float(get("NODE_HEALTH_TIMEOUT"), 4.0,
                                    key="NODE_HEALTH_TIMEOUT", minimum=0.5, maximum=60)
    cluster.health_offline_after = _integer(get("NODE_HEALTH_FAILS"), 3,
                                            key="NODE_HEALTH_FAILS", minimum=1, maximum=20)
    cluster.simulated_health = _truthy(get("SIMULATED_HEALTH_CHECK", "true"), True)
    cluster.simulated_online_chance = _float(get("SIMULATED_ONLINE_CHANCE"), 0.9,
                                             key="SIMULATED_ONLINE_CHANCE", minimum=0.0, maximum=1.0)
    cluster.command_timeout = _integer(get("COMMAND_TIMEOUT"), 120, key="COMMAND_TIMEOUT",
                                       minimum=5, maximum=3600)
    cluster.provisioning_timeout = _integer(get("PROVISIONING_TIMEOUT"), 600,
                                            key="PROVISIONING_TIMEOUT", minimum=30, maximum=7200)
    cluster.ssh_key_path = get("SSH_KEY_PATH", "")
    cluster.known_hosts_path = get("SSH_KNOWN_HOSTS", "")
    cluster.strict_host_keys = _truthy(get("SSH_STRICT_HOST_KEYS", "false"), False)
    cluster.ipv6_enabled = _truthy(get("IPV6_ENABLED", "false"), False)
    cluster.ipv6_prefix = get("IPV6_PREFIX", "")
    config.cluster = cluster

    # Agent keys follow the same precedence as every other setting: dashboard >
    # process env > file.  Reading *live* ``os.environ`` here instead of the
    # startup snapshot gave the file priority over an injected environment
    # variable, and picked up values this module had itself exported through
    # ``load_dotenv`` on an earlier parse — so a key from one configuration could
    # follow a node of the same name into the next one.
    api_keys = {key: _clean(value)
                for key, value in list(file_values.items()) + list(_STARTUP_ENV.items())
                + list(_RUNTIME_OVERLAY.items()) if key.endswith("_API_KEY")}

    raw_nodes = get("NODES", "")
    nodes: List[NodeSpec] = []
    for index, record in enumerate(_split(raw_nodes), start=1):
        nodes.append(parse_node(record, index=index, api_keys=api_keys,
                                default_user=cluster.default_user,
                                default_region=cluster.default_region,
                                default_types=cluster.default_types,
                                default_driver=cluster.default_driver))
    # ``NODE_HOSTS`` is a friendlier alternative: one node per line/entry with
    # just a name and a Tailscale IP.
    for index, record in enumerate(_split(get("NODE_HOSTS", "")), start=len(nodes) + 1):
        name, _, host = record.partition("=")
        if not host:
            name, host = f"node{index}", name
        nodes.append(parse_node(f"{name}:{host}", index=index, api_keys=api_keys,
                                default_user=cluster.default_user,
                                default_region=cluster.default_region,
                                default_types=cluster.default_types,
                                default_driver=cluster.default_driver))
    seen: Dict[str, NodeSpec] = {}
    for node in nodes:
        if node.name in seen:
            raise ConfigError(f"Node name {node.name!r} is declared twice in NODES")
        seen[node.name] = node
    config.nodes = list(seen.values())

    # ── limits (free mode defaults) ──────────────────────────────────────────
    limits = Limits()
    limits.max_servers_per_user = _integer(get("MAX_VPS_PER_USER", get("FREE_MAX_SERVERS")),
                                           limits.max_servers_per_user,
                                           key="MAX_VPS_PER_USER", minimum=0, maximum=1000)
    limits.max_servers_global = _integer(get("MAX_VPS_GLOBAL", get("FREE_MAX_GLOBAL")),
                                         limits.max_servers_global,
                                         key="MAX_VPS_GLOBAL", minimum=0, maximum=100000)
    limits.ram_mb = _parse_ram(get("FREE_RAM", get("DEFAULT_RAM", "4GB")),
                               default=limits.ram_mb, key="FREE_RAM")
    limits.vcpu = _integer(get("FREE_VCPU", get("DEFAULT_VCPU")), limits.vcpu,
                           key="FREE_VCPU", minimum=1, maximum=256)
    limits.disk_gb = _parse_size_gb(get("FREE_DISK", get("DEFAULT_DISK", "")),
                                    default=limits.disk_gb, key="FREE_DISK")
    limits.ports = _integer(get("FREE_PORTS", get("DEFAULT_PORTS")), limits.ports,
                            key="FREE_PORTS", minimum=0, maximum=512)
    limits.lifetime_days = _integer(get("FREE_LIFETIME_DAYS", get("VPS_LIFETIME_DAYS")),
                                    limits.lifetime_days, key="FREE_LIFETIME_DAYS",
                                    minimum=0, maximum=3650)
    limits.renew_days = _integer(get("RENEW_DAYS"), limits.renew_days, key="RENEW_DAYS",
                                 minimum=1, maximum=3650)
    limits.renew_window_days = _integer(get("RENEW_WINDOW_DAYS"), limits.renew_window_days,
                                        key="RENEW_WINDOW_DAYS", minimum=0, maximum=365)
    limits.cooldown_hours = _integer(get("CREATE_COOLDOWN_HOURS"), limits.cooldown_hours,
                                     key="CREATE_COOLDOWN_HOURS", minimum=0, maximum=720)
    limits.min_port = _integer(get("MIN_FORWARD_PORT"), limits.min_port, key="MIN_FORWARD_PORT",
                               minimum=1, maximum=65535)
    limits.max_port = _integer(get("MAX_FORWARD_PORT"), limits.max_port, key="MAX_FORWARD_PORT",
                               minimum=1, maximum=65535)
    if limits.min_port > limits.max_port:
        raise ConfigError("MIN_FORWARD_PORT must not be larger than MAX_FORWARD_PORT")
    limits.allowed_types = tuple(
        _parse_virtualisation(part)
        for part in re.split(r"[+,/ ]", get("ALLOWED_VPS_TYPES", "lxc,kvm")) if part.strip()
    ) or (Virtualisation.LXC,)
    limits.autosuspend_on_expiry = _truthy(get("EXPIRATION_AUTO_SUSPEND", "true"), True)
    limits.wipe_after_days = _integer(get("EXPIRED_WIPE_DAYS"), limits.wipe_after_days,
                                      key="EXPIRED_WIPE_DAYS", minimum=1, maximum=365)
    config.limits = limits

    # ── plans ────────────────────────────────────────────────────────────────
    # The billing period is read once and stamped onto every plan of its kind.
    # It is kept on the config as well so the admin dashboard can show the value
    # in force rather than only what a plan happens to carry.
    invite_period = _integer(get("INVITE_PERIOD_DAYS"), 30,
                             key="INVITE_PERIOD_DAYS", minimum=1)
    paid_period = _integer(get("PAID_PERIOD_DAYS"), 30,
                           key="PAID_PERIOD_DAYS", minimum=1)
    config.invite_period_days = invite_period
    config.paid_period_days = paid_period
    invite_plans = _collect_plans(get, file_values, "INVITE_PLAN", kind="invite",
                                  currency=config.currency, period_days=invite_period)
    paid_plans = _collect_plans(get, file_values, "PAID_PLAN", kind="paid",
                                currency=config.currency, period_days=paid_period)

    # The plan lists are free-form: the admin dashboard adds, removes and
    # reorders them, so only "invite/paid mode with no plans at all" is an error.
    if config.mode is HostingMode.INVITE and not invite_plans:
        raise ConfigError(
            "OPERATING_MODE=invite but no invite plans are defined. Add them in the admin "
            "dashboard (Plans → Invite → Seed defaults), or set INVITE_PLAN_1 … in .env."
        )
    if config.mode is HostingMode.PAID and not paid_plans:
        raise ConfigError(
            "OPERATING_MODE=paid but no paid plans are defined. Add them in the admin "
            "dashboard (Plans → Paid → Seed defaults), or set PAID_PLAN_1 … in .env."
        )

    config.invite_plans = invite_plans
    config.paid_plans = paid_plans
    config.fallback_plan = parse_plan(
        get("FREE_PLAN", _FALLBACK_INVITE_PLAN), kind="invite", index=0,
        currency=config.currency,
        period_days=invite_period,
    )
    # In free mode the .env limits are the plan, so keep them consistent.
    if config.mode is HostingMode.FREE:
        config.fallback_plan = Plan(
            key="free",
            name=get("FREE_PLAN_NAME", "Free"),
            max_servers=limits.max_servers_per_user or 1,
            ram_mb=limits.ram_mb,
            vcpu=limits.vcpu,
            disk_gb=limits.disk_gb,
            ports=limits.ports,
            lifetime_days=limits.lifetime_days,
            allow_ssh=22,
            extras=tuple(
                flag.lower() for flag in re.split(r"[,; ]+", get("FREE_EXTRAS", "")) if flag
            ),
            allowed_types=limits.allowed_types,
        )

    # ── invites ──────────────────────────────────────────────────────────────
    config.invite_reward_per_join = _integer(get("INVITE_REWARD_PER_JOIN"), 1,
                                             key="INVITE_REWARD_PER_JOIN", minimum=0, maximum=1000)
    config.invite_bonus_per_stay_hours = _integer(get("INVITE_BONUS_PER_STAY_HOURS"), 0,
                                                  key="INVITE_BONUS_PER_STAY_HOURS",
                                                  minimum=0, maximum=1000)
    config.starting_invites = _integer(get("STARTING_INVITES"), 0, key="STARTING_INVITES",
                                       minimum=0, maximum=100000)
    config.max_invites_per_user = _integer(get("MAX_INVITES"), 100000, key="MAX_INVITES",
                                           minimum=1, maximum=10_000_000)

    # ── live dashboard ───────────────────────────────────────────────────────
    config.dashboard_enabled = _truthy(get("DASHBOARD_ENABLED", "true"), True)
    config.dashboard_channel_id = _integer(
        get("DASHBOARD_CHANNEL_ID", get("STATUS_CHANNEL_ID")), 0,
        key="DASHBOARD_CHANNEL_ID", minimum=0)
    config.dashboard_refresh = _integer(get("DASHBOARD_REFRESH"), 20,
                                        key="DASHBOARD_REFRESH", minimum=5, maximum=600)
    config.dashboard_title = get("DASHBOARD_TITLE", config.dashboard_title)
    config.dashboard_web = _truthy(get("DASHBOARD_WEB", "true"), True)

    # ── web console ──────────────────────────────────────────────────────────
    config.web_console_enabled = _truthy(get("WEB_CONSOLE_ENABLED", "false"), False)
    config.web_console_host = get("WEB_CONSOLE_HOST", "127.0.0.1")
    config.web_console_port = _integer(get("WEB_CONSOLE_PORT"), 8788, key="WEB_CONSOLE_PORT",
                                       minimum=1, maximum=65535)
    config.web_console_public_base = get("WEB_CONSOLE_PUBLIC_URL", "")
    config.web_console_pin = _truthy(get("WEB_CONSOLE_PIN", "false"), False)

    # ── misc ─────────────────────────────────────────────────────────────────
    config.admin_web_enabled = _truthy(get("ADMIN_WEB_ENABLED", "true"), True)
    config.admin_username = get("ADMIN_USERNAME", "admin") or "admin"
    config.admin_password = get("ADMIN_PASSWORD", "")
    config.admin_secret = get("ADMIN_SECRET")
    config.admin_session_hours = _integer(get("ADMIN_SESSION_HOURS"), 12,
                                          key="ADMIN_SESSION_HOURS", minimum=1, maximum=720)
    config.admin_max_attempts = _integer(get("ADMIN_MAX_ATTEMPTS"), 8,
                                         key="ADMIN_MAX_ATTEMPTS", minimum=3, maximum=100)

    config.motd = get("HOST_MOTD", "")
    config.free_tier_enabled = _truthy(
        get("FREE_TIER_ENABLED"), config.mode in (HostingMode.FREE, HostingMode.HYBRID)
    )
    config.invite_plans_enabled = _truthy(
        get("INVITE_PLANS_ENABLED"), config.mode is HostingMode.INVITE
    )
    config.paid_plans_enabled = _truthy(
        get("PAID_PLANS_ENABLED"), config.mode in (HostingMode.PAID, HostingMode.HYBRID)
    )
    config.plan_channel_id = _integer(get("PLAN_CHANNEL_ID"), 0, key="PLAN_CHANNEL_ID", minimum=0)
    config.welcome_dm = _truthy(get("WELCOME_DM", "true"), True)
    config.dm_credentials = _truthy(get("DM_CREDENTIALS", "true"), True)

    modelled = {
        "HOSTING_NAME", "HOSTING_TAGLINE", "HOSTING_MODE", "OPERATING_MODE", "DEVELOPER",
        "OWNER_NAME", "CREDIT_LINE", "POWERED_BY", "BOT_VERSION", "BRAND_COLOR",
        "SUCCESS_COLOR", "DANGER_COLOR", "WARNING_COLOR", "INFO_COLOR", "NETWORK_COLOR",
        "NODE_COLOR", "VAULT_COLOR", "DARK_COLOR", "BANNER_URL", "ICON_URL", "BOT_ICON_URL",
        "SUPPORT_URL", "WEBSITE", "DISCORD_TOKEN", "BOT_OWNER_ID", "OWNER_ID", "STAFF_ROLE_ID",
        "STAFF_ROLE", "GUILD_ID", "HOME_GUILD_ID", "LOG_CHANNEL_ID", "ADMIN_IDS",
        "EXTRA_ADMINS", "COMMAND_PREFIX", "SECRET_KEY", "DATA_DIR", "DATABASE_PATH",
        "LOG_LEVEL", "TIMEZONE", "CURRENCY", "NAMING_SCHEME", "NODES", "NODE_HOSTS",
        "NODE_DRIVER", "NODE_USER", "NODE_REGION", "NODE_TYPES", "NODE_HEALTH_INTERVAL",
        "NODE_HEALTH_TIMEOUT", "NODE_HEALTH_FAILS", "SIMULATED_HEALTH_CHECK",
        "SIMULATED_ONLINE_CHANCE", "COMMAND_TIMEOUT", "PROVISIONING_TIMEOUT", "SSH_KEY_PATH",
        "SSH_KNOWN_HOSTS", "SSH_STRICT_HOST_KEYS", "IPV6_ENABLED", "IPV6_PREFIX",
        "MAX_VPS_PER_USER", "MAX_VPS_GLOBAL", "FREE_MAX_SERVERS", "FREE_MAX_GLOBAL",
        "FREE_RAM", "FREE_VCPU", "FREE_DISK", "FREE_PORTS", "FREE_LIFETIME_DAYS",
        "DEFAULT_RAM", "DEFAULT_VCPU", "DEFAULT_DISK", "DEFAULT_PORTS", "VPS_LIFETIME_DAYS",
        "RENEW_DAYS", "RENEW_WINDOW_DAYS", "CREATE_COOLDOWN_HOURS", "MIN_FORWARD_PORT",
        "MAX_FORWARD_PORT", "ALLOWED_VPS_TYPES", "EXPIRATION_AUTO_SUSPEND", "EXPIRED_WIPE_DAYS",
        "INVITE_REWARD_PER_JOIN", "INVITE_BONUS_PER_STAY_HOURS", "STARTING_INVITES",
        "MAX_INVITES", "INVITE_PERIOD_DAYS", "PAID_PERIOD_DAYS", "FREE_PLAN", "FREE_PLAN_NAME",
        "FREE_EXTRAS", "WEB_CONSOLE_ENABLED", "WEB_CONSOLE_HOST", "WEB_CONSOLE_PORT",
        "WEB_CONSOLE_PUBLIC_URL", "WEB_CONSOLE_PIN", "HOST_MOTD", "WELCOME_DM",
        "DASHBOARD_ENABLED", "DASHBOARD_CHANNEL_ID", "STATUS_CHANNEL_ID",
        "DASHBOARD_REFRESH", "DASHBOARD_TITLE", "DASHBOARD_WEB", "DASHBOARD_COLOR",
        "PLUM_COLOR", "ACCENT_COLOR", "SECONDARY_COLOR",
        "DM_CREDENTIALS", "DEFAULT_OS",
        "FREE_TIER_ENABLED", "INVITE_PLANS_ENABLED", "PAID_PLANS_ENABLED", "PLAN_CHANNEL_ID",
        "ADMIN_WEB_ENABLED", "ADMIN_USERNAME", "ADMIN_PASSWORD", "ADMIN_SECRET", "ADMIN_SESSION_HOURS", "ADMIN_MAX_ATTEMPTS",
    }
    config.extra = {
        key: _clean(value)
        for key, value in {**file_values, **_RUNTIME_OVERLAY}.items()
        if key not in modelled and not key.endswith("_API_KEY")
        and _clean(value)
        and not re.fullmatch(r"(INVITE|PAID)_PLAN_\d+", key)
    }

    _validate(config, known_keys)
    return config


def _collect_plans(get: Any, file_values: Dict[str, str], prefix: str, *, kind: str,
                   currency: str, period_days: int) -> List[Plan]:
    """Gather ``<PREFIX>_1`` … ``<PREFIX>_n`` in numeric order."""
    found: List[Tuple[int, str]] = []
    # Precedence mirrors ``get()``: a variable that was already in the process
    # environment when the bot started wins, but a value this module exported on
    # an earlier ``load_config`` call must not shadow the file being read now —
    # otherwise reloading a changed plan list would be impossible.
    sources: Dict[str, str] = {key: value for key, value in os.environ.items() if value}
    startup = _STARTUP_ENV or {}
    for key, value in file_values.items():
        if value and key not in startup:
            sources[key] = value
    # The dashboard overlay wins outright and can also *delete* a plan: an empty
    # value drops the key so a plan removed in the admin UI is gone on reload.
    for key, value in _RUNTIME_OVERLAY.items():
        if _clean(value):
            sources[key] = _clean(value)
        else:
            sources.pop(key, None)
    for key, value in sources.items():
        match = re.fullmatch(rf"{prefix}_(\d+)", key)
        if match and _clean(value):
            found.append((int(match.group(1)), _clean(value)))
    found.sort(key=lambda item: item[0])
    plans: List[Plan] = []
    for index, (_, raw) in enumerate(found, start=1):
        plans.append(parse_plan(raw, kind=kind, index=index, currency=currency,
                                period_days=period_days))
    keys = [plan.key for plan in plans]
    duplicates = {key for key in keys if keys.count(key) > 1}
    if duplicates:
        raise ConfigError(
            f"Duplicate {kind} plan name(s): {', '.join(sorted(duplicates))}. Plan names must be unique."
        )
    return plans


def _validate(config: Config, known_keys: Iterable[str]) -> None:
    """Cross-field checks that a single value cannot express."""
    if config.mode is not HostingMode.FREE and not config.nodes:
        LOGGER.warning(
            "No NODES are configured; %s mode still needs at least one node to place servers on.",
            config.mode.value,
        )
    if not config.nodes:
        LOGGER.warning("NODES is empty — the cluster manager will have nothing to monitor.")
    if not config.secret_key:
        LOGGER.warning(
            "SECRET_KEY is empty; server passwords will be stored with a derived key. "
            "Set a long random SECRET_KEY in .env for production."
        )
    if not config.admin_ids:
        LOGGER.warning("No BOT_OWNER_ID / ADMIN_IDS set; admin commands will be unusable.")
    if config.web_console_enabled and config.web_console_host in ("127.0.0.1", "localhost") \
            and not config.web_console_public_base:
        LOGGER.warning(
            "WEB_CONSOLE_ENABLED is on but WEB_CONSOLE_HOST is loopback; links will only "
            "work on the bot's own machine. Set WEB_CONSOLE_HOST=0.0.0.0 and "
            "WEB_CONSOLE_PUBLIC_URL to the address users should open."
        )
    for node in config.nodes:
        if node.driver == "ssh" and not node.is_tailscale and not _is_private(node.host):
            LOGGER.warning(
                "Node %r uses host %r which is neither a Tailscale IP nor a private address. "
                "Prefer the node's Tailscale IP so no public IPv4 is needed.",
                node.name, node.host,
            )


def _is_private(host: str) -> bool:
    try:
        import ipaddress

        return ipaddress.ip_address(host).is_private
    except Exception:
        return False


def local_ipv4() -> str:
    """Best-effort local address of this machine (used in status embeds)."""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("100.64.0.1", 53))
        return str(sock.getsockname()[0])
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"
    finally:
        if sock is not None:
            sock.close()


__all__ = [
    "Branding",
    "ClusterOptions",
    "Config",
    "ConfigError",
    "DEFAULT_BRAND",
    "HostingMode",
    "Limits",
    "NAMING_SCHEMES",
    "NodeSpec",
    "NodeStatus",
    "OPERATING_MODES",
    "Plan",
    "ROOT_DIR",
    "VPS_TYPES",
    "Virtualisation",
    "load_config",
    "local_ipv4",
    "parse_node",
    "parse_plan",
]
