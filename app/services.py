"""
Services
========

The orchestration layer between Discord and the nodes.  Commands and views stay
thin: they collect intent, call a service method, and render the result.  All
the real work — naming, placement, provisioning steps, port allocation,
renewals, expiry sweeps — lives here.

Why a layer of its own
----------------------
* It is testable without Discord.  The test-suite drives
  :class:`ServerService` against a :class:`~app.drivers.MockDriver` and asserts
  on the returned :class:`~app.models.NodeResult` objects.
* It keeps the *transactional* parts together: a deployment must record the
  server row, allocate the SSH forward, store the encrypted password and write
  the audit entry, or roll back.  Spreading that across command callbacks is
  how half-created servers happen.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import discord

from . import theme, util
from .cluster import ClusterManager, Node
from .config import Config, HostingMode, NodeStatus, Plan, Virtualisation
from .db import Repository
from .drivers import NodeDriver, build_driver
from .entitlement import Entitlement, EntitlementService
from .invites import InviteService
from .models import (
    Credentials,
    DEFAULT_OS,
    Forward,
    NodeResult,
    ServerBlueprint,
    ServerInfo,
    os_choices,
    os_label,
)
from .security import AuditLog, Guard, PermissionDenied, RateLimiter
from .settings import SettingsService

LOGGER = logging.getLogger("services")

#: Provisioning steps shown in the live progress panel.
PROVISION_STEPS: Tuple[str, ...] = (
    "Reserve the name",
    "Pick a node",
    "Pull the OS image",
    "Create the instance",
    "Apply CPU / RAM / disk limits",
    "Attach the Tailscale network",
    "Install and configure SSH",
    "Open the SSH port",
    "Harden the instance",
    "Apply hosting branding",
    "Run the first health check",
)

#: Steps for a rebuild (fewer, because the name and network stay).
REBUILD_STEPS: Tuple[str, ...] = (
    "Snapshot the old configuration",
    "Stop and remove the old instance",
    "Pull the OS image",
    "Create the new instance",
    "Apply CPU / RAM / disk limits",
    "Install and configure SSH",
    "Re-create the port forwards",
    "Harden the instance",
    "Run the first health check",
)

StepCallback = Callable[[int, str, str], Any]


# ═════════════════════════════════════════════════════════════════════════════
# Naming
# ═════════════════════════════════════════════════════════════════════════════


class NamingService:
    """Turns a Discord user into a professional server name.

    Two schemes, chosen with ``NAMING_SCHEME`` in ``.env``:

    ``slug_seq`` (default)
        ``<slug>-vps1``, ``<slug>-vps2`` … — the reference hosting's pattern,
        kept because users already know it.  ``Gamer Aditya`` becomes
        ``gamer-aditya-vps1``.
    ``brand_seq``
        ``<host-prefix>-<slug>-<n>``, e.g. ``ac-gamer-01`` for a hosting whose
        name starts with "Ac".  Reads more like a commercial provider and
        collides far less often when two members share a display name.

    Both schemes guarantee uniqueness: if a name is taken the sequence number
    advances until a free one is found, and the search is bounded so a hostile
    database cannot make it spin.
    """

    def __init__(self, config: Config, repo: Repository) -> None:
        self.config = config
        self.repo = repo
        self.scheme = config.naming_scheme
        self.prefix = self._host_prefix(config.branding.name)

    @staticmethod
    def _host_prefix(hosting_name: str) -> str:
        """Two-to-four letter abbreviation of the hosting name (``Atyro Cloud`` -> ``ac``)."""
        words = [w for w in re.split(r"[^A-Za-z0-9]+", hosting_name) if w]
        if len(words) >= 2:
            head = "".join(w[0] for w in words[:4])
        elif words:
            head = words[0][:3]
        else:
            head = "vps"
        return re.sub(r"[^a-z0-9]", "", head.lower())[:4] or "vps"

    def slug_for(self, user: Any) -> str:
        """The user's part of the name."""
        display = getattr(user, "display_name", None) or getattr(user, "name", None) or ""
        slug = util.slugify(display, max_length=16)
        if slug in ("user", ""):
            slug = "user"
        return slug

    def next_name(self, user: Any, *, kind: Virtualisation = Virtualisation.LXC,
                  suffix: str = "vps") -> str:
        """The next free name for ``user``."""
        slug = self.slug_for(user)
        existing = {row["name"] for row in self.repo.servers_of(
            getattr(user, "id", user), include_shared=False)}
        existing.update(self.repo.server_names())
        if self.scheme == "brand_seq":
            for index in range(1, 1000):
                candidate = f"{self.prefix}-{slug}-{index:02d}"[:60]
                if candidate not in existing and util.validate_name(candidate).ok:
                    return candidate
        else:
            for index in range(1, 1000):
                candidate = f"{slug}-{suffix}{index}"[:60]
                if candidate not in existing and util.validate_name(candidate).ok:
                    return candidate
        # Extremely unlikely fallback: append a short random token.
        token = util.generate_token(3).lower()[:4]
        return f"{slug}-{token}"[:60]

    def sequence_of(self, user: Any) -> int:
        """How many servers this user already has (1-based next index)."""
        return self.repo.count_servers(getattr(user, "id", user)) + 1

    def explain(self, user: Any) -> str:
        """One line describing the active scheme — used in ``!help``."""
        slug = self.slug_for(user)
        if self.scheme == "brand_seq":
            return f"`{self.prefix}-{slug}-01`, `{self.prefix}-{slug}-02`, …"
        return f"`{slug}-vps1`, `{slug}-vps2`, …"


# ═════════════════════════════════════════════════════════════════════════════
# Ports
# ═════════════════════════════════════════════════════════════════════════════


