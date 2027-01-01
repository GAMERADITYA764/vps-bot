"""
Cluster manager
===============

The cluster is the set of physical machines declared in ``.env`` under
``NODES``.  Because every node is reached over **Tailscale**, the manager only
ever needs a Tailscale IP (``100.64.0.0/10``) or a MagicDNS name
(``node1.tail-net.ts.net``) — no node has to expose a public IPv4 address, and
adding a machine is a one-line ``.env`` edit.

Responsibilities
----------------
1. **Registry.**  Parse the node list once, keep :class:`Node` objects with
   their capabilities (LXC / KVM, region, group, capacity) and hand them to the
   rest of the bot.
2. **Health.**  A background task pings every node on a fixed interval and
   records ``online`` / ``offline`` / ``degraded`` plus latency and load.  The
   check can be *simulated* (``SIMULATED_HEALTH_CHECK=true``) so the whole
   status UI, placement and alerting can be exercised on a laptop with no
   hardware — the simulation is a bounded random walk, so states change
   occasionally and persist for a while instead of flickering every tick.
3. **Placement.**  Choose the best node for a new server: it must be online,
   support the requested virtualisation type, have spare capacity and the
   lowest current load.
4. **Aggregation.**  Cluster-wide numbers (servers per node, total load, the
   slowest node) for the status embeds.

The manager is deliberately UI-agnostic: it exposes plain dataclasses and the
:mod:`app.theme` layer turns them into cards.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from . import theme, util
from .config import (
    ClusterOptions,
    Config,
    NodeSpec,
    NodeStatus,
    Virtualisation,
)

LOGGER = logging.getLogger("cluster")

#: How many ticks a node keeps a state before the simulation may change it.
_STICKY_TICKS = 4


# ═════════════════════════════════════════════════════════════════════════════
# Node
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class Load:
    """A point-in-time resource reading for a node."""

    cpu: float = 0.0          # percent 0-100
    ram: float = 0.0          # percent 0-100
    ram_used_mb: int = 0
    ram_total_mb: int = 0
    disk: float = 0.0         # percent 0-100
    disk_used_gb: float = 0.0
    disk_total_gb: float = 0.0
    uptime_seconds: float = 0.0
    net_in: float = 0.0       # bytes/s
    net_out: float = 0.0
    containers: int = 0
    vms: int = 0
    kernel: str = ""
    collected_at: Optional[datetime] = None

    @property
    def score(self) -> float:
        """Single 0-100 "how busy is this node" number used for placement."""
        return round(max(self.cpu, self.ram, self.disk * 0.8), 2)

    @property
    def free_ram_mb(self) -> int:
        return max(0, int(self.ram_total_mb - self.ram_used_mb))

    def as_dict(self) -> Dict[str, Any]:
        return {
            "cpu": round(self.cpu, 1),
            "ram": round(self.ram, 1),
            "disk": round(self.disk, 1),
            "ram_used_mb": self.ram_used_mb,
            "ram_total_mb": self.ram_total_mb,
            "disk_used_gb": round(self.disk_used_gb, 1),
            "disk_total_gb": round(self.disk_total_gb, 1),
            "uptime": int(self.uptime_seconds),
            "net_in": round(self.net_in, 1),
            "net_out": round(self.net_out, 1),
            "containers": self.containers,
            "vms": self.vms,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Load":
        if isinstance(data, (str, bytes)):
            # ``node_health.load`` is persisted as JSON text, so a value read
            # straight back from the database arrives as a string.
            data = util.json_loads(data, {})
        data = data if isinstance(data, dict) else {}
        try:
            return cls(
                cpu=float(data.get("cpu", 0) or 0),
                ram=float(data.get("ram", 0) or 0),
                ram_used_mb=int(data.get("ram_used_mb", 0) or 0),
                ram_total_mb=int(data.get("ram_total_mb", 0) or 0),
                disk=float(data.get("disk", 0) or 0),
                disk_used_gb=float(data.get("disk_used_gb", 0) or 0),
                disk_total_gb=float(data.get("disk_total_gb", 0) or 0),
                uptime_seconds=float(data.get("uptime", 0) or 0),
                net_in=float(data.get("net_in", 0) or 0),
                net_out=float(data.get("net_out", 0) or 0),
                containers=int(data.get("containers", 0) or 0),
                vms=int(data.get("vms", 0) or 0),
            )
        except (TypeError, ValueError):
            return cls()


@dataclass
class Node:
    """Runtime state of one machine in the cluster."""

    spec: NodeSpec
    status: NodeStatus = NodeStatus.UNKNOWN
    failures: int = 0
    latency_ms: float = 0.0
    load: Load = field(default_factory=Load)
    servers: int = 0
    lxc_servers: int = 0
    kvm_servers: int = 0
    checked_at: Optional[datetime] = None
    online_since: Optional[datetime] = None
    offline_since: Optional[datetime] = None
    note: str = ""
    _ticks_in_state: int = 0
    _sim: Dict[str, float] = field(default_factory=dict)

    # ── identity shortcuts ───────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def host(self) -> str:
        return self.spec.host

    @property
    def driver(self) -> str:
        return self.spec.driver

    @property
    def region(self) -> str:
        return self.spec.region

    @property
    def group(self) -> str:
        return self.spec.group

    @property
    def types(self) -> Tuple[Virtualisation, ...]:
        return self.spec.types

    @property
    def max_servers(self) -> int:
        return self.spec.max_servers

    @property
    def is_tailscale(self) -> bool:
        return self.spec.is_tailscale

    @property
    def transport(self) -> str:
        """Human description of how the bot reaches this node."""
        kind = "Tailscale" if self.is_tailscale else "LAN"
        return f"{kind} • {self.spec.driver.upper()} • {self.spec.address}"

    # ── state ────────────────────────────────────────────────────────────────
    @property
    def online(self) -> bool:
        return self.status is NodeStatus.ONLINE

    @property
    def healthy(self) -> bool:
        """Is this node answering health checks?

        Deliberately independent of :attr:`in_maintenance`: a parked node is
        still healthy, and the node views use this to decide whether live
        statistics are worth showing.
        """
        return self.status in (NodeStatus.ONLINE, NodeStatus.DEGRADED)

    @property
    def usable(self) -> bool:
        """Can a new server be placed here right now?"""
        return self.healthy and not self.in_maintenance

    @property
    def in_maintenance(self) -> bool:
        """True when staff parked this node with ``!node <name> maintenance``.

        Parking is stored as a ``maintenance`` tag on the node spec, so it
        survives a restart and shows up in the dashboard.
        """
        return "maintenance" in self.spec.tags

    @property
    def pill(self) -> str:
        return theme.node_pill(self.status)

    @property
    def capacity_left(self) -> int:
        if not self.max_servers:
            return 10**6
        return max(0, self.max_servers - self.servers)

    def supports(self, kind: Virtualisation) -> bool:
        return kind in self.spec.types

    def set_status(self, status: NodeStatus, *, note: str = "") -> bool:
        """Move to ``status``; returns ``True`` when it actually changed."""
        now = util.utcnow()
        changed = status is not self.status
        self.status = status
        self.note = note[:200]
        self.checked_at = now
        if changed:
            self._ticks_in_state = 0
            if status is NodeStatus.OFFLINE:
                self.offline_since = now
                self.online_since = None
            else:
                self.online_since = now
                self.offline_since = None
                self.failures = 0
        else:
            self._ticks_in_state += 1
        return changed

    def as_dict(self, *, include_load: bool = True) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "name": self.name,
            "host": self.host,
            "status": self.status.value,
            "driver": self.driver,
            "region": self.region,
            "group": self.group,
            "types": list(self.types),
            "max_servers": self.max_servers,
            "servers": self.servers,
            "lxc": self.lxc_servers,
            "kvm": self.kvm_servers,
            "failures": self.failures,
            "latency_ms": round(self.latency_ms, 1),
            "tailscale": self.is_tailscale,
            "maintenance": self.in_maintenance,
            "usable": self.usable,
            "capacity_left": self.capacity_left,
            "checked_at": self.checked_at.isoformat() if self.checked_at else None,
            "note": self.note,
        }
        if include_load:
            data["load"] = (self.load.as_dict() if hasattr(self.load, "as_dict")
                            else Load.from_dict(self.load).as_dict())
        return data


# ═════════════════════════════════════════════════════════════════════════════
# Placement
# ═════════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Placement:
    """Result of :meth:`ClusterManager.place`."""

    node: Optional[Node]
    reason: str = ""
    ok: bool = True

    def __bool__(self) -> bool:
        return self.ok and self.node is not None


class PlacementError(Exception):
    """Raised when no node can host a server (message is user facing)."""


# ═════════════════════════════════════════════════════════════════════════════
# ClusterManager
# ═════════════════════════════════════════════════════════════════════════════


class ClusterManager:
    """Owns the node registry, the health loop and placement decisions.

    Parameters
    ----------
    config:
        Validated configuration; ``config.nodes`` seeds the registry.
    repository:
        Optional :class:`~app.db.Repository` — when supplied, health readings
        and node/server counters are persisted so the UI survives a restart.
    driver_factory:
        Callable that maps a :class:`NodeSpec` to a node driver instance
        (see :mod:`app.drivers`).  When omitted, real checks fall back to a
        plain TCP probe of the node's SSH/agent port.
    """

    def __init__(self, config: Config, repository: Any = None,
                 driver_factory: Optional[Callable[[NodeSpec], Any]] = None) -> None:
        self.config = config
        self.repo = repository
        self.options: ClusterOptions = config.cluster
        self._driver_factory = driver_factory
        self._nodes: Dict[str, Node] = {}
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self.started_at: Optional[datetime] = None
        self.checks_run = 0
        self.last_pass_at: Optional[datetime] = None
        self.pass_seconds: float = 0.0
        self._listeners: List[Callable[[Node, NodeStatus], Awaitable[None]]] = []
        self._rng = random.Random(0x5EED ^ hash(config.branding.name) & 0xFFFF)
        self.drivers: Dict[str, Any] = {}

        for spec in config.nodes:
            self.register(spec)
        self._restore_health()

    # ── registry ─────────────────────────────────────────────────────────────
    def register(self, spec: NodeSpec, *, replace: bool = True) -> Node:
        """Add (or replace) a node. Used by ``.env`` reloads and the node cog."""
        existing = self._nodes.get(spec.name)
        if existing and not replace:
            return existing
        node = Node(spec=spec)
        if existing:
            # Carry runtime state over so a reload does not blank the status UI.
            node.status = existing.status
            node.latency_ms = existing.latency_ms
            node.load = existing.load
            node.servers = existing.servers
            node.checked_at = existing.checked_at
            node.online_since = existing.online_since
            node.offline_since = existing.offline_since
            node.note = existing.note
            node.lxc_servers = existing.lxc_servers
            node.kvm_servers = existing.kvm_servers
            node.failures = existing.failures
            node._ticks_in_state = existing._ticks_in_state
            node._sim = dict(existing._sim)
        self._nodes[spec.name] = node
        return node

    def unregister(self, name: str) -> bool:
        return self._nodes.pop(str(name).lower(), None) is not None

    @property
    def nodes(self) -> List[Node]:
        return list(self._nodes.values())

    def __len__(self) -> int:
        return len(self._nodes)

    def __contains__(self, name: object) -> bool:
        return str(name).lower() in self._nodes

    def get(self, name: Any) -> Optional[Node]:
        """Look a node up by name, host, Tailscale IP or MagicDNS label."""
        if name is None:
            return None
        if isinstance(name, Node):
            return self._nodes.get(name.name)
        wanted = str(name).strip().lower()
        if not wanted:
            return None
        node = self._nodes.get(wanted)
        if node:
            return node
        for candidate in self._nodes.values():
            if candidate.host.lower() == wanted:
                return candidate
            if candidate.host.lower().startswith(wanted + "."):
                return candidate
            if wanted.startswith(candidate.host.lower() + "."):
                return candidate
        return None

    def driver_for(self, node: Node) -> Any:
        """Return (and cache) the driver that talks to ``node``."""
        cached = self.drivers.get(node.name)
        if cached is not None:
            return cached
        if self._driver_factory is None:
            raise PlacementError("No node driver is configured for this cluster")
        driver = self._driver_factory(node.spec)
        self.drivers[node.name] = driver
        return driver

    def on_status_change(self, callback: Callable[[Node, NodeStatus], Awaitable[None]]) -> None:
        """Register an async listener fired whenever a node changes state."""
        self._listeners.append(callback)

    # ── filtering ────────────────────────────────────────────────────────────
    def candidates(self, kind: Virtualisation = Virtualisation.LXC, *,
                   group: str = "default", region: str = "",
                   require_online: bool = True,
                   include_maintenance: bool = False) -> List[Node]:
        """Nodes that could host ``kind``, best first.

        Every caller is choosing where to *put* a server (placement, the deploy
        picker, a migration target), so a node parked in maintenance is left out
        unless ``include_maintenance`` is passed for diagnostics.
        """
        out: List[Node] = []
        for node in self._nodes.values():
            if not node.supports(kind):
                continue
            if not node.spec.accepts(kind, group):
                continue
            if region and node.region and node.region.lower() != region.lower():
                continue
            if not include_maintenance and node.in_maintenance:
                continue
            if require_online and not node.healthy:
                continue
            out.append(node)
        out.sort(key=lambda n: (
            0 if n.status is NodeStatus.ONLINE else 1,
            n.load.score,
            n.servers,
            n.name,
        ))
        return out

    def place(self, kind: Virtualisation, *, group: str = "default", region: str = "",
              ram_mb: int = 0, prefer: str = "", exclude: Sequence[str] = ()) -> Placement:
        """Pick the best node for a new server.

        ``prefer`` may name a node the user asked for; it is honoured when that
        node is usable, otherwise the normal best-fit choice applies.
        """
        blocked = {str(name).lower() for name in exclude}
        pool = [n for n in self.candidates(kind, group=group, region=region)
                if n.name not in blocked]
        if not pool:
            online = [n for n in self._nodes.values() if n.healthy]
            available = [n for n in online if not n.in_maintenance and n.supports(kind)]
            parked = [n.name for n in self._nodes.values()
                      if n.in_maintenance and n.supports(kind)]
            if not self._nodes:
                return Placement(None, "No nodes are configured right now — an admin can add one in the admin dashboard.", False)
            if parked and not available:
                return Placement(
                    None,
                    f"`{', '.join(parked)}` is in maintenance, so no node is accepting "
                    f"new {kind.value.upper()} servers right now.",
                    False,
                )
            if not online:
                return Placement(None, "Every node is offline right now. Try again in a moment.", False)
            if not any(n.supports(kind) for n in self._nodes.values()):
                return Placement(
                    None,
                    f"No node offers {kind.value.upper()} servers right now.",
                    False,
                )
            return Placement(None, f"No online node has room for a new {kind.value.upper()} server.", False)

        prefer_note = ""
        if prefer:
            wanted = self.get(prefer)
            if wanted is not None and wanted in pool:
                has_slots = wanted.capacity_left > 0
                has_ram = (not ram_mb or not wanted.load.ram_total_mb
                           or wanted.load.free_ram_mb >= ram_mb)
                if has_slots and has_ram:
                    return Placement(wanted, "Requested node")
                prefer_note = f"`{wanted.name}` is full — "
            elif wanted is not None and wanted.in_maintenance:
                prefer_note = f"`{wanted.name}` is in maintenance — "
            elif wanted is not None and not wanted.healthy:
                prefer_note = f"`{wanted.name}` is {wanted.status.value} — "
            elif wanted is not None and not wanted.supports(kind):
                return Placement(None, f"`{wanted.name}` does not offer {kind.value.upper()} servers.", False)

        for node in pool:
            if node.capacity_left <= 0:
                continue
            if ram_mb and node.load.ram_total_mb and node.load.free_ram_mb < ram_mb:
                continue
            reason = f"{prefer_note}placed on `{node.name}`" if prefer_note else "Best fit (lowest load with capacity)"
            return Placement(node, reason)
        # Nobody had room for the requested RAM, but a node may still have a
        # free slot: fall back to the least loaded of those.  Over-subscribing a
        # node past ``max_servers`` is never an option, so that is a refusal.
        roomy = [n for n in pool if n.capacity_left > 0]
        if roomy:
            return Placement(roomy[0], "Least loaded node")
        return Placement(
            None,
            f"No online node has room for a new {kind.value.upper()} server "
            f"({', '.join(f'{n.name} {n.servers}/{n.max_servers}' for n in pool)}).",
            False,
        )

    # ── health loop ──────────────────────────────────────────────────────────
    def start(self) -> None:
        """Launch the background health task (idempotent)."""
        if self._task and not self._task.done():
            return
        self.started_at = util.utcnow()
        self._stop.clear()
        self._task = asyncio.get_event_loop().create_task(self._loop(), name="cluster-health")
        LOGGER.info(
            "Cluster health loop started: %d node(s), every %ss, %s checks",
            len(self._nodes), self.options.health_interval,
            "simulated" if self.options.simulated_health else "live",
        )

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        interval = max(5, int(self.options.health_interval))
        # Stagger the very first pass so the UI is populated right after boot.
        await asyncio.sleep(2)
        while not self._stop.is_set():
            try:
                await self.check_all()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                LOGGER.error("Health pass failed: %s", exc, exc_info=True)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    async def check_all(self, *, notify: bool = True) -> Dict[str, NodeStatus]:
        """Ping every node concurrently and return the resulting statuses."""
        watch = util.Stopwatch()
        results = await util.gather_results(
            (self.check(node, notify=notify) for node in self.nodes)
        )
        self.last_pass_at = util.utcnow()
        self.pass_seconds = watch.elapsed
        self.checks_run += len(self.nodes)
        statuses = {node.name: status for node, status in zip(self.nodes, results)
                    if isinstance(status, NodeStatus)}
        if self.repo is not None:
            self._persist_counters()
        return statuses

    async def check(self, node: Node, *, notify: bool = True) -> NodeStatus:
        """Run one health check against ``node`` and record the outcome."""
        previous = node.status
        if self.options.simulated_health or node.driver == "mock":
            status, latency, load, note = self._simulate(node)
        else:
            status, latency, load, note = await self._probe(node)

        node.latency_ms = latency
        if load is not None:
            node.load = load if isinstance(load, Load) else Load.from_dict(load)
        changed = node.set_status(status, note=note)
        if status is NodeStatus.OFFLINE:
            node.failures += 1
        self._persist_health(node)
        if changed:
            LOGGER.info("Node %s: %s → %s (%s)", node.name, previous.value, status.value,
                        note or f"{latency:.0f} ms")
            if notify:
                await self._notify(node, previous)
        return status

    async def _notify(self, node: Node, previous: NodeStatus) -> None:
        for listener in list(self._listeners):
            try:
                await listener(node, previous)
            except Exception as exc:  # pragma: no cover - listener bug
                LOGGER.warning("Health listener failed for %s: %s", node.name, exc)

    # ── live probe ───────────────────────────────────────────────────────────
    async def _probe(self, node: Node) -> Tuple[NodeStatus, float, Optional[Load], str]:
        """Real check: driver ping when available, otherwise a TCP connect.

        A TCP connect to the SSH/agent port over Tailscale is a genuine
        reachability test — it exercises the WireGuard tunnel end to end — and
        needs no credentials, so it works even before keys are distributed.
        """
        started = time.monotonic()
        load: Optional[Load] = None
        note = ""
        try:
            driver = self.driver_for(node)
        except Exception:
            driver = None

        if driver is not None and hasattr(driver, "ping"):
            for attempt in range(2):
                try:
                    result = await asyncio.wait_for(
                        driver.ping(), timeout=self.options.health_timeout
                    )
                    latency = (time.monotonic() - started) * 1000
                    healthy = bool(getattr(result, "ok", result))
                    raw_load = getattr(result, "load", None)
                    if isinstance(raw_load, dict):
                        load = Load.from_dict(raw_load)
                    elif isinstance(raw_load, Load):
                        load = raw_load
                    else:
                        load = await self._driver_load(driver, node)
                    note = str(getattr(result, "message", "") or "")[:200]
                    return (NodeStatus.ONLINE if healthy else NodeStatus.OFFLINE), latency, load, note
                except asyncio.TimeoutError:
                    if attempt == 0:
                        await asyncio.sleep(0.25)
                        continue
                    return (NodeStatus.OFFLINE, (time.monotonic() - started) * 1000, None,
                            f"No reply within {self.options.health_timeout:g}s")
                except Exception as exc:
                    latency = (time.monotonic() - started) * 1000
                    return NodeStatus.DEGRADED, latency, None, util.truncate(f"Driver error: {exc}", 180)

        reachable = await util.run_blocking(
            _tcp_reachable, node.host, node.spec.port, self.options.health_timeout
        )
        latency = (time.monotonic() - started) * 1000
        if reachable:
            return NodeStatus.ONLINE, latency, load, note
        return NodeStatus.OFFLINE, latency, None, f"TCP {node.spec.port} unreachable"

    async def _driver_load(self, driver: Any, node: Node) -> Optional[Load]:
        if not hasattr(driver, "host_stats"):
            return None
        try:
            stats = await asyncio.wait_for(driver.host_stats(), timeout=self.options.health_timeout)
            return Load.from_dict(stats if isinstance(stats, dict) else {})
        except Exception:
            return None

    # ── simulated probe ──────────────────────────────────────────────────────
    def _simulate(self, node: Node) -> Tuple[NodeStatus, float, Load, str]:
        """A believable fake health reading.

        The generator keeps per-node state in ``node._sim`` so numbers drift
        instead of jumping, and a node that goes offline stays offline for a few
        ticks.  ``SIMULATED_ONLINE_CHANCE`` sets the overall reliability.
        """
        sim = node._sim
        if not sim:
            sim.update({
                "cpu": self._rng.uniform(6, 35),
                "ram": self._rng.uniform(20, 55),
                "disk": self._rng.uniform(8, 40),
                "latency": self._rng.uniform(6, 45),
                "uptime": self._rng.uniform(3600, 86400 * 40),
                "ram_total": float(self._rng.choice((16384, 32768, 65536, 131072))),
                "disk_total": float(self._rng.choice((240, 480, 960, 1920))),
                "down_ticks": 0.0,
            })

        # Drift the load a little each tick and keep it inside sane bounds.
        sim["cpu"] = _clamp(sim["cpu"] + self._rng.uniform(-6, 6) + node.servers * 0.15, 1, 99)
        sim["ram"] = _clamp(sim["ram"] + self._rng.uniform(-3, 3) + node.servers * 0.2, 5, 98)
        sim["disk"] = _clamp(sim["disk"] + self._rng.uniform(-0.4, 0.5), 2, 97)
        sim["uptime"] += self.options.health_interval
        sim["latency"] = _clamp(sim["latency"] + self._rng.uniform(-4, 4), 3, 400)

        chance = self.options.simulated_online_chance
        down_ticks = sim.get("down_ticks", 0.0)
        if node.status is NodeStatus.OFFLINE and down_ticks > 0:
            sim["down_ticks"] = down_ticks - 1
            status = NodeStatus.OFFLINE
            note = "Simulated outage"
        else:
            roll = self._rng.random()
            if roll > chance:
                status = NodeStatus.OFFLINE
                sim["down_ticks"] = float(self._rng.randint(_STICKY_TICKS, _STICKY_TICKS * 3))
                note = "Simulated outage (tailscale peer not responding)"
                sim["cpu"] = 0.0
            elif roll > chance - (1 - chance) * 0.8:
                status = NodeStatus.DEGRADED
                note = "Simulated: agent replied slowly"
                sim["latency"] = _clamp(sim["latency"] * 3, 50, 900)
            else:
                status = NodeStatus.ONLINE
                note = "Simulated health check"

        ram_total = int(sim["ram_total"])
        disk_total = float(sim["disk_total"])
        load = Load(
            cpu=round(sim["cpu"], 1),
            ram=round(sim["ram"], 1),
            ram_used_mb=int(ram_total * sim["ram"] / 100),
            ram_total_mb=ram_total,
            disk=round(sim["disk"], 1),
            disk_used_gb=round(disk_total * sim["disk"] / 100, 1),
            disk_total_gb=disk_total,
            uptime_seconds=sim["uptime"],
            net_in=round(self._rng.uniform(0, 4_000_000), 1),
            net_out=round(self._rng.uniform(0, 2_500_000), 1),
            containers=node.lxc_servers,
            vms=node.kvm_servers,
            collected_at=util.utcnow(),
        )
        latency = sim["latency"] if status is not NodeStatus.OFFLINE else 0.0
        return status, round(latency, 1), load, note

    # ── counters ─────────────────────────────────────────────────────────────
    def apply_server_counts(self, counts: Dict[str, Dict[str, int]]) -> None:
        """Feed ``{node: {"total": n, "lxc": n, "kvm": n}}`` from the repository."""
        for name, numbers in (counts or {}).items():
            node = self.get(name)
            if node is None:
                continue
            node.servers = int(numbers.get("total", 0))
            node.lxc_servers = int(numbers.get("lxc", 0))
            node.kvm_servers = int(numbers.get("kvm", 0))

    def recount_from(self, servers: Sequence[Dict[str, Any]]) -> None:
        """Recompute per-node counters from a list of server rows."""
        totals: Dict[str, Dict[str, int]] = {n.name: {"total": 0, "lxc": 0, "kvm": 0}
                                             for n in self._nodes.values()}
        for row in servers:
            name = str(row.get("node", ""))
            bucket = totals.setdefault(name, {"total": 0, "lxc": 0, "kvm": 0})
            bucket["total"] += 1
            kind = str(row.get("type", "lxc")).lower()
            if kind in bucket:
                bucket[kind] += 1
        self.apply_server_counts(totals)

    def _persist_health(self, node: Node) -> None:
        if self.repo is None:
            return
        with contextlib.suppress(Exception):
            self.repo.save_health(
                node.name, status=node.status, failures=node.failures,
                latency_ms=node.latency_ms, load=node.load.as_dict(), note=node.note,
            )

    def _persist_counters(self) -> None:
        if self.repo is None:
            return
        with contextlib.suppress(Exception):
            self.repo.snapshot(
                "cluster",
                cpu=self.average_load("cpu"),
                ram=self.average_load("ram"),
                disk=self.average_load("disk"),
                servers=sum(n.servers for n in self._nodes.values()),
                extra={
                    "nodes": len(self._nodes),
                    "online": self.online_count,
                    "pass_seconds": round(self.pass_seconds, 3),
                },
            )

    def _restore_health(self) -> None:
        """Re-hydrate statuses from the database so a restart is not a blackout."""
        if self.repo is None:
            return
        with contextlib.suppress(Exception):
            stored = self.repo.all_health()
        for name, row in (stored or {}).items():
            node = self.get(name)
            if node is None:
                continue
            # A corrupt or partially written health row must never stop the bot
            # from starting: fall back to "unknown" for that one node.
            try:
                node.status = NodeStatus(str(row.get("status", "unknown")))
                node.failures = int(row.get("failures", 0) or 0)
                node.latency_ms = float(row.get("latency_ms", 0) or 0)
                node.load = Load.from_dict(row.get("load"))
                node.note = str(row.get("note", "") or "")
                node.checked_at = util.parse_iso(row.get("checked_at"))
                since = util.parse_iso(row.get("since"))
                if node.status is NodeStatus.OFFLINE:
                    node.offline_since = since
                else:
                    node.online_since = since
            except (ValueError, TypeError, KeyError) as exc:
                LOGGER.warning("ignoring unreadable health row for %s: %s", name, exc)

    # ── aggregation for the UI ───────────────────────────────────────────────
    @property
    def online_count(self) -> int:
        return sum(1 for n in self._nodes.values() if n.status in (NodeStatus.ONLINE, NodeStatus.DEGRADED))

    @property
    def offline_nodes(self) -> List[Node]:
        return [n for n in self._nodes.values() if n.status is NodeStatus.OFFLINE]

    @property
    def total_servers(self) -> int:
        return sum(n.servers for n in self._nodes.values())

    @property
    def total_capacity(self) -> int:
        return sum(n.max_servers for n in self._nodes.values())

    @property
    def tailscale_coverage(self) -> float:
        if not self._nodes:
            return 0.0
        return util.percent(sum(1 for n in self._nodes.values() if n.is_tailscale), len(self._nodes))

    def average_load(self, metric: str = "cpu") -> float:
        online = [n for n in self._nodes.values() if n.status is not NodeStatus.OFFLINE]
        if not online:
            return 0.0
        return round(sum(getattr(n.load, metric, 0.0) for n in online) / len(online), 1)

    def busiest(self) -> Optional[Node]:
        online = [n for n in self._nodes.values() if n.healthy]
        return max(online, key=lambda n: n.load.score) if online else None

    def slowest(self) -> Optional[Node]:
        online = [n for n in self._nodes.values() if n.status is not NodeStatus.OFFLINE]
        return max(online, key=lambda n: n.latency_ms) if online else None

    def health_line(self) -> str:
        """One-line summary: ``3/4 online • avg 12 ms • 7 servers``."""
        total = len(self._nodes)
        if not total:
            return "no nodes configured"
        bits = [
            f"{self.online_count}/{total} online",
            f"avg {self.average_load('cpu'):.0f}% CPU",
            f"{self.total_servers} server(s)",
        ]
        if self.last_pass_at:
            bits.append(f"checked {util.relative(self.last_pass_at)}")
        return " • ".join(bits)

    def status_lines(self, *, limit: int = 12) -> List[str]:
        """One :func:`~app.theme.node_card` per node, for the status embed."""
        cards = []
        for node in self.nodes[:limit]:
            cards.append(theme.node_card(
                {
                    "name": node.name,
                    "status": node.status,
                    "host": node.host,
                    "types": node.types,
                    "driver": node.driver,
                    "region": node.region,
                    "maintenance": node.in_maintenance,
                    "load": node.load.as_dict(),
                },
                servers=node.servers,
            ))
        if len(self._nodes) > limit:
            cards.append(f"-# … and {len(self._nodes) - limit} more node(s)")
        return cards

    def as_dict(self) -> Dict[str, Any]:
        return {
            "nodes": [node.as_dict() for node in self.nodes],
            "online": self.online_count,
            "total": len(self._nodes),
            "servers": self.total_servers,
            "capacity": self.total_capacity,
            "checks_run": self.checks_run,
            "last_pass": self.last_pass_at.isoformat() if self.last_pass_at else None,
            "simulated": self.options.simulated_health,
        }


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _tcp_reachable(host: str, port: int, timeout: float) -> bool:
    """Blocking TCP connect probe — run it through :func:`util.run_blocking`."""
    sock = None
    try:
        sock = socket.create_connection((host, int(port)), timeout=max(0.5, float(timeout)))
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()


def resolve_local_ip(host: str = "100.64.0.1") -> str:
    """The address this machine uses to reach the Tailscale network.

    This is the "get ip local" the bot reports for itself and for each node it
    runs on: a UDP socket is pointed at a Tailscale-range address (no packet is
    actually sent) and the kernel picks the outgoing interface, which gives the
    local Tailscale IP when ``tailscale up`` is active.
    """
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(1.0)
        sock.connect((host, 53))
        return str(sock.getsockname()[0])
    except OSError:
        with contextlib.suppress(OSError):
            return socket.gethostbyname(socket.gethostname())
        return "127.0.0.1"
    finally:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()


def tailscale_addresses() -> List[str]:
    """Every local IPv4 in the Tailscale CGNAT range (``100.64.0.0/10``)."""
    found: List[str] = []
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = info[4][0]
            if address.startswith("100.") and address not in found:
                parts = address.split(".")
                if len(parts) == 4 and 64 <= int(parts[1]) <= 127:
                    found.append(address)
    primary = resolve_local_ip()
    if primary.startswith("100.") and primary not in found:
        found.insert(0, primary)
    return found


__all__ = [
    "ClusterManager", "Load", "Node", "Placement", "PlacementError",
    "resolve_local_ip", "tailscale_addresses",
]
