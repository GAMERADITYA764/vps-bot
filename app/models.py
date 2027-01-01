"""
Shared models
=============

Plain dataclasses that cross layer boundaries: what a server *should* be
(:class:`ServerBlueprint`), what it *is* (:class:`ServerInfo`), the credentials
handed to a user (:class:`Credentials`) and the result of a node operation
(:class:`NodeResult`).

They live in their own module so :mod:`app.drivers`, :mod:`app.services` and
:mod:`app.commands` can all depend on them without importing each other.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import util
from .config import HostingMode, NodeSpec, Plan, Virtualisation

# ── operating systems the node images are known to have ──────────────────────
#: ``key -> (label, LXD/Incus image remote path, KVM cloud image flavour)``
OS_CATALOGUE: Dict[str, Tuple[str, str, str]] = {
    "ubuntu:24.04": ("Ubuntu 24.04 LTS", "images:ubuntu/24.04/cloud", "ubuntu/noble"),
    "ubuntu:22.04": ("Ubuntu 22.04 LTS", "images:ubuntu/22.04/cloud", "ubuntu/jammy"),
    "ubuntu:20.04": ("Ubuntu 20.04 LTS", "images:ubuntu/20.04/cloud", "ubuntu/focal"),
    "debian:13": ("Debian 13 (trixie)", "images:debian/13/cloud", "debian/trixie"),
    "debian:12": ("Debian 12 (bookworm)", "images:debian/12/cloud", "debian/bookworm"),
    "debian:11": ("Debian 11 (bullseye)", "images:debian/11/cloud", "debian/bullseye"),
    "almalinux:9": ("AlmaLinux 9", "images:almalinux/9/cloud", "almalinux/9"),
    "rockylinux:9": ("Rocky Linux 9", "images:rockylinux/9/cloud", "rocky/9"),
    "fedora:41": ("Fedora 41", "images:fedora/41/cloud", "fedora/41"),
    "alpine:3.20": ("Alpine 3.20", "images:alpine/3.20/cloud", "alpine/v3.20"),
    "archlinux:current": ("Arch Linux", "images:archlinux/current", "archlinux/current"),
    "opensuse:15.6": ("openSUSE Leap 15.6", "images:opensuse/15.6/cloud", "opensuse/15.6"),
}

DEFAULT_OS = "ubuntu:24.04"

#: States a server can be in. Kept as strings so they can round-trip to SQLite.
STATES: Tuple[str, ...] = (
    "building", "running", "stopped", "restarting", "suspended", "error", "deleting",
)


def os_choices() -> List[Tuple[str, str]]:
    """``(key, label)`` pairs for the OS picker, ordered as in the catalogue."""
    return [(key, label) for key, (label, _, _) in OS_CATALOGUE.items()]


def os_label(key: str) -> str:
    entry = OS_CATALOGUE.get(str(key).lower())
    return entry[0] if entry else str(key or "unknown")


def os_image(key: str, kind: Virtualisation) -> str:
    """The image reference a driver should use for ``key``."""
    entry = OS_CATALOGUE.get(str(key).lower())
    if not entry:
        return key
    return entry[1] if kind is Virtualisation.LXC else entry[2]


def os_family(key: str) -> str:
    """``ubuntu`` / ``debian`` / ``alpine`` / ``rhel`` / ``suse`` / ``arch``."""
    name = str(key).split(":", 1)[0].lower()
    if name in ("almalinux", "rockylinux", "centos", "fedora", "rhel"):
        return "rhel"
    if name in ("opensuse", "sles"):
        return "suse"
    if name in ("ubuntu", "debian", "alpine", "arch"):
        return name
    return "debian"


# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class ServerBlueprint:
    """What the user asked for, before anything touches a node."""

    name: str
    user_id: str
    node: str
    kind: Virtualisation = Virtualisation.LXC
    os: str = DEFAULT_OS
    ram_mb: int = 1024
    vcpu: int = 1
    disk_gb: int = 10
    ssh_port: int = 22
    ssh_user: str = "root"
    password: str = ""
    ipv6: bool = False
    hostname: str = ""
    plan_key: str = ""
    lifetime_days: int = 0
    labels: Dict[str, str] = field(default_factory=dict)
    extras: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.kind, str):
            self.kind = Virtualisation(self.kind.lower())
        self.hostname = self.hostname or self.name

    @property
    def expires_at(self) -> Optional[datetime]:
        if not self.lifetime_days:
            return None
        return util.utcnow() + timedelta(days=self.lifetime_days)

    @property
    def specs(self) -> str:
        return f"{util.mb_to_text(self.ram_mb)} RAM • {self.vcpu} vCPU • {self.disk_gb} GB disk"

    @property
    def ram_bytes(self) -> int:
        return int(self.ram_mb) * 1024 * 1024

    @property
    def disk_bytes(self) -> int:
        return int(self.disk_gb) * 1024 ** 3

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "ServerBlueprint":
        return cls(
            name=str(row.get("name", "")),
            user_id=str(row.get("user_id", "")),
            node=str(row.get("node", "")),
            kind=Virtualisation(str(row.get("type", "lxc")).lower()),
            os=str(row.get("os") or DEFAULT_OS),
            ram_mb=int(row.get("ram_mb", 1024) or 1024),
            vcpu=int(row.get("vcpu", 1) or 1),
            disk_gb=int(row.get("disk_gb", 10) or 10),
            ssh_port=int(row.get("ssh_port", 0) or 0),
            ssh_user=str(row.get("ssh_user") or "root"),
            password=str(row.get("password") or ""),
            plan_key=str(row.get("plan_key") or ""),
            labels=dict(row.get("labels") or {}),
        )


@dataclass
class Credentials:
    """What a user needs to log in. Only ever sent by DM."""

    name: str
    host: str
    port: int = 22
    user: str = "root"
    password: str = ""
    ipv6: str = ""
    node: str = ""
    kind: Virtualisation = Virtualisation.LXC
    console_url: str = ""
    console_pin: str = ""

    @property
    def ssh_command(self) -> str:
        target = f"{self.user}@{self.host}"
        port = f" -p {self.port}" if self.port and self.port != 22 else ""
        return f"ssh{port} {target}"

    def as_lines(self) -> List[str]:
        lines = [
            f"**Server** `{self.name}` ({self.kind.value.upper()} on `{self.node}`)",
            f"**Address** `{self.host}`" + (f" / IPv6 `{self.ipv6}`" if self.ipv6 else ""),
            f"**SSH** `{self.ssh_command}`",
            f"**User** `{self.user}`",
            f"**Password** `{self.password}`" if self.password else "**Password** *(set with SSH keys)*",
        ]
        if self.console_url:
            lines.append(f"**Browser console** {self.console_url}")
            if self.console_pin:
                lines.append(f"**Console PIN** `{self.console_pin}`")
        return lines


@dataclass
class ServerInfo:
    """Live state of a server as reported by its node."""

    name: str
    state: str = "unknown"
    kind: Virtualisation = Virtualisation.LXC
    node: str = ""
    pid: int = 0
    ipv4: str = ""
    ipv6: str = ""
    cpu: float = 0.0
    ram_used_mb: float = 0.0
    ram_total_mb: float = 0.0
    disk_used_gb: float = 0.0
    disk_total_gb: float = 0.0
    net_in: float = 0.0
    net_out: float = 0.0
    uptime_seconds: float = 0.0
    processes: int = 0
    created_at: Optional[datetime] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def running(self) -> bool:
        return self.state in ("running", "started", "active", "online")

    @property
    def ram_percent(self) -> float:
        return util.percent(self.ram_used_mb, self.ram_total_mb)

    @property
    def disk_percent(self) -> float:
        return util.percent(self.disk_used_gb, self.disk_total_gb)

    @property
    def specs(self) -> str:
        return (
            f"{util.mb_to_text(self.ram_total_mb)} RAM • "
            f"{util.format_bytes(self.disk_total_gb * 1024 ** 3)} disk"
        )


@dataclass
class NodeResult:
    """Outcome of one node operation."""

    ok: bool
    message: str = ""
    stdout: str = ""
    stderr: str = ""
    code: int = 0
    seconds: float = 0.0
    data: Dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.ok

    @property
    def detail(self) -> str:
        """Best available explanation, safe to show in an embed."""
        text = self.message or self.stderr.strip() or self.stdout.strip()
        return util.truncate(util.strip_control(text), 900) or ("OK" if self.ok else "failed")

    @classmethod
    def failure(cls, message: str, **kwargs: Any) -> "NodeResult":
        return cls(False, message=message, **kwargs)

    @classmethod
    def success(cls, message: str = "OK", **kwargs: Any) -> "NodeResult":
        return cls(True, message=message, **kwargs)


@dataclass
class PingResult:
    """Health-check reply from a driver."""

    ok: bool
    message: str = ""
    load: Optional[Dict[str, Any]] = None
    seconds: float = 0.0


@dataclass
class Forward:
    """A port forward from a node's public/Tailscale port into a server."""

    id: int = 0
    server: str = ""
    user_id: str = ""
    guest_port: int = 0
    host_port: int = 0
    protocol: str = "both"
    node: str = ""
    created_at: Optional[datetime] = None

    @property
    def label(self) -> str:
        return f"`{self.host_port}` → `{self.server}:{self.guest_port}` ({self.protocol})"

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "Forward":
        return cls(
            id=int(row.get("id", 0) or 0),
            server=str(row.get("server", "")),
            user_id=str(row.get("user_id", "")),
            guest_port=int(row.get("guest_port", 0) or 0),
            host_port=int(row.get("host_port", 0) or 0),
            protocol=str(row.get("protocol", "both")),
            node=str(row.get("node", "")),
            created_at=util.parse_iso(row.get("created_at")),
        )


__all__ = [
    "Credentials", "DEFAULT_OS", "Forward", "NodeResult", "OS_CATALOGUE", "PingResult",
    "STATES", "ServerBlueprint", "ServerInfo", "os_choices", "os_family", "os_image",
    "os_label",
]