class PortService:
    """Host-port allocation and forward bookkeeping.

    A forward maps a port on the **node** (reachable over its Tailscale IP, or
    over a public IP if the node has one) to a port inside the server.  For LXC
    that is a proxy device; for KVM it is a DNAT rule — the driver decides.
    """

    def __init__(self, config: Config, repo: Repository, cluster: ClusterManager,
                 audit: AuditLog, entitlements: Optional["EntitlementService"] = None) -> None:
        self.config = config
        self.repo = repo
        self.cluster = cluster
        self.audit = audit
        #: Set by :class:`Services` so the plan's port quota can be enforced
        #: here, where every caller (slash, prefix, button, deploy) passes.
        self.entitlements = entitlements
        self._lock = asyncio.Lock()

    def allocate_host_port(self, wanted: int = 0) -> int:
        """A free port on the node, inside the configured range.

        ``wanted`` is honoured when it is free (useful for "forward 25565 to
        25565"); otherwise the first free port above the range start is used.
        """
        low = self.config.limits.min_port
        high = self.config.limits.max_port
        taken = set(self.repo.used_host_ports())
        if wanted and low <= wanted <= high and wanted not in taken:
            return int(wanted)
        for candidate in range(low, high + 1):
            if candidate not in taken:
                return candidate
        raise PermissionDenied(
            f"No free host ports left in {low}-{high}. Raise MAX_FORWARD_PORT or remove forwards.",
            title="Port pool exhausted",
        )

    async def add(self, server: Dict[str, Any], guest_port: int, *,
                  host_port: int = 0, protocol: str = "both",
                  user_id: Any = None) -> NodeResult:
        """Create a forward on the node and record it."""
        name = str(server["name"])
        kind = Virtualisation(str(server.get("type", "lxc")).lower())
        node = self.cluster.get(server.get("node", ""))
        # Two different ports, two different rules.  The guest port lives inside
        # the member's own server, so any port is legitimate there — 22 for SSH,
        # 80/443 for a site, 25565 for a game server.  The host port sits on a
        # node shared with everybody else, so it must stay inside
        # MIN_FORWARD_PORT..MAX_FORWARD_PORT (see allocate_host_port).  Applying
        # the host rule to the guest port silently refused the SSH forward every
        # deployment creates, leaving members pointed at the node's own sshd.
        verdict = util.validate_port(guest_port)
        if not verdict.ok:
            return NodeResult.failure(f"Guest port: {verdict.message}")
        if protocol not in ("tcp", "udp", "both"):
            return NodeResult.failure("Protocol must be tcp, udp or both")
        if node is None:
            return NodeResult.failure(f"Node `{server.get('node')}` is not in the cluster")
        if not node.healthy:
            return NodeResult.failure(f"`{node.name}` is {node.status.value} — try again later")

        existing = self.repo.forwards_for(name)
        if any(int(row["guest_port"]) == int(guest_port) for row in existing):
            return NodeResult.failure(f"Port {guest_port} is already forwarded on `{name}`")

        owner = user_id or server.get("user_id")
        if owner and self.entitlements is not None:
            entitlement = self.entitlements.for_user(owner, refresh=True)
            if entitlement.ports and entitlement.ports_left <= 0:
                return NodeResult.failure(
                    f"All **{entitlement.ports}** port-forward slot(s) of "
                    f"**{entitlement.plan.name}** are in use. Remove a forward with "
                    f"`{self.config.prefix}ports remove`, or upgrade for more."
                )

        async with self._lock:
            try:
                allocated = self.allocate_host_port(host_port)
            except PermissionDenied as exc:
                return NodeResult.failure(exc.message)
            driver = self._driver(node)
            guest_ip = str(server.get("ipv4") or "") or await driver.local_ip(name, kind)
            result = await driver.forward_port(name, int(guest_port), allocated, kind,
                                               protocol=protocol, guest_ip=guest_ip)
            if not result.ok:
                return result
            self.repo.add_forward(server=name, user_id=user_id or server["user_id"],
                                  guest_port=int(guest_port), host_port=allocated,
                                  protocol=protocol, node=node.name)
        self.audit.record("forward.add", user_id or server["user_id"], target=name,
                          detail=f"{guest_port}->{allocated} ({protocol}) on {node.name}")
        result.data["host_port"] = allocated
        result.data["node"] = node.name
        result.data["node_host"] = node.host
        return result

    async def remove(self, forward_id: int, *, actor: Any = None) -> NodeResult:
        row = self.repo.forward(forward_id)
        if not row:
            return NodeResult.failure(f"Forward `{forward_id}` does not exist")
        node = self.cluster.get(row.get("node") or "")
        kind = Virtualisation.LXC
        server = self.repo.server(row["server"])
        if server:
            kind = Virtualisation(str(server.get("type", "lxc")).lower())
        result = NodeResult(True, "Forward removed")
        if node is not None and node.healthy:
            driver = self._driver(node)
            result = await driver.remove_forward(str(row["server"]), int(row["guest_port"]),
                                                 kind, protocol=str(row.get("protocol", "both")))
        self.repo.delete_forward(forward_id)
        self.audit.record("forward.remove", actor or row.get("user_id"),
                          target=str(row["server"]),
                          detail=f"{row['guest_port']}->{row['host_port']}")
        result.data["host_port"] = int(row["host_port"])
        return result

    async def rebuild_for(self, server: Dict[str, Any], *, actor: Any = None) -> List[str]:
        """Re-apply every stored forward — after a reboot, reinstall or migration."""
        name = str(server["name"])
        kind = Virtualisation(str(server.get("type", "lxc")).lower())
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return []
        driver = self._driver(node)
        guest_ip = str(server.get("ipv4") or "") or await driver.local_ip(name, kind)
        made: List[str] = []
        for row in self.repo.forwards_for(name):
            result = await driver.forward_port(
                name, int(row["guest_port"]), int(row["host_port"]), kind,
                protocol=str(row.get("protocol", "both")), guest_ip=guest_ip,
            )
            made.append(f"{row['guest_port']}→{row['host_port']} {'✅' if result.ok else '❌'}")
        if made:
            self.audit.record("forward.rebuild", actor, target=name, detail=", ".join(made))
        return made

    def forwards_of(self, server_name: str) -> List[Forward]:
        return [Forward.from_row(row) for row in self.repo.forwards_for(server_name)]

    def _driver(self, node: Node) -> NodeDriver:
        return self.cluster.driver_for(node)


# ═════════════════════════════════════════════════════════════════════════════
# Servers
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class DeploymentRequest:
    """Everything needed to deploy one server."""

    user: Any
    kind: Virtualisation = Virtualisation.LXC
    os: str = DEFAULT_OS
    node: str = ""
    plan: Optional[Plan] = None
    name: str = ""
    ram_mb: int = 0
    vcpu: int = 0
    disk_gb: int = 0
    ssh: bool = True
    ipv6: bool = False
    hostname: str = ""
    password: str = ""

    @property
    def user_id(self) -> str:
        return str(getattr(self.user, "id", self.user))


class ServerService:
    """Deployments, power, rebuilds, credentials and maintenance."""

    def __init__(self, config: Config, repo: Repository, cluster: ClusterManager,
                 guard: Guard, audit: AuditLog, ports: PortService,
                 entitlements: EntitlementService, naming: NamingService,
                 secret_box: Optional[util.SecretBox] = None) -> None:
        self.config = config
        self.repo = repo
        self.cluster = cluster
        self.guard = guard
        self.audit = audit
        self.ports = ports
        self.entitlements = entitlements
        self.naming = naming
        self.secrets = secret_box or util.SecretBox(config.secret_key)
        self.console_url_builder: Optional[Callable[[Dict[str, Any], str], str]] = None

    # ── helpers ──────────────────────────────────────────────────────────────
    def driver_for(self, node_name: Any) -> NodeDriver:
        node = self.cluster.get(node_name)
        if node is None:
            raise PermissionDenied(f"Node `{node_name}` is not part of the cluster.",
                                   title="Unknown node")
        return self.cluster.driver_for(node)

    def kind_of(self, server: Dict[str, Any]) -> Virtualisation:
        return Virtualisation(str(server.get("type", "lxc")).lower())

    def stored_password(self, server: Dict[str, Any]) -> str:
        return self.secrets.decrypt(server.get("password") or "")

    def _credentials(self, server: Dict[str, Any], *,
                     console_pin: str = "") -> Credentials:
        node = self.cluster.get(server.get("node", ""))
        host = node.host if node else str(server.get("node", ""))
        url = ""
        if self.console_url_builder is not None:
            with contextlib.suppress(Exception):
                url = self.console_url_builder(server, console_pin)
        return Credentials(
            name=str(server["name"]),
            host=host,
            port=int(server.get("ssh_port") or 22),
            user=str(server.get("ssh_user") or "root"),
            password=self.stored_password(server),
            ipv6=str(server.get("ipv6") or ""),
            node=str(server.get("node") or ""),
            kind=self.kind_of(server),
            console_url=url,
            console_pin=console_pin,
        )

    # ── deployment ───────────────────────────────────────────────────────────
    async def deploy(self, request: DeploymentRequest, *,
                     on_step: Optional[StepCallback] = None) -> Dict[str, Any]:
        """Create a server end to end.

        Returns ``{"server": row, "credentials": Credentials, "node": Node}``.
        Raises :class:`PermissionDenied` for any quota/permission problem and
        :class:`RuntimeError` when the node refused (the message is user-safe).

        The order matters: the name is reserved in the database *before* the
        node is touched, so two users clicking deploy at the same instant cannot
        collide, and a failed build always leaves a row that can be cleaned up
        or retried.
        """
        await self._step(on_step, 0, "running", "checking your plan")
        if self.config.maintenance_mode and not self.config.is_staff_id(request.user_id):
            reason = self.config.maintenance_reason or "Cluster maintenance is in progress."
            raise PermissionDenied(
                f"🔧 **Maintenance mode is active** — new deployments are paused.\n{reason}\n"
                "Existing servers remain running.",
                title="Maintenance mode",
            )
        entitlement = self.entitlements.for_user(request.user_id, refresh=True)
        self.guard.can_create(request.user, kind=request.kind.value)
        if not entitlement.allows_type(request.kind):
            raise PermissionDenied(
                f"Your **{entitlement.plan.name}** plan covers "
                f"{', '.join(t.value.upper() for t in entitlement.allowed_types)} servers only.",
                title="Plan limit",
            )
        await self._step(on_step, 0, "done")

        ram_mb = int(request.ram_mb or entitlement.ram_mb)
        vcpu = int(request.vcpu or entitlement.vcpu)
        disk_gb = int(request.disk_gb or entitlement.disk_gb)
        verdict = util.validate_spec(ram_mb, vcpu, disk_gb)
        if not verdict.ok:
            raise PermissionDenied(verdict.message, title="Invalid specs")
        if ram_mb > entitlement.ram_mb or vcpu > entitlement.vcpu or disk_gb > entitlement.disk_gb:
            raise PermissionDenied(
                f"Your plan allows up to {util.mb_to_text(entitlement.ram_mb)} RAM, "
                f"{entitlement.vcpu} vCPU and {entitlement.disk_gb} GB disk.",
                title="Over your plan",
            )

        chosen_os = (request.os or self.config.default_os or DEFAULT_OS).lower()
        if chosen_os not in dict(os_choices()):
            raise PermissionDenied(
                f"`{chosen_os}` is not an available image. "
                f"Try {util.human_list([util.inline(k) for k, _ in os_choices()[:6]])}.",
                title="Unknown OS",
            )

        await self._step(on_step, 1, "running", "looking for a node")
        preferred_node = request.node or getattr(entitlement.plan, "pinned_node", "") or ""
        placement = self.cluster.place(
            request.kind, ram_mb=ram_mb, group=entitlement.plan.node_group,
            prefer=preferred_node,
        )
        if not placement.ok or placement.node is None:
            await self._step(on_step, 1, "failed", placement.reason)
            raise PermissionDenied(placement.reason, title="No node available")
        node = placement.node
        driver = self.cluster.driver_for(node)
        # Verify the node actually has the requested virtualisation backend before
        # reserving a database slot, so failed deploys never create ghost VPS rows.
        if node.driver == "agent" and hasattr(driver, "host_stats"):
            with contextlib.suppress(Exception):
                hstats = await driver.host_stats()
                if isinstance(hstats, dict) and hstats:
                    if request.kind is Virtualisation.LXC and not hstats.get("lxc"):
                        msg = f"`{node.name}` does not have LXC/Incus installed."
                        await self._step(on_step, 1, "failed", msg)
                        raise RuntimeError(msg)
                    if request.kind is Virtualisation.KVM and not hstats.get("kvm"):
                        msg = f"`{node.name}` does not have KVM/virsh installed."
                        await self._step(on_step, 1, "failed", msg)
                        raise RuntimeError(msg)
        await self._step(on_step, 1, "done", node.name)

        name = request.name or self.naming.next_name(request.user, kind=request.kind)
        verdict = util.validate_name(name)
        if not verdict.ok:
            raise PermissionDenied(verdict.message, title="Invalid name")
        if not self.guard.name_is_free(name):
            raise PermissionDenied(f"`{name}` is already taken.", title="Name in use")

        password = request.password or util.generate_password(18)
        util.register_secret(password)
        lifetime = entitlement.lifetime_days or self.config.limits.lifetime_days
        expires_at = (util.utcnow() + timedelta(days=lifetime)) if lifetime else None

        self.repo.create_server({
            "name": name,
            "user_id": request.user_id,
            "node": node.name,
            "type": request.kind.value,
            "os": chosen_os,
            "ram_mb": ram_mb,
            "vcpu": vcpu,
            "disk_gb": disk_gb,
            "ssh_port": 22 if request.ssh else 0,
            "ssh_user": "root",
            "password": self.secrets.encrypt(password),
            "state": "building",
            "plan_key": entitlement.plan.key,
            "expires_at": expires_at,
            "labels": {"hostname": request.hostname or name,
                       "placement": placement.reason},
        })
        self.cluster.recount_from(self.repo.all_servers())
        await self._step(on_step, 0, "done", util.inline(name))

        blueprint = ServerBlueprint(
            name=name,
            user_id=request.user_id,
            node=node.name,
            kind=request.kind,
            os=chosen_os,
            ram_mb=ram_mb,
            vcpu=vcpu,
            disk_gb=disk_gb,
            ssh_port=22 if request.ssh else 0,
            password=password,
            hostname=request.hostname or name,
            plan_key=entitlement.plan.key,
            lifetime_days=lifetime,
            ipv6=request.ipv6 and entitlement.allows("ipv6"),
            labels={"bridge": node.spec.tags[0] if node.spec.tags else ""},
        )

        progress = self._progress_bridge(on_step, offset=2)
        try:
            result = await driver.create(blueprint, on_step=progress)
        except asyncio.CancelledError:
            self.repo.delete_server(name)
            self.cluster.recount_from(self.repo.all_servers())
            self.entitlements.invalidate(request.user_id)
            raise
        except Exception as exc:
            LOGGER.exception("Deployment of %s crashed", name)
            self.repo.delete_server(name)
            self.cluster.recount_from(self.repo.all_servers())
            self.entitlements.invalidate(request.user_id)
            raise RuntimeError("The node could not create the server right now. Please try again later.") from exc

        if not result.ok:
            self.repo.delete_server(name)
            self.cluster.recount_from(self.repo.all_servers())
            self.entitlements.invalidate(request.user_id)
            self.audit.record("server.create", request.user, target=name,
                              detail=result.detail, success=False)
            raise RuntimeError(result.detail)

        address = str(result.data.get("ipv4") or "")
        await self._step(on_step, 7, "running", "opening port 22")
        ssh_port = 22
        forward_note = ""
        if request.ssh:
            forward = await self.ports.add(
                {"name": name, "type": request.kind.value, "node": node.name,
                 "user_id": request.user_id, "ipv4": address},
                22, host_port=22, protocol="tcp", user_id=request.user_id,
            )
            if forward.ok:
                ssh_port = int(forward.data.get("host_port", 22))
            else:
                # Port 22 is usually taken on a shared node; fall back to any
                # free host port so SSH still works.
                forward = await self.ports.add(
                    {"name": name, "type": request.kind.value, "node": node.name,
                     "user_id": request.user_id, "ipv4": address},
                    22, protocol="tcp", user_id=request.user_id,
                )
                if forward.ok:
                    ssh_port = int(forward.data.get("host_port", 22))
                else:
                    forward_note = forward.detail
        await self._step(on_step, 7, "done" if not forward_note else "warning",
                         f"host port {ssh_port}" if not forward_note else forward_note[:80])

        ipv6 = ""
        if blueprint.ipv6:
            with contextlib.suppress(Exception):
                info = await driver.stats(name, request.kind)
                ipv6 = info.ipv6

        state = await driver.state(name, request.kind)
        self.repo.patch_server(
            name, state=state if state != "unknown" else "running",
            ipv4=address, ipv6=ipv6, ssh_port=ssh_port, last_boot=util.utcnow(),
            network={"host_port": ssh_port, "guest_ip": address, "node_host": node.host},
        )
        self.cluster.recount_from(self.repo.all_servers())
        await self._step(on_step, 10, "done", f"{state or 'running'} in {util.format_duration(result.seconds)}")

        self.audit.record("server.create", request.user, target=name,
                          detail=f"{request.kind.value} {ram_mb}MB/{vcpu}vCPU/{disk_gb}GB "
                                 f"on {node.name} ({chosen_os})")
        row = self.repo.server(name) or {}
        return {
            "server": row,
            "node": node,
            "result": result,
            "credentials": self._credentials(row),
        }

    def _progress_bridge(self, on_step: Optional[StepCallback], *,
                         offset: int) -> Optional[Callable[..., Any]]:
        """Adapt a driver's ``(label, state, detail)`` callback to panel steps."""
        if on_step is None:
            return None
        mapping = {
            "Preparing the node": 2,
            "Reserving the name": 2,
            "Pulling": 2,
            "Downloading": 2,
            "Creating the": 3,
            "Applying limits": 4,
            "Attaching the network": 5,
            "Waiting for the network": 5,
            "Installing SSH": 6,
            "Hardening": 8,
            "Branding": 9,
            "Allocating the disk": 3,
            "Building cloud-init seed": 5,
            "Installing": 2,
            "Booting the guest": 5,
            "Recording metadata": 9,
            "Provisioning via agent": 3,
            "Final health check": 10,
        }

        def bridge(label: str, state: str, detail: str = "") -> Any:
            index = offset + 1
            for key, value in mapping.items():
                if str(label).lower().startswith(key.lower()):
                    index = max(offset, value)
                    break
            return on_step(index, state, detail or str(label))

        return bridge

    async def _step(self, on_step: Optional[StepCallback], index: int, state: str,
                    detail: str = "") -> None:
        if on_step is None:
            return
        with contextlib.suppress(Exception):
            outcome = on_step(index, state, detail)
            if asyncio.iscoroutine(outcome):
                await outcome

    # ── rebuild ──────────────────────────────────────────────────────────────
    async def rebuild(self, server: Dict[str, Any], *, os_key: str = "",
                      actor: Any = None,
                      on_step: Optional[StepCallback] = None) -> Dict[str, Any]:
        """Wipe and re-install a server, keeping its name, node and forwards."""
        name = str(server["name"])
        kind = self.kind_of(server)
        node = self.cluster.get(server.get("node", ""))
        if node is None:
            raise PermissionDenied("That server's node is no longer in the cluster.",
                                   title="Node missing")
        chosen_os = (os_key or server.get("os") or DEFAULT_OS).lower()
        if chosen_os not in dict(os_choices()):
            raise PermissionDenied(f"`{chosen_os}` is not an available image.",
                                   title="Unknown OS")
        forwards = self.repo.forwards_for(name)
        password = util.generate_password(18)
        util.register_secret(password)

        self.repo.patch_server(name, state="building", password=self.secrets.encrypt(password),
                               os=chosen_os)
        blueprint = ServerBlueprint(
            name=name, user_id=str(server["user_id"]), node=node.name, kind=kind,
            os=chosen_os, ram_mb=int(server.get("ram_mb", 1024)),
            vcpu=int(server.get("vcpu", 1)), disk_gb=int(server.get("disk_gb", 10)),
            ssh_port=int(server.get("ssh_port") or 22), password=password,
            hostname=str((server.get("labels") or {}).get("hostname") or name),
            plan_key=str(server.get("plan_key") or ""),
        )
        driver = self.cluster.driver_for(node)
        result = await driver.rebuild(blueprint, on_step=self._rebuild_bridge(on_step))
        if not result.ok:
            self.repo.patch_server(name, state="error")
            self.audit.record("server.rebuild", actor or server["user_id"], target=name,
                              detail=result.detail, success=False)
            raise RuntimeError(result.detail)

        for index, row in enumerate(forwards, start=1):
            await self._step(on_step, 6, "running", f"{row['guest_port']}→{row['host_port']}")
            await driver.forward_port(name, int(row["guest_port"]), int(row["host_port"]), kind,
                                      protocol=str(row.get("protocol", "both")))
            await self._step(on_step, 6, "done")
            del index

        state = await driver.state(name, kind)
        address = str(result.data.get("ipv4") or "") or await driver.local_ip(name, kind)
        self.repo.patch_server(name, state=state or "running", ipv4=address,
                               last_boot=util.utcnow(), suspended=0)
        self.audit.record("server.rebuild", actor or server["user_id"], target=name,
                          detail=f"new os {chosen_os}")
        row = self.repo.server(name) or {}
        return {"server": row, "node": node, "result": result,
                "credentials": self._credentials(row)}

    def _rebuild_bridge(self, on_step: Optional[StepCallback]) -> Optional[Callable[..., Any]]:
        if on_step is None:
            return None

        def bridge(label: str, state: str, detail: str = "") -> Any:
            lowered = str(label).lower()
            if "remov" in lowered or "old" in lowered:
                index = 1
            elif "download" in lowered or "pull" in lowered or "install" in lowered:
                index = 2
            elif "creat" in lowered:
                index = 3
            elif "limit" in lowered:
                index = 4
            elif "ssh" in lowered:
                index = 5
            elif "harden" in lowered:
                index = 7
            else:
                index = 8
            return on_step(index, state, detail or str(label))

        return bridge

    # ── power ────────────────────────────────────────────────────────────────
    async def power(self, server: Dict[str, Any], action: str, *, force: bool = False,
                    actor: Any = None) -> NodeResult:
        """``start`` / ``stop`` / ``restart``."""
        name = str(server["name"])
        kind = self.kind_of(server)
        node = self.cluster.get(server.get("node", ""))
        if node is None:
            return NodeResult.failure(f"Node `{server.get('node')}` is not in the cluster")
        if not node.healthy:
            return NodeResult.failure(f"`{node.name}` is {node.status.value} right now")
        driver = self.cluster.driver_for(node)
        if action == "start":
            result = await driver.start(name, kind)
            if result.ok:
                self.repo.patch_server(name, state="running", suspended=0,
                                       last_boot=util.utcnow())
                await self.ports.rebuild_for(server, actor=actor)
        elif action == "stop":
            result = await driver.stop(name, kind, force=force)
            if result.ok:
                self.repo.patch_server(name, state="stopped")
        elif action == "restart":
            result = await driver.restart(name, kind, force=force)
            if result.ok:
                self.repo.patch_server(name, state="running", last_boot=util.utcnow())
        else:
            return NodeResult.failure(f"Unknown power action `{action}`")
        if result.ok:
            self.audit.record(f"server.{action}", actor or server["user_id"], target=name,
                              detail=f"force={force}" if force else "")
            await self._refresh_state(server, driver, name, kind)
        else:
            self.audit.record(f"server.{action}", actor or server["user_id"], target=name,
                              detail=result.detail, success=False)
        return result

    async def _refresh_state(self, server: Dict[str, Any], driver: NodeDriver,
                             name: str, kind: Virtualisation) -> None:
        with contextlib.suppress(Exception):
            info = await driver.stats(name, kind)
            if info.state and info.state != "unknown":
                self.repo.patch_server(name, state=info.state, ipv4=info.ipv4 or None)

    async def delete(self, server: Dict[str, Any], *, actor: Any = None,
                     reason: str = "") -> NodeResult:
        """Destroy a server on the node and forget it in the database."""
        name = str(server["name"])
        kind = self.kind_of(server)
        node = self.cluster.get(server.get("node", ""))
        result = NodeResult(True, "Server deleted")
        if node is not None:
            driver = self.cluster.driver_for(node)
            if node.healthy:
                result = await driver.destroy(name, kind)
                if not result.ok and "does not exist" not in result.detail.lower():
                    return result
            else:
                result = NodeResult(True, f"`{node.name}` is offline — the database entry was "
                                          f"removed and the instance will be cleaned up when "
                                          f"it returns")
                self.repo.set_cooldown(f"orphan:{node.name}:{name}", 86400 * 7,
                                       "node offline at delete time")
        self.repo.delete_server(name)
        self.cluster.recount_from(self.repo.all_servers())
        self.entitlements.invalidate(server["user_id"])
        self.audit.record("server.delete", actor or server["user_id"], target=name,
                          detail=util.strip_control(reason)[:200])
        return result

    async def suspend(self, server: Dict[str, Any], *, reason: str = "",
                      actor: Any = None) -> NodeResult:
        name = str(server["name"])
        result = await self.power(server, "stop", actor=actor)
        history = list(server.get("suspension_history") or [])
        history.append({
            "at": util.utcnow().isoformat(timespec="seconds"),
            "reason": util.strip_control(reason)[:200] or "No reason given",
            "by": str(getattr(actor, "id", actor or "system")),
        })
        self.repo.patch_server(name, suspended=1, state="suspended",
                               suspension_history=history[-20:])
        self.audit.record("server.suspend", actor, target=name, detail=reason)
        return result

    async def unsuspend(self, server: Dict[str, Any], *, actor: Any = None) -> NodeResult:
        name = str(server["name"])
        self.repo.patch_server(name, suspended=0)
        result = await self.power(server, "start", actor=actor)
        self.audit.record("server.unsuspend", actor, target=name)
        return result

    async def resize(self, server: Dict[str, Any], *, ram_mb: int = 0, vcpu: int = 0,
                     disk_gb: int = 0, actor: Any = None) -> NodeResult:
        entitlement = self.entitlements.for_user(str(server["user_id"]), refresh=True)
        target_ram = int(ram_mb or server.get("ram_mb", 0))
        target_cpu = int(vcpu or server.get("vcpu", 0))
        target_disk = int(disk_gb or server.get("disk_gb", 0))
        staff = actor is not None and self.guard.is_staff(actor)
        if not staff and (target_ram > entitlement.ram_mb or target_cpu > entitlement.vcpu
                          or target_disk > entitlement.disk_gb):
            return NodeResult.failure(
                f"Your plan caps servers at {util.mb_to_text(entitlement.ram_mb)} RAM, "
                f"{entitlement.vcpu} vCPU and {entitlement.disk_gb} GB disk."
            )
        verdict = util.validate_spec(target_ram, target_cpu, target_disk)
        if not verdict.ok:
            return NodeResult.failure(verdict.message)
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return NodeResult.failure("That server's node is offline right now")
        driver = self.cluster.driver_for(node)
        result = await driver.resize(str(server["name"]), self.kind_of(server),
                                     ram_mb=target_ram, vcpu=target_cpu, disk_gb=target_disk)
        if result.ok:
            self.repo.patch_server(server["name"], ram_mb=target_ram, vcpu=target_cpu,
                                   disk_gb=target_disk)
            self.audit.record("server.resize", actor or server["user_id"],
                              target=str(server["name"]),
                              detail=f"{target_ram}MB/{target_cpu}vCPU/{target_disk}GB")
        return result

    async def migrate(self, server: Dict[str, Any], target_node: str, *,
                      actor: Any = None) -> NodeResult:
        """Move a server to another node (LXC: export/import, KVM: fresh build)."""
        name = str(server["name"])
        kind = self.kind_of(server)
        source = self.cluster.get(server.get("node", ""))
        destination = self.cluster.get(target_node)
        if destination is None:
            return NodeResult.failure(f"`{target_node}` is not in the cluster")
        if not destination.healthy:
            return NodeResult.failure(f"`{destination.name}` is {destination.status.value}")
        if not destination.supports(kind):
            return NodeResult.failure(
                f"`{destination.name}` does not offer {kind.value.upper()} servers"
            )
        if source is None:
            return NodeResult.failure("The source node is no longer in the cluster")
        if not source.healthy:
            return NodeResult.failure(f"`{source.name}` is offline — migration needs both nodes up")

        blueprint = ServerBlueprint.from_row(server)
        blueprint.node = destination.name
        blueprint.password = self.stored_password(server) or util.generate_password(18)
        util.register_secret(blueprint.password)
        forwards = self.repo.forwards_for(name)

        source_driver = self.cluster.driver_for(source)
        dest_driver = self.cluster.driver_for(destination)
        self.repo.patch_server(name, state="building")
        created = await dest_driver.create(blueprint)
        if not created.ok:
            self.repo.patch_server(name, state="error")
            return created
        await source_driver.destroy(name, kind)
        for row in forwards:
            self.repo.delete_forward(int(row["id"]))
            await self.ports.add(
                {"name": name, "type": kind.value, "node": destination.name,
                 "user_id": server["user_id"], "ipv4": created.data.get("ipv4", "")},
                int(row["guest_port"]), protocol=str(row.get("protocol", "both")),
                user_id=server["user_id"],
            )
        self.repo.patch_server(name, node=destination.name, state="running",
                               ipv4=str(created.data.get("ipv4") or ""),
                               password=self.secrets.encrypt(blueprint.password),
                               last_boot=util.utcnow())
        self.cluster.recount_from(self.repo.all_servers())
        self.audit.record("server.migrate", actor or server["user_id"], target=name,
                          detail=f"{source.name} -> {destination.name}")
        return NodeResult(True, f"Moved to `{destination.name}`", data=created.data)

    # ── inspection ───────────────────────────────────────────────────────────
    async def info(self, server: Dict[str, Any], *, live: bool = True) -> ServerInfo:
        name = str(server["name"])
        kind = self.kind_of(server)
        node = self.cluster.get(server.get("node", ""))
        if node is None or not live or not node.healthy:
            return ServerInfo(name=name, kind=kind, node=str(server.get("node") or ""),
                              state=str(server.get("state") or "unknown"),
                              ipv4=str(server.get("ipv4") or ""),
                              ram_total_mb=float(server.get("ram_mb", 0)),
                              disk_total_gb=float(server.get("disk_gb", 0)),
                              created_at=util.parse_iso(server.get("created_at")))
        driver = self.cluster.driver_for(node)
        info = await driver.stats(name, kind)
        info.node = node.name
        if not info.ram_total_mb:
            info.ram_total_mb = float(server.get("ram_mb", 0) or 0)
        if not info.disk_total_gb:
            info.disk_total_gb = float(server.get("disk_gb", 0) or 0)
        return info

    async def execute(self, server: Dict[str, Any], command: str, *,
                      user: str = "root", timeout: Optional[int] = None,
                      actor: Any = None) -> NodeResult:
        """Run a command inside a server.

        Destructive *host-level* patterns are refused: the command runs inside
        the guest, but a copy-pasted ``rm -rf /`` or a fork bomb is almost
        always a mistake, and the audit trail should not be full of them.
        """
        command = util.strip_control(command).strip()
        if not command:
            return NodeResult.failure("Nothing to run")
        if len(command) > 1800:
            return NodeResult.failure("That command is too long (max 1800 characters)")
        if re.search(r"\b(rm\s+-rf\s+/|mkfs|dd\s+if=.*of=/dev/|:\(\)\s*\{)", command):
            return NodeResult.failure(
                "That command looks destructive at the host level and was blocked. "
                "Run it inside the server yourself if you really mean it."
            )
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return NodeResult.failure(f"`{server.get('node')}` is not reachable right now")
        driver = self.cluster.driver_for(node)
        result = await driver.execute(str(server["name"]), command, self.kind_of(server),
                                      user=user, timeout=timeout)
        # Every in-guest command is audited, but exec entries are not mirrored
        # to the staff channel — there are far too many of them.
        self.audit.record("server.exec", actor or server["user_id"],
                          target=str(server["name"]),
                          detail=util.truncate(command, 200),
                          success=result.ok, mirror=False)
        return result.as_node_result("Command finished" if result.ok else "Command failed")

    async def console(self, server: Dict[str, Any], *, lines: int = 80) -> NodeResult:
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return NodeResult.failure(f"`{server.get('node')}` is not reachable right now")
        driver = self.cluster.driver_for(node)
        return await driver.console(str(server["name"]), self.kind_of(server), lines=lines)

    async def local_ip(self, server: Dict[str, Any]) -> NodeResult:
        """The address the node uses to reach the server ("get ip local")."""
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return NodeResult.failure(f"`{server.get('node')}` is not reachable right now")
        driver = self.cluster.driver_for(node)
        address = await driver.local_ip(str(server["name"]), self.kind_of(server))
        extra: Dict[str, Any] = {"guest_ip": address, "node_ip": node.host,
                                 "node_tailscale": node.is_tailscale}
        with contextlib.suppress(Exception):
            if hasattr(driver, "node_local_ip"):
                extra["node_local_ip"] = await driver.node_local_ip()
        if not address:
            return NodeResult(False, "The server has no address yet — is it started?",
                              data=extra)
        return NodeResult(True, address, data=extra)

    async def set_password(self, server: Dict[str, Any], *, password: str = "",
                           user: str = "root", actor: Any = None) -> Dict[str, Any]:
        """Rotate a server password; returns the new credentials."""
        new_password = password or util.generate_password(18)
        if not password:
            util.register_secret(new_password)
        else:
            verdict = util.validate_password(new_password, minimum=8)
            if not verdict.ok:
                raise PermissionDenied(verdict.message, title="Weak password")
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            raise PermissionDenied(f"`{server.get('node')}` is offline — try again later.",
                                   title="Node offline")
        driver = self.cluster.driver_for(node)
        result = await driver.set_password(str(server["name"]), new_password,
                                           self.kind_of(server), user=user)
        if not result.ok:
            raise PermissionDenied(result.detail, title="Password change failed")
        self.repo.patch_server(server["name"], password=self.secrets.encrypt(new_password),
                               ssh_user=user)
        self.audit.record("password.reset", actor or server["user_id"],
                          target=str(server["name"]), detail=f"user={user}")
        row = self.repo.server(server["name"]) or {}
        return {"result": result, "credentials": self._credentials(row)}

    async def add_ssh_key(self, server: Dict[str, Any], public_key: str, *,
                          user: str = "root", actor: Any = None) -> NodeResult:
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return NodeResult.failure(f"`{server.get('node')}` is offline right now")
        driver = self.cluster.driver_for(node)
        result = await driver.add_ssh_key(str(server["name"]), public_key,
                                          self.kind_of(server), user=user)
        if result.ok:
            self.audit.record("sshkey.add", actor or server["user_id"],
                              target=str(server["name"]),
                              detail=f"{public_key.split(' ', 1)[0]} {util.fingerprint(public_key)}")
        return result

    async def snapshot(self, server: Dict[str, Any], label: str = "", *,
                       actor: Any = None) -> NodeResult:
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return NodeResult.failure(f"`{server.get('node')}` is offline right now")
        name = str(server["name"])
        safe = util.slugify(label, max_length=24) or f"auto-{util.utcnow():%Y%m%d-%H%M}"
        driver = self.cluster.driver_for(node)
        result = await driver.snapshot(name, safe, self.kind_of(server))
        if result.ok:
            labels = list((server.get("meta") or {}).get("snapshots") or [])
            labels.append(safe)
            meta = dict(server.get("meta") or {})
            meta["snapshots"] = labels[-20:]
            self.repo.patch_server(name, meta=meta)
            self.audit.record("snapshot.create", actor or server["user_id"], target=name,
                              detail=safe)
        return result

    async def restore(self, server: Dict[str, Any], label: str, *,
                      actor: Any = None) -> NodeResult:
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return NodeResult.failure(f"`{server.get('node')}` is offline right now")
        driver = self.cluster.driver_for(node)
        result = await driver.restore(str(server["name"]), label, self.kind_of(server))
        if result.ok:
            self.audit.record("snapshot.restore", actor or server["user_id"],
                              target=str(server["name"]), detail=label)
        return result

    async def backups(self, server: Dict[str, Any]) -> List[str]:
        node = self.cluster.get(server.get("node", ""))
        if node is None or not node.healthy:
            return list((server.get("meta") or {}).get("snapshots") or [])
        driver = self.cluster.driver_for(node)
        found = await driver.backups(str(server["name"]), self.kind_of(server))
        return found or list((server.get("meta") or {}).get("snapshots") or [])

    # ── renewal & expiry ─────────────────────────────────────────────────────
    def renewable(self, server: Dict[str, Any]) -> Tuple[bool, str]:
        """May this server be renewed right now, and why not?"""
        expiry = util.parse_iso(server.get("expires_at"))
        if expiry is None:
            return False, "This server never expires."
        window = self.config.limits.renew_window_days
        remaining = expiry - util.utcnow()
        if window and remaining > timedelta(days=window):
            return False, (f"Renewal opens {window} day(s) before expiry — that is "
                           f"{util.discord_timestamp(expiry - timedelta(days=window), 'R')}.")
        return True, "OK"

    async def renew(self, server: Dict[str, Any], *, days: int = 0,
                    actor: Any = None, staff: bool = False) -> NodeResult:
        """Extend a server's lifetime."""
        name = str(server["name"])
        expiry = util.parse_iso(server.get("expires_at"))
        if expiry is None and not staff:
            return NodeResult.failure("This server never expires, so there is nothing to renew")
        allowed, reason = self.renewable(server)
        if not allowed and not staff:
            return NodeResult.failure(reason)
        add_days = int(days or self.config.limits.renew_days or 30)
        base = expiry if (expiry and expiry > util.utcnow()) else util.utcnow()
        new_expiry = base + timedelta(days=add_days)
        self.repo.patch_server(name, expires_at=new_expiry)
        if server.get("suspended") and new_expiry > util.utcnow():
            self.repo.patch_server(name, suspended=0)
        self.audit.record("server.renew", actor or server["user_id"], target=name,
                          detail=f"+{add_days}d -> {new_expiry.date().isoformat()}")
        return NodeResult(True, f"Extended by {add_days} day(s)",
                          data={"expires_at": new_expiry.isoformat(timespec="seconds")})

    async def expiry_pass(self, *, notify: Optional[Callable[[Dict[str, Any], str], Awaitable[None]]] = None
                          ) -> Dict[str, List[str]]:
        """Warn, suspend and (later) wipe expired servers.

        Called by the background worker.  ``notify(server, kind)`` is awaited for
        each event so the bot can DM the owner; ``kind`` is ``warning``,
        ``suspended`` or ``wiped``.
        """
        report: Dict[str, List[str]] = {"warning": [], "suspended": [], "wiped": [], "skipped": []}
        warn_seconds = self.config.limits.renew_window_days * 86400
        wipe_seconds = self.config.limits.wipe_after_days * 86400
        for server in self.repo.expiring_servers(max(warn_seconds, 1)):
            name = str(server["name"])
            expiry = util.parse_iso(server.get("expires_at"))
            if expiry is None:
                continue
            remaining = (expiry - util.utcnow()).total_seconds()

            if remaining <= -wipe_seconds and self.config.limits.autosuspend_on_expiry:
                result = await self.delete(server, actor="expiry-monitor",
                                           reason=f"expired {util.short_date(expiry)}")
                report["wiped"].append(name if result.ok else f"{name} (failed)")
                if notify:
                    await notify(server, "wiped")
                continue

            if remaining <= 0:
                if server.get("suspended"):
                    report["skipped"].append(name)
                    continue
                if not self.config.limits.autosuspend_on_expiry:
                    report["skipped"].append(name)
                    continue
                await self.suspend(server, reason="Expired", actor="expiry-monitor")
                report["suspended"].append(name)
                if notify:
                    await notify(server, "suspended")
                continue

            if remaining <= warn_seconds:
                key = f"expiry_warn:{name}"
                active, _, _ = self.repo.cooldown(key)
                if active:
                    continue
                self.repo.set_cooldown(key, 12 * 3600, "expiry warning sent")
                report["warning"].append(name)
                if notify:
                    await notify(server, "warning")
        if any(report[category] for category in ("warning", "suspended", "wiped")):
            LOGGER.info("Expiry pass: %s", {k: len(v) for k, v in report.items() if v})
        return report


# ═════════════════════════════════════════════════════════════════════════════
# Node service
# ═════════════════════════════════════════════════════════════════════════════


class NodeService:
    """Node-facing operations used by the staff commands and the status UI."""

    def __init__(self, config: Config, repo: Repository, cluster: ClusterManager,
                 servers: ServerService, audit: AuditLog) -> None:
        self.config = config
        self.repo = repo
        self.cluster = cluster
        self.servers = servers
        self.audit = audit

    def overview(self) -> Dict[str, Any]:
        """Everything the status embed needs, in one call."""
        nodes = []
        for node in self.cluster.nodes:
            nodes.append({
                **node.as_dict(),
                "capacity_left": node.capacity_left if node.max_servers else None,
                "uptime": util.format_duration(node.load.uptime_seconds),
                "transport": node.transport,
            })
        counts = self.repo.counts()
        return {
            "nodes": nodes,
            "online": self.cluster.online_count,
            "total_nodes": len(self.cluster),
            "servers": counts.get("servers", 0),
            "running": counts.get("running", 0),
            "suspended": counts.get("suspended", 0),
            "users": counts.get("users", 0),
            "forwards": counts.get("forwards", 0),
            "average_cpu": self.cluster.average_load("cpu"),
            "average_ram": self.cluster.average_load("ram"),
            "average_disk": self.cluster.average_load("disk"),
            "tailscale_coverage": self.cluster.tailscale_coverage,
            "simulated": self.config.cluster.simulated_health,
            "last_check": self.cluster.last_pass_at,
            "checks_run": self.cluster.checks_run,
            "health_line": self.cluster.health_line(),
        }

    async def check(self, name: str = "") -> Dict[str, NodeStatus]:
        """Run a health check now (one node, or all of them)."""
        if name:
            node = self.cluster.get(name)
            if node is None:
                raise PermissionDenied(f"`{name}` is not in the cluster.", title="Unknown node")
            return {node.name: await self.cluster.check(node)}
        return await self.cluster.check_all()

    async def stats(self, name: str) -> Dict[str, Any]:
        node = self.cluster.get(name)
        if node is None:
            raise PermissionDenied(f"`{name}` is not in the cluster.", title="Unknown node")
        driver = self.cluster.driver_for(node)
        with contextlib.suppress(Exception):
            fresh = await driver.host_stats()
            if fresh:
                from .cluster import Load

                node.load = Load.from_dict(fresh)
                self.cluster._persist_health(node)
        servers = [row for row in self.repo.all_servers(node=node.name)]
        return {
            "node": node.as_dict(),
            "load": node.load.as_dict(),
            "servers": servers,
            "capacity": node.capacity_left if node.max_servers else None,
        }

    async def servers_on(self, name: str) -> List[Dict[str, Any]]:
        """What the node itself reports, reconciled with the database."""
        node = self.cluster.get(name)
        if node is None:
            raise PermissionDenied(f"`{name}` is not in the cluster.", title="Unknown node")
        driver = self.cluster.driver_for(node)
        reported = await driver.list_servers()
        known = {row["name"]: row for row in self.repo.all_servers(node=node.name)}
        rows: List[Dict[str, Any]] = []
        for entry in reported:
            entry_name = str(entry.get("name", ""))
            row = known.get(entry_name)
            rows.append({
                "name": entry_name,
                "state": entry.get("state", "unknown"),
                "type": entry.get("type", "lxc"),
                "owner": row["user_id"] if row else None,
                "ipv4": entry.get("ipv4", ""),
                "tracked": row is not None,
            })
        for entry_name, row in known.items():
            if not any(item["name"] == entry_name for item in rows):
                rows.append({
                    "name": entry_name, "state": row.get("state", "unknown"),
                    "type": row.get("type", "lxc"), "owner": row["user_id"],
                    "ipv4": row.get("ipv4", ""), "tracked": True, "missing_on_node": True,
                })
        return rows

    async def orphans(self, name: str = "") -> List[Dict[str, Any]]:
        """Servers that exist on a node but have no owner row (or vice versa)."""
        found: List[Dict[str, Any]] = []
        for node in self.cluster.nodes:
            if name and node.name != str(name).lower():
                continue
            if not node.healthy:
                continue
            with contextlib.suppress(Exception):
                rows = await self.servers_on(node.name)
                found.extend(row for row in rows if not row.get("tracked")
                             or row.get("missing_on_node"))
        return found

    async def clean_orphan(self, node_name: str, server_name: str, *,
                           actor: Any = None) -> NodeResult:
        node = self.cluster.get(node_name)
        if node is None:
            return NodeResult.failure(f"`{node_name}` is not in the cluster")
        driver = self.cluster.driver_for(node)
        kind = Virtualisation.LXC
        with contextlib.suppress(ValueError):
            reported = await driver.list_servers()
            for entry in reported:
                if entry.get("name") == server_name:
                    kind = Virtualisation(str(entry.get("type", "lxc")).lower())
        result = await driver.destroy(server_name, kind)
        if result.ok:
            self.audit.record("orphan.cleanup", actor, target=server_name,
                              detail=f"node={node_name}")
        return result

    async def maintenance(self, name: str, *, enable: bool, actor: Any = None) -> NodeResult:
        """Park a node: it stops receiving new servers until maintenance ends."""
        node = self.cluster.get(name)
        if node is None:
            return NodeResult.failure(f"`{name}` is not in the cluster")
        tags = set(node.spec.tags)
        if enable:
            tags.add("maintenance")
        else:
            tags.discard("maintenance")
        node.spec.tags = tuple(sorted(tags))
        self.audit.record("node.maintenance", actor, target=node.name,
                          detail="enabled" if enable else "disabled")
        return NodeResult(True, f"`{node.name}` maintenance {'enabled' if enable else 'cleared'}")

    def is_maintenance(self, name: str) -> bool:
        node = self.cluster.get(name)
        return bool(node and "maintenance" in node.spec.tags)


# ═════════════════════════════════════════════════════════════════════════════
# Container
# ═════════════════════════════════════════════════════════════════════════════


class Services:
    """The service container handed to every cog as ``bot.services``."""

    def __init__(self, config: Config, *, repo: Optional[Repository] = None,
                 cluster: Optional[ClusterManager] = None,
                 limiter: Optional[RateLimiter] = None) -> None:
        self.config = config
        #: Resolved palette + branding.  Views read it through
        #: ``self.services.theme`` so a config reload re-skins the whole bot.
        self.theme = theme.Theme(config)
        self.repo = repo or Repository(_open_database(config), config)
        self.secrets = util.SecretBox(config.secret_key)
        self.limiter = limiter or RateLimiter()
        self.audit = AuditLog(self.repo, config)
        self.guard = Guard(config, self.repo, self.limiter, self.audit)
        self.cluster = cluster or ClusterManager(
            config, self.repo, driver_factory=_driver_factory(config)
        )
        self.entitlements = EntitlementService(config, self.repo)
        self.invites = InviteService(config, self.repo, self.entitlements)
        self.naming = NamingService(config, self.repo)
        self.ports = PortService(config, self.repo, self.cluster, self.audit,
                                 entitlements=self.entitlements)
        self.servers = ServerService(config, self.repo, self.cluster, self.guard,
                                     self.audit, self.ports, self.entitlements,
                                     self.naming, self.secrets)
        self.nodes = NodeService(config, self.repo, self.cluster, self.servers, self.audit)
        #: Dashboard-owned configuration: plans, nodes, limits, branding.  Lives
        #: in the database, is edited from ``/admin`` and ``!admin``, and is
        #: applied here so ``.env`` only has to carry the bot's own credentials.
        self.settings = SettingsService(config, self.repo, audit=self.audit,
                                        cluster=self.cluster)
        # A reload re-parses this very object in place, then re-syncs everything
        # that cached a derived value (theme, entitlements, cluster nodes).
        config.on_reload(self.reload_config)
        self.started_at = util.utcnow()
        # The cluster reads server counts from the database at boot.
        self.cluster.recount_from(self.repo.all_servers())

    # ── lifecycle ────────────────────────────────────────────────────────────
    def start(self) -> None:
        """Apply dashboard settings, then start the cluster health loop.

        Settings are loaded first so nodes added through the admin dashboard are
        registered before the first health check runs.
        """
        self.settings.load()
        self.cluster.start()

    async def stop(self) -> None:
        await self.cluster.stop()
        for driver in list(self.cluster.drivers.values()):
            with contextlib.suppress(Exception):
                await driver.close()
        self.repo.db.close()

    def reload_config(self, config: Config) -> None:
        """Adopt a freshly parsed ``.env`` without restarting the process.

        Nodes are re-registered (keeping their live status), plans and limits
        are swapped wholesale, and the entitlement cache is dropped so nobody
        keeps a stale plan.
        """
        self.config = config
        self.theme = theme.Theme(config)
        self.guard.config = config
        self.audit.config = config
        self.entitlements.config = config
        self.entitlements.invalidate()
        self.invites.config = config
        self.naming.config = config
        self.naming.scheme = config.naming_scheme
        self.ports.config = config
        self.servers.config = config
        self.nodes.config = config
        self.cluster.config = config
        self.cluster.options = config.cluster
        self.settings.config = config
        self.settings.audit = self.audit
        self.settings.cluster = self.cluster
        for spec in config.nodes:
            node = self.cluster.register(spec)
            if node.status.value == "unknown":
                try:
                    import asyncio as _asyncio
                    _asyncio.get_running_loop().create_task(self.cluster.check(node))
                except RuntimeError:
                    pass
        for name in [node.name for node in self.cluster.nodes
                     if config.node(node.name) is None]:
            self.cluster.unregister(name)
        self.audit.record("config.reload", None, detail=f"{len(config.nodes)} node(s)")

    # ── convenience ──────────────────────────────────────────────────────────
    def uptime(self) -> str:
        return util.format_duration((util.utcnow() - self.started_at).total_seconds())

    def summary(self) -> Dict[str, Any]:
        data = self.config.summary()
        data.update({
            "uptime": self.uptime(),
            "checks": self.cluster.checks_run,
            "health": "simulated" if self.config.cluster.simulated_health else "live",
            "secret_backend": self.secrets.backend,
        })
        return data


def _open_database(config: Config):
    from .db import Database

    db = Database(config)
    db.init()
    return db


def _driver_factory(config: Config) -> Callable[[Any], NodeDriver]:
    def factory(spec: Any) -> NodeDriver:
        return build_driver(spec, config.cluster)

    return factory


__all__ = [
    "DeploymentRequest", "NamingService", "NodeService", "PortService", "PROVISION_STEPS",
    "REBUILD_STEPS", "ServerService", "Services", "SettingsService",
]
