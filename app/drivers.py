"""
Node drivers
============

A *driver* is the only thing in the bot that knows how a server is actually
built.  Everything above it works with :class:`~app.models.ServerBlueprint` and
:class:`~app.models.NodeResult`, so the same commands and panels drive LXC
containers, KVM virtual machines, a remote HTTP agent, or nothing at all.

Four implementations
--------------------
:class:`SshNodeDriver`
    Production driver.  Connects to the node's **Tailscale IP** with the system
    ``ssh`` binary and runs the node's own tooling.  It detects whether the node
    exposes ``lxc``/``incus`` and/or ``virsh`` and dispatches per server type.
    No agent has to be installed on the node.
:class:`AgentDriver`
    Talks to the bundled HTTP agent (``agent/node_agent.py``) over Tailscale
    with a per-node API key.  Use it when you do not want to give the bot SSH
    access.
:class:`MockDriver`
    A complete in-memory node: servers have states, statistics drift, ports
    really get allocated.  This is what ``NODE_DRIVER=mock`` selects and what
    the test-suite runs against, so the whole bot can be exercised without any
    hardware.
:class:`LocalDriver`
    Runs the same commands on the machine the bot lives on (useful when the bot
    itself is the node).

LXC vs KVM
----------
``lxc``
    System container managed through the LXD/Incus CLI: ``launch``, ``start``,
    ``stop``, ``exec``, ``config device add … proxy`` for port forwarding,
    limits set with ``limits.cpu`` / ``limits.memory`` / root-disk
    ``size``.  Boots in seconds and shares the host kernel.
``kvm``
    Real virtual machine managed through ``virsh`` + ``qemu-img`` +
    ``virt-install``: its own kernel, so nested virtualisation and custom
    kernels work.  Networking goes through a bridge (``virbr0`` or a custom
    one) and port forwarding is a DNAT rule on the node, which keeps working
    after a reboot because it is written to a rules file the driver reloads.
"""

from __future__ import annotations

import abc
import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import util
from .config import ClusterOptions, NodeSpec, NodeStatus, Virtualisation
from .models import (
    Credentials,
    DEFAULT_OS,
    NodeResult,
    PingResult,
    ServerBlueprint,
    ServerInfo,
    os_family,
    os_image,
    os_label,
)

LOGGER = logging.getLogger("drivers")

#: Where the driver writes generated artefacts (cloud-init seeds, NAT rules).
REMOTE_STATE_DIR = "/var/lib/hosting-bot"

#: Bridge a KVM guest is attached to when the node has no explicit one.
DEFAULT_BRIDGE = "virbr0"


class DriverError(RuntimeError):
    """A driver could not be built or the node refused to talk to us."""


# ═════════════════════════════════════════════════════════════════════════════
# Command plumbing
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class CommandResult:
    """Raw result of a command run on a node."""

    code: int = 0
    stdout: str = ""
    stderr: str = ""
    seconds: float = 0.0
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out

    @property
    def output(self) -> str:
        return (self.stdout or self.stderr or "").strip()

    def as_node_result(self, message: str = "") -> NodeResult:
        return NodeResult(
            ok=self.ok,
            message=message or ("OK" if self.ok else "command failed"),
            stdout=self.stdout,
            stderr=self.stderr,
            code=self.code,
            seconds=self.seconds,
        )


def _child_env() -> Dict[str, str]:
    """A minimal environment for node commands.

    Inheriting the bot's environment leaks ``DISCORD_TOKEN`` and ``SECRET_KEY``
    into every subprocess (and into anything the subprocess logs), so only the
    handful of variables a shell actually needs is passed on.
    """
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin",
        "HOME": os.environ.get("HOME", "/root"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "TZ": os.environ.get("TZ", "UTC"),
    }


class NodeDriver(abc.ABC):
    """The contract every driver implements."""

    #: ``ssh`` | ``agent`` | ``mock`` | ``local``
    kind: str = "abstract"

    def __init__(self, spec: NodeSpec, options: Optional[ClusterOptions] = None) -> None:
        self.spec = spec
        self.options = options or ClusterOptions()

    # ── identity ─────────────────────────────────────────────────────────────
    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def types(self) -> Tuple[Virtualisation, ...]:
        return self.spec.types

    def supports(self, kind: Virtualisation) -> bool:
        return kind in self.spec.types

    def describe(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "host": self.spec.host,
            "types": [t.value for t in self.types],
            "tailscale": self.spec.is_tailscale,
        }

    # ── lifecycle (implemented by subclasses) ────────────────────────────────
    @abc.abstractmethod
    async def ping(self) -> PingResult:
        """Health check; ``load`` may carry a host-stats dict."""

    @abc.abstractmethod
    async def host_stats(self) -> Dict[str, Any]:
        """CPU/RAM/disk/uptime of the node itself."""

    @abc.abstractmethod
    async def list_servers(self) -> List[Dict[str, Any]]:
        """Every server the node knows about, as plain dicts."""

    @abc.abstractmethod
    async def create(self, blueprint: ServerBlueprint, *,
                     on_step: Optional[Any] = None) -> NodeResult:
        """Build the server. ``on_step(label, state, detail)`` drives the UI."""

    @abc.abstractmethod
    async def destroy(self, name: str, kind: Virtualisation) -> NodeResult:
        """Delete the server and everything attached to it."""

    @abc.abstractmethod
    async def start(self, name: str, kind: Virtualisation) -> NodeResult:
        ...

    @abc.abstractmethod
    async def stop(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        ...

    @abc.abstractmethod
    async def restart(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        ...

    @abc.abstractmethod
    async def state(self, name: str, kind: Virtualisation) -> str:
        ...

    @abc.abstractmethod
    async def stats(self, name: str, kind: Virtualisation) -> ServerInfo:
        ...

    @abc.abstractmethod
    async def execute(self, name: str, command: str, kind: Virtualisation, *,
                      user: str = "root", timeout: Optional[int] = None) -> CommandResult:
        """Run a command *inside* the server."""

    @abc.abstractmethod
    async def console(self, name: str, kind: Virtualisation, *, lines: int = 80) -> NodeResult:
        """Tail the server's console/system log."""

    @abc.abstractmethod
    async def rebuild(self, blueprint: ServerBlueprint, *,
                      on_step: Optional[Any] = None) -> NodeResult:
        """Wipe and re-install, keeping the name and the network identity."""

    @abc.abstractmethod
    async def set_password(self, name: str, password: str, kind: Virtualisation,
                           *, user: str = "root") -> NodeResult:
        ...

    @abc.abstractmethod
    async def add_ssh_key(self, name: str, public_key: str, kind: Virtualisation,
                          *, user: str = "root") -> NodeResult:
        ...

    @abc.abstractmethod
    async def forward_port(self, name: str, guest_port: int, host_port: int,
                           kind: Virtualisation, *, protocol: str = "both",
                           guest_ip: str = "") -> NodeResult:
        ...

    @abc.abstractmethod
    async def remove_forward(self, name: str, guest_port: int, kind: Virtualisation,
                             *, protocol: str = "both") -> NodeResult:
        ...

    @abc.abstractmethod
    async def list_forwards(self, name: str, kind: Virtualisation) -> List[Dict[str, Any]]:
        ...

    @abc.abstractmethod
    async def local_ip(self, name: str, kind: Virtualisation) -> str:
        """The server's own address as seen from the node ("get ip local")."""

    # ── optional capabilities ────────────────────────────────────────────────
    async def node_local_ip(self) -> str:
        """The node's own address, as a member should dial it.

        Defaults to the address from the node line — the Tailscale IP for a
        properly configured cluster.  Drivers that can ask the node itself
        override this.
        """
        return self.spec.host

    async def snapshot(self, name: str, label: str, kind: Virtualisation) -> NodeResult:
        return NodeResult.failure("Snapshots are not supported on this node driver")

    async def restore(self, name: str, label: str, kind: Virtualisation) -> NodeResult:
        return NodeResult.failure("Snapshots are not supported on this node driver")

    async def backups(self, name: str, kind: Virtualisation) -> List[str]:
        return []

    async def resize(self, name: str, kind: Virtualisation, *, ram_mb: int = 0,
                     vcpu: int = 0, disk_gb: int = 0) -> NodeResult:
        return NodeResult.failure("Resizing is not supported on this node driver")

    async def processes(self, name: str, kind: Virtualisation, *, limit: int = 12) -> NodeResult:
        return await self.execute(
            name, "ps -eo pid,ppid,user,pcpu,pmem,etime,comm --sort=-pcpu | head -n "
                  f"{int(limit) + 1}", kind,
        )

    async def network_info(self, name: str, kind: Virtualisation) -> NodeResult:
        return await self.execute(
            name, "ip -brief addr; echo '---'; ip route; echo '---'; "
                  "cat /etc/resolv.conf 2>/dev/null | head -n 5", kind,
        )

    async def logs(self, name: str, kind: Virtualisation, *, lines: int = 60) -> NodeResult:
        return await self.execute(
            name, f"journalctl -n {int(lines)} --no-pager 2>/dev/null || "
                  f"tail -n {int(lines)} /var/log/syslog 2>/dev/null || "
                  f"tail -n {int(lines)} /var/log/messages 2>/dev/null", kind,
        )

    async def suspend(self, name: str, kind: Virtualisation) -> NodeResult:
        return await self.stop(name, kind)

    async def close(self) -> None:
        """Release any resources (sockets, sessions)."""

    # ── progress reporting ───────────────────────────────────────────────────
    async def _step(self, on_step: Optional[Any], label: str, state: str,
                    detail: str = "") -> None:
        """Report progress to the UI when a callback was supplied.

        The callback may be sync or async; either way a failing UI must never
        abort a deployment, so errors are logged at debug level only.
        """
        if on_step is None:
            return
        try:
            outcome = on_step(label, state, detail)
            if asyncio.iscoroutine(outcome):
                await outcome
        except Exception as exc:  # pragma: no cover - UI callback bug
            LOGGER.debug("progress callback failed: %s", exc)


# ═════════════════════════════════════════════════════════════════════════════
# SSH driver
# ═════════════════════════════════════════════════════════════════════════════


class SshNodeDriver(NodeDriver):
    """Runs node tooling over SSH through the Tailscale tunnel.

    The system ``ssh`` binary is used rather than a library: it honours
    ``~/.ssh/config``, agent forwarding, ``known_hosts`` and FIDO keys without
    any extra dependency, and it is what an operator would type by hand.

    Commands are always passed as an **argv list**, never as a shell string
    built from user input, and anything that has to be interpolated is run
    through :func:`util.shell_quote`.
    """

    kind = "ssh"

    def __init__(self, spec: NodeSpec, options: Optional[ClusterOptions] = None) -> None:
        super().__init__(spec, options)
        opts = options or ClusterOptions()
        self.user = spec.user or opts.default_user or "root"
        self.key = opts.ssh_key_path or os.path.expanduser("~/.ssh/id_ed25519")
        self.timeout = int(opts.command_timeout)
        self._capabilities: Dict[str, bool] = {}
        self._lock = asyncio.Lock()

    # ── transport ────────────────────────────────────────────────────────────
    def _argv(self, remote_command: Sequence[str], *, timeout: Optional[int] = None) -> List[str]:
        options = [
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={max(3, int(self.options.health_timeout))}",
            "-o", f"ServerAliveInterval={max(10, (timeout or self.timeout) // 3)}",
            "-o", "ServerAliveCountMax=3",
            "-o", "LogLevel=ERROR",
            "-o", "StrictHostKeyChecking=" + ("yes" if self.options.strict_host_keys else "accept-new"),
        ]
        if self.options.known_hosts_path:
            options += ["-o", f"UserKnownHostsFile={self.options.known_hosts_path}"]
        if self.key and Path(self.key).expanduser().exists():
            options += ["-i", str(Path(self.key).expanduser())]
        target = f"{self.user}@{self.spec.host}"
        port = str(self.spec.port) if self.spec.port != 22 else ""
        if port:
            options += ["-p", port]
        return ["ssh", *options, target, "--", *remote_command]

    async def run(self, command: Sequence[str] | str, *, timeout: Optional[int] = None,
                  stdin: Optional[str] = None, check: bool = False) -> CommandResult:
        """Execute one command on the node.

        ``command`` may be an argv list (preferred) or a shell string.  Raises
        nothing: a connection failure comes back as a non-zero exit code with
        the reason in ``stderr``, which keeps callers simple.
        """
        argv = command if isinstance(command, (list, tuple)) else ["bash", "-lc", str(command)]
        limit = int(timeout or self.timeout)
        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *self._argv(list(argv), timeout=limit),
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_child_env(),
                limit=8 * 1024 * 1024,
            )
        except FileNotFoundError:
            return CommandResult(127, "", "The ssh binary is not installed on the bot host",
                                 time.monotonic() - started)
        except OSError as exc:
            return CommandResult(1, "", f"Could not start ssh: {exc}", time.monotonic() - started)

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin.encode("utf-8") if stdin else None),
                timeout=limit,
            )
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
            return CommandResult(124, "", f"Timed out after {limit}s", limit, timed_out=True)
        except Exception as exc:  # pragma: no cover - defensive
            return CommandResult(1, "", f"ssh failed: {exc}", time.monotonic() - started)

        result = CommandResult(
            code=int(process.returncode or 0),
            stdout=(stdout or b"").decode("utf-8", "replace"),
            stderr=(stderr or b"").decode("utf-8", "replace"),
            seconds=time.monotonic() - started,
        )
        if check and not result.ok:
            LOGGER.warning("Node %s command failed (%s): %s", self.name, result.code,
                           util.truncate(result.stderr, 300))
        return result

    async def script(self, body: str, *, timeout: Optional[int] = None,
                     shell: str = "bash") -> CommandResult:
        """Pipe a script to the node's shell over stdin (no quoting pitfalls)."""
        return await self.run([shell, "-s"], timeout=timeout, stdin=body)

    async def has(self, binary: str) -> bool:
        """Cached ``command -v`` check on the node."""
        if binary in self._capabilities:
            return self._capabilities[binary]
        result = await self.run(["command", "-v", binary], timeout=15)
        found = result.ok and bool(result.stdout.strip())
        self._capabilities[binary] = found
        return found

    async def lxc_binary(self) -> str:
        """``lxc`` or ``incus``, whichever the node has."""
        for candidate in ("lxc", "incus"):
            if await self.has(candidate):
                return candidate
        return "lxc"

    async def kvm_ready(self) -> bool:
        return await self.has("virsh")

    async def guest_shell(self, name: str, kind: Virtualisation) -> str:
        """Alpine and some minimal images ship without ``bash``."""
        if kind is Virtualisation.KVM:
            return "bash"
        probe = await self.run(
            [await self.lxc_binary(), "exec", name, "--", "sh", "-c",
             "command -v bash >/dev/null 2>&1 && echo bash || echo sh"],
            timeout=25,
        )
        return "bash" if probe.ok and "bash" in probe.stdout else "sh"

    # ── health ───────────────────────────────────────────────────────────────
    async def ping(self) -> PingResult:
        started = time.monotonic()
        result = await self.run(["true"], timeout=int(self.options.health_timeout) + 5)
        seconds = time.monotonic() - started
        if result.timed_out:
            return PingResult(False, f"No reply within {self.options.health_timeout:g}s",
                              seconds=seconds)
        if not result.ok:
            detail = result.stderr.strip().splitlines()[-1:] or ["ssh failed"]
            return PingResult(False, util.truncate(detail[0], 180), seconds=seconds)
        return PingResult(True, f"ssh ok in {seconds * 1000:.0f} ms", seconds=seconds)

    async def host_stats(self) -> Dict[str, Any]:
        script = """
set -e
cpu_idle=$(top -bn1 2>/dev/null | awk '/Cpu\\(s\\)/{for(i=1;i<=NF;i++) if($i ~ /id/) print $(i-1)}' | head -n1)
if [ -z "$cpu_idle" ]; then
  read -r a b c d e f g h < /proc/stat
  cpu_idle=$(awk -v i="$e" -v t="$b+$c+$d+$e+$f+$g+$h" 'BEGIN{printf "%.1f", (i/t)*100}')
fi
awk -v idle="$cpu_idle" 'BEGIN{printf "cpu=%.1f\\n", 100-idle}'
awk '/MemTotal/{t=$2} /MemAvailable/{a=$2} END{
  used=t-a; printf "ram=%.1f\\nram_total_mb=%d\\nram_used_mb=%d\\n", (used/t)*100, t/1024, used/1024}' /proc/meminfo
df -P / 2>/dev/null | awk 'NR==2{printf "disk=%.1f\\ndisk_total_gb=%.1f\\ndisk_used_gb=%.1f\\n", ($3/$2)*100, $2/1048576, $3/1048576}'
awk '{printf "uptime=%d\\n", $1}' /proc/uptime
cat /sys/class/net/*/statistics/rx_bytes 2>/dev/null | awk '{s+=$1} END{printf "net_in=%d\\n", s}'
cat /sys/class/net/*/statistics/tx_bytes 2>/dev/null | awk '{s+=$1} END{printf "net_out=%d\\n", s}'
uname -r 2>/dev/null | head -n1 | sed 's/^/kernel=/'
echo "lxc=$(command -v lxc >/dev/null 2>&1 && echo 1 || echo 0)"
echo "incus=$(command -v incus >/dev/null 2>&1 && echo 1 || echo 0)"
echo "virsh=$(command -v virsh >/dev/null 2>&1 && echo 1 || echo 0)"
echo "tailscale=$(command -v tailscale >/dev/null 2>&1 && echo 1 || echo 0)"
if command -v tailscale >/dev/null 2>&1; then
  tailscale ip -4 2>/dev/null | head -n1 | sed 's/^/ts_ip=/' || true
fi
"""
        result = await self.script(script, timeout=25)
        return _coerce_stats(util.parse_kv(result.stdout))

    # ── servers ──────────────────────────────────────────────────────────────
    async def list_servers(self) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []
        if Virtualisation.LXC in self.types:
            found.extend(await self._lxc_list())
        if Virtualisation.KVM in self.types and await self.kvm_ready():
            found.extend(await self._kvm_list())
        return found

    async def _lxc_list(self) -> List[Dict[str, Any]]:
        binary = await self.lxc_binary()
        result = await self.run([binary, "list", "--format=json"], timeout=45)
        if not result.ok:
            return []
        rows = util.json_loads(result.stdout, [])
        out: List[Dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            out.append({
                "name": str(row.get("name", "")),
                "type": Virtualisation.LXC.value,
                "state": str(row.get("state", "unknown")).lower(),
                "ipv4": _first_address(row.get("network")),
                "ipv6": _first_address(row.get("network"), family=6),
                "pid": int(row.get("pid", 0) or 0),
                "created_at": str(row.get("created_at", ""))[:19],
                "profiles": list(row.get("profiles") or []),
            })
        return out

    async def _kvm_list(self) -> List[Dict[str, Any]]:
        result = await self.run(
            ["virsh", "list", "--all", "--name"], timeout=45
        )
        if not result.ok:
            return []
        out: List[Dict[str, Any]] = []
        for line in result.stdout.splitlines():
            name = line.strip()
            if not name:
                continue
            state = await self._kvm_state(name)
            out.append({
                "name": name,
                "type": Virtualisation.KVM.value,
                "state": state,
                "ipv4": await self._kvm_ip(name) if state == "running" else "",
            })
        return out

    async def _kvm_state(self, name: str) -> str:
        result = await self.run(["virsh", "domstate", name], timeout=20)
        if not result.ok:
            return "unknown"
        raw = result.stdout.strip().lower()
        mapping = {
            "running": "running", "idle": "running", "paused": "frozen",
            "shut off": "stopped", "shutoff": "stopped", "crashed": "error",
            "in shutdown": "restarting", "pmsuspended": "suspended",
        }
        return mapping.get(raw, raw or "unknown")

    async def _kvm_ip(self, name: str) -> str:
        result = await self.run(
            ["virsh", "domifaddr", name, "--source", "lease"], timeout=20
        )
        if not result.ok:
            result = await self.run(["virsh", "domifaddr", name], timeout=20)
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[3].count(".") == 3:
                return parts[3].split("/", 1)[0]
        return ""

    # ── dispatch ─────────────────────────────────────────────────────────────
    async def state(self, name: str, kind: Virtualisation) -> str:
        if kind is Virtualisation.KVM:
            return await self._kvm_state(name)
        binary = await self.lxc_binary()
        result = await self.run([binary, "info", name], timeout=25)
        if not result.ok:
            return "unknown"
        for line in result.stdout.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("status:"):
                return stripped.split(":", 1)[1].strip().lower()
        return "unknown"

    async def start(self, name: str, kind: Virtualisation) -> NodeResult:
        if kind is Virtualisation.KVM:
            result = await self.run(["virsh", "start", name], timeout=120)
            if result.ok or "already active" in result.stderr.lower():
                return NodeResult(True, "VM started", stdout=result.stdout, seconds=result.seconds)
            return result.as_node_result("Could not start the VM")
        binary = await self.lxc_binary()
        result = await self.run([binary, "start", name], timeout=120)
        return result.as_node_result("Container started" if result.ok else "Could not start the container")

    async def stop(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        if kind is Virtualisation.KVM:
            command = ["virsh", "destroy", name] if force else ["virsh", "shutdown", name]
            result = await self.run(command, timeout=120)
            if not force and result.ok:
                # Give ACPI a moment, then make sure it is really off.
                await asyncio.sleep(6)
                if await self.state(name, kind) == "running":
                    result = await self.run(["virsh", "destroy", name], timeout=60)
            return result.as_node_result("VM stopped" if result.ok else "Could not stop the VM")
        binary = await self.lxc_binary()
        command = [binary, "stop", name]
        if force:
            command.append("--force")
        result = await self.run(command, timeout=120)
        return result.as_node_result("Container stopped" if result.ok else "Could not stop the container")

    async def restart(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        if kind is Virtualisation.KVM:
            command = ["virsh", "reboot", name] if not force else ["virsh", "reset", name]
            result = await self.run(command, timeout=120)
            return result.as_node_result("VM rebooted" if result.ok else "Could not reboot the VM")
        binary = await self.lxc_binary()
        command = [binary, "restart", name]
        if force:
            command.append("--force")
        result = await self.run(command, timeout=180)
        return result.as_node_result("Container restarted" if result.ok else "Could not restart the container")

    async def destroy(self, name: str, kind: Virtualisation) -> NodeResult:
        if kind is Virtualisation.KVM:
            await self.run(["virsh", "destroy", name], timeout=90)
            result = await self.run(["virsh", "undefine", name, "--nvram", "--remove-all-storage"],
                                    timeout=180)
            if not result.ok and "unknown option" in result.stderr.lower():
                result = await self.run(["virsh", "undefine", name, "--remove-all-storage"], timeout=180)
            await self._kvm_clear_nat(name)
            return result.as_node_result("VM deleted" if result.ok else "Could not delete the VM")
        binary = await self.lxc_binary()
        await self.run([binary, "stop", name, "--force"], timeout=90)
        result = await self.run([binary, "delete", name], timeout=180)
        return result.as_node_result("Container deleted" if result.ok else "Could not delete the container")

    async def stats(self, name: str, kind: Virtualisation) -> ServerInfo:
        if kind is Virtualisation.KVM:
            return await self._kvm_stats(name)
        return await self._lxc_stats(name)

    async def _lxc_stats(self, name: str) -> ServerInfo:
        binary = await self.lxc_binary()
        result = await self.run([binary, "info", name], timeout=30)
        info = ServerInfo(name=name, kind=Virtualisation.LXC, node=self.name)
        if not result.ok:
            info.state = "unknown"
            return info
        for line in result.stdout.splitlines():
            stripped = line.strip()
            lowered = stripped.lower()
            if lowered.startswith("status:"):
                info.state = stripped.split(":", 1)[1].strip().lower()
            elif lowered.startswith("pid:"):
                with contextlib.suppress(ValueError):
                    info.pid = int(stripped.split(":", 1)[1].strip())
            elif lowered.startswith("created:"):
                info.created_at = util.parse_iso(stripped.split(":", 1)[1].strip())
            elif lowered.startswith("cpu usage:"):
                info.cpu = _parse_percent(stripped)
            elif lowered.startswith("memory usage:"):
                info.ram_used_mb = _parse_mb(stripped)
            elif lowered.startswith("disk usage:"):
                info.disk_used_gb = _parse_gb(stripped)
            elif lowered.startswith("network:"):
                info.raw.setdefault("network", []).append(stripped)
        addresses = await self.run(
            [binary, "list", name, "--format=json"], timeout=30
        )
        rows = util.json_loads(addresses.stdout, [])
        if isinstance(rows, list) and rows:
            info.ipv4 = _first_address(rows[0].get("network"))
            info.ipv6 = _first_address(rows[0].get("network"), family=6)
        # Limits come from the config, not from info.
        for key, attr, scale in (
            ("limits.memory", "ram_total_mb", _parse_size_mb),
            ("limits.cpu", "vcpu_count", None),
            ("volatile.eth0.hwaddr", "mac", None),
        ):
            config = await self.run([binary, "config", "get", name, key], timeout=20)
            value = config.stdout.strip()
            if not value or not config.ok:
                continue
            if attr == "ram_total_mb" and scale:
                info.ram_total_mb = scale(value)
            elif attr == "mac":
                info.raw["mac"] = value
        return info

    async def _kvm_stats(self, name: str) -> ServerInfo:
        info = ServerInfo(name=name, kind=Virtualisation.KVM, node=self.name)
        info.state = await self._kvm_state(name)
        dominfo = await self.run(["virsh", "dominfo", name], timeout=25)
        for line in dominfo.stdout.splitlines():
            key, _, value = line.partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "cpu(s)":
                with contextlib.suppress(ValueError):
                    info.raw["vcpu"] = int(value)
            elif key in ("used memory", "max memory"):
                info.ram_total_mb = _parse_mb(f"{key}: {value}")
            elif key == "id":
                with contextlib.suppress(ValueError):
                    info.pid = int(value)
        if info.state == "running":
            cpu = await self.run(["virsh", "cpu-stats", name, "--total"], timeout=25)
            for line in cpu.stdout.splitlines():
                if "cpu_time" in line:
                    with contextlib.suppress(ValueError, IndexError):
                        nanos = float(line.split()[-1])
                        info.uptime_seconds = nanos / 1e9
            info.ipv4 = await self._kvm_ip(name)
            block = await self.run(["virsh", "domblkstat", name, "--human"], timeout=25)
            for line in block.stdout.splitlines():
                if "capacity" in line.lower():
                    info.disk_total_gb = _parse_gb(line)
                elif "allocation" in line.lower():
                    info.disk_used_gb = _parse_gb(line)
            balloon = await self.run(["virsh", "dommemstat", name], timeout=25)
            for line in balloon.stdout.splitlines():
                if line.startswith("actual"):
                    with contextlib.suppress(ValueError, IndexError):
                        info.ram_used_mb = round(float(line.split()[-1]) / 1024, 1)
        return info

    # ── in-guest execution ───────────────────────────────────────────────────
    async def execute(self, name: str, command: str, kind: Virtualisation, *,
                      user: str = "root", timeout: Optional[int] = None) -> CommandResult:
        limit = int(timeout or self.timeout)
        if kind is Virtualisation.KVM:
            return await self._kvm_exec(name, command, user=user, timeout=limit)
        binary = await self.lxc_binary()
        shell = await self.guest_shell(name, kind)
        argv = [binary, "exec", name]
        if user and user != "root":
            argv += ["--user", user]
        argv += ["--", shell, "-c", command]
        return await self.run(argv, timeout=limit)

    async def _kvm_exec(self, name: str, command: str, *, user: str = "root",
                        timeout: int = 120) -> CommandResult:
        """Run a command in a VM.

        ``virsh qemu-agent-command`` is used when the guest agent answers (it
        needs no network), otherwise the driver falls back to SSH over the
        bridge IP, which requires an installed agent or an SSH key.
        """
        payload = util.json_dumps({
            "execute": "guest-exec",
            "arguments": {
                "path": "/bin/sh",
                "arg": ["-c", command],
                "capture-output": True,
            },
        })
        result = await self.run(
            ["virsh", "qemu-agent-command", name, payload], timeout=timeout
        )
        if result.ok:
            data = util.json_loads(result.stdout, {})
            pid = (data.get("return") or {}).get("pid")
            if pid is not None:
                output = await self._kvm_agent_output(name, pid, timeout=timeout)
                return output
        ip = await self._kvm_ip(name)
        if ip:
            ssh = [
                "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                "-o", f"ConnectTimeout={max(5, timeout // 4)}",
                f"{user}@{ip}", "--", "sh", "-c", command,
            ]
            return await self.run(ssh, timeout=timeout)
        return CommandResult(1, "", "No guest agent and no reachable IP for this VM", 0.0)

    async def _kvm_agent_output(self, name: str, pid: Any, *, timeout: int) -> CommandResult:
        deadline = time.monotonic() + min(timeout, 90)
        payload = util.json_dumps({
            "execute": "guest-exec-status",
            "arguments": {"pid": int(pid)},
        })
        while time.monotonic() < deadline:
            result = await self.run(["virsh", "qemu-agent-command", name, payload], timeout=20)
            data = util.json_loads(result.stdout, {})
            body = data.get("return") or {}
            if body.get("exited"):
                import base64

                stdout = base64.b64decode(body.get("out-data") or "").decode("utf-8", "replace")
                stderr = base64.b64decode(body.get("err-data") or "").decode("utf-8", "replace")
                return CommandResult(int(body.get("exitcode", 0) or 0), stdout, stderr,
                                     min(timeout, 90))
            await asyncio.sleep(1.5)
        return CommandResult(124, "", "Guest command timed out", timeout, timed_out=True)

    async def console(self, name: str, kind: Virtualisation, *, lines: int = 80) -> NodeResult:
        if kind is Virtualisation.KVM:
            log = f"/var/log/libvirt/qemu/{name}.log"
            result = await self.run(["tail", "-n", str(int(lines)), log], timeout=30)
            if not result.ok:
                result = await self.run(
                    ["sh", "-c", f"ls -t /var/log/libvirt/qemu/ 2>/dev/null | head -n 5"],
                    timeout=20,
                )
            return result.as_node_result("VM console log" if result.ok else "No console log available")
        binary = await self.lxc_binary()
        for command in (
            [binary, "exec", name, "--", "sh", "-c",
             f"tail -n {int(lines)} /var/log/syslog 2>/dev/null || "
             f"journalctl -n {int(lines)} --no-pager 2>/dev/null || "
             f"dmesg | tail -n {int(lines)}"],
            ["sh", "-c", f"tail -n {int(lines)} /var/log/lxd/{name}/lxc.log 2>/dev/null"],
        ):
            result = await self.run(command, timeout=40)
            if result.ok and result.stdout.strip():
                return result.as_node_result("Console output")
        return NodeResult.failure("No console output available yet")

    async def set_password(self, name: str, password: str, kind: Virtualisation,
                           *, user: str = "root") -> NodeResult:
        """Set a user's password inside the server without echoing it.

        The password travels over stdin, never on a command line, so it cannot
        be seen in ``ps`` on the node or in the bot's logs.
        """
        if not util.validate_password(password, minimum=8).ok:
            return NodeResult.failure("Password does not meet the policy")
        script = f"""
set -e
USER_NAME={util.shell_quote(user)}
PASS=$(cat)
if command -v chpasswd >/dev/null 2>&1; then
  printf '%s:%s\\n' "$USER_NAME" "$PASS" | chpasswd
elif command -v passwd >/dev/null 2>&1; then
  printf '%s\\n%s\\n' "$PASS" "$PASS" | passwd "$USER_NAME" >/dev/null 2>&1
else
  echo "NO_PASSWORD_TOOL" >&2
  exit 3
fi
echo PASSWORD_OK
"""
        if kind is Virtualisation.KVM:
            ip = await self._kvm_ip(name)
            if not ip:
                return NodeResult.failure("The VM has no reachable address yet — start it first")
            # The script travels as a heredoc, the password over stdin.
            result = await self.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                 f"{user}@{ip}", "--", f"sh -s <<'EOS'\n{script}\nEOS"],
                timeout=90, stdin=f"{password}\n",
            )
        else:
            binary = await self.lxc_binary()
            shell = await self.guest_shell(name, kind)
            result = await self.run(
                [binary, "exec", name, "--", shell, "-s"],
                timeout=90, stdin=f"{script}\n{password}\n",
            )
        if result.ok and "PASSWORD_OK" in result.stdout:
            return NodeResult(True, f"Password updated for `{user}`", seconds=result.seconds)
        return result.as_node_result("Could not set the password")

    async def add_ssh_key(self, name: str, public_key: str, kind: Virtualisation,
                          *, user: str = "root") -> NodeResult:
        key = str(public_key).strip()
        if not key or " " not in key or len(key) > 8000 or "\n" in key:
            return NodeResult.failure("That does not look like an SSH public key")
        if not key.split(" ", 1)[0] in ("ssh-rsa", "ssh-ed25519", "ecdsa-sha2-nistp256",
                                        "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
                                        "ssh-dss", "sk-ssh-ed25519@openssh.com"):
            return NodeResult.failure("Unsupported key type — use ed25519 or RSA")
        # ``execute`` has no stdin channel, so the key is interpolated but fully
        # shell-quoted — a key can never break out of its argument.
        inline = (
            f"mkdir -p ~{util.shell_quote(user)}/.ssh && chmod 700 ~{util.shell_quote(user)}/.ssh && "
            f"touch ~{util.shell_quote(user)}/.ssh/authorized_keys && "
            f"chmod 600 ~{util.shell_quote(user)}/.ssh/authorized_keys && "
            f"grep -qxF {util.shell_quote(key)} ~{util.shell_quote(user)}/.ssh/authorized_keys || "
            f"printf '%s\\n' {util.shell_quote(key)} >> ~{util.shell_quote(user)}/.ssh/authorized_keys && "
            f"echo KEY_OK"
        )
        result = await self.execute(name, inline, kind, user=user, timeout=60)
        if result.ok and "KEY_OK" in result.stdout:
            return NodeResult(True, f"SSH key installed for `{user}`", seconds=result.seconds)
        return result.as_node_result("Could not install the SSH key")

    # ── port forwarding ──────────────────────────────────────────────────────
    async def forward_port(self, name: str, guest_port: int, host_port: int,
                           kind: Virtualisation, *, protocol: str = "both",
                           guest_ip: str = "") -> NodeResult:
        guest_port, host_port = int(guest_port), int(host_port)
        if not (0 < guest_port <= 65535 and 0 < host_port <= 65535):
            return NodeResult.failure("Port numbers must be between 1 and 65535")
        if kind is Virtualisation.KVM:
            return await self._kvm_forward(name, guest_port, host_port, protocol=protocol,
                                           guest_ip=guest_ip)
        return await self._lxc_forward(name, guest_port, host_port, protocol=protocol)

    async def _lxc_forward(self, name: str, guest_port: int, host_port: int, *,
                           protocol: str = "both") -> NodeResult:
        """LXD/Incus proxy devices — the kernel forwards, nothing runs in userspace."""
        binary = await self.lxc_binary()
        protocols = ["tcp", "udp"] if protocol == "both" else [protocol]
        made: List[str] = []
        for proto in protocols:
            device = f"fwd{proto}{guest_port}"
            await self.run([binary, "config", "device", "remove", name, device], timeout=30)
            result = await self.run([
                binary, "config", "device", "add", name, device, "proxy",
                f"listen={proto}:0.0.0.0:{host_port}",
                f"connect={proto}:127.0.0.1:{guest_port}",
                "nat=true",
            ], timeout=40)
            if not result.ok:
                return result.as_node_result(
                    f"Could not create the {proto.upper()} forward "
                    f"({host_port} → {guest_port})"
                )
            made.append(f"{proto}:{host_port}→{guest_port}")
        return NodeResult(True, "Forward created: " + ", ".join(made), seconds=0.0)

    async def _kvm_forward(self, name: str, guest_port: int, host_port: int, *,
                           protocol: str = "both", guest_ip: str = "") -> NodeResult:
        """DNAT the node's port into the VM's bridge address.

        Rules are appended to ``/etc/hosting-bot/nat-<server>.rules`` and
        re-applied with ``iptables-restore`` so they survive a node reboot via
        the systemd unit the setup script installs.
        """
        target_ip = guest_ip or await self._kvm_ip(name)
        if not target_ip:
            return NodeResult.failure("The VM has no address yet — start it and try again")
        import ipaddress as _ipaddr
        try:
            _ip = _ipaddr.IPv4Address(str(target_ip).strip())
            if _ip.is_loopback or _ip.is_link_local or _ip.is_unspecified or _ip.is_multicast:
                return NodeResult.failure("Refusing to forward to a non-guest IPv4 address")
            target_ip = str(_ip)
        except (ValueError, _ipaddr.AddressValueError):
            return NodeResult.failure("Invalid guest IPv4 address")
        protocols = ["tcp", "udp"] if protocol == "both" else [protocol]
        lines = []
        for proto in protocols:
            lines.append(
                f"iptables -t nat -C PREROUTING -p {proto} --dport {host_port} "
                f"-j DNAT --to-destination {util.shell_quote(target_ip)}:{guest_port} 2>/dev/null || "
                f"iptables -t nat -A PREROUTING -p {proto} --dport {host_port} "
                f"-j DNAT --to-destination {util.shell_quote(target_ip)}:{guest_port}"
            )
            lines.append(
                f"iptables -C FORWARD -p {proto} -d {util.shell_quote(target_ip)} "
                f"--dport {guest_port} -j ACCEPT 2>/dev/null || "
                f"iptables -A FORWARD -p {proto} -d {util.shell_quote(target_ip)} "
                f"--dport {guest_port} -j ACCEPT"
            )
        script = f"""
set -e
mkdir -p /etc/hosting-bot
RULES=/etc/hosting-bot/nat-{util.shell_quote(name)}.rules
cat > "$RULES" <<'EOR'
{chr(10).join(lines)}
EOR
chmod 600 "$RULES"
sh "$RULES"
iptables -t nat -C POSTROUTING -s {util.shell_quote(target_ip)} -j MASQUERADE 2>/dev/null || \\
  iptables -t nat -A POSTROUTING -s {util.shell_quote(target_ip)} -j MASQUERADE
echo NAT_OK
"""
        result = await self.script(script, timeout=60)
        if result.ok and "NAT_OK" in result.stdout:
            return NodeResult(True, f"Forward created: {host_port} → {target_ip}:{guest_port}",
                              seconds=result.seconds)
        return result.as_node_result("Could not create the NAT rule (is iptables installed?)")

    async def remove_forward(self, name: str, guest_port: int, kind: Virtualisation,
                             *, protocol: str = "both") -> NodeResult:
        if kind is Virtualisation.KVM:
            script = f"""
RULES=/etc/hosting-bot/nat-{util.shell_quote(name)}.rules
if [ -f "$RULES" ]; then
  # Undo the rules we wrote, then drop the file.
  sed 's/-A PREROUTING/-D PREROUTING/; s/-A FORWARD/-D FORWARD/' "$RULES" | sh 2>/dev/null || true
  rm -f "$RULES"
fi
echo NAT_CLEARED
"""
            result = await self.script(script, timeout=40)
            return result.as_node_result("Forward removed" if result.ok else "Could not remove the forward")
        binary = await self.lxc_binary()
        protocols = ["tcp", "udp"] if protocol == "both" else [protocol]
        removed = 0
        for proto in protocols:
            device = f"fwd{proto}{int(guest_port)}"
            result = await self.run([binary, "config", "device", "remove", name, device], timeout=30)
            if result.ok:
                removed += 1
        if removed:
            return NodeResult(True, f"Removed {removed} forward(s)")
        return NodeResult.failure("No matching forward was found")

    async def list_forwards(self, name: str, kind: Virtualisation) -> List[Dict[str, Any]]:
        if kind is Virtualisation.KVM:
            result = await self.script(
                f"cat /etc/hosting-bot/nat-{util.shell_quote(name)}.rules 2>/dev/null || true",
                timeout=30,
            )
            out = []
            for line in result.stdout.splitlines():
                if "--dport" in line and "DNAT" in line:
                    parts = line.split()
                    with contextlib.suppress(ValueError, IndexError):
                        proto = parts[parts.index("-p") + 1]
                        host_port = int(parts[parts.index("--dport") + 1])
                        destination = parts[parts.index("--to-destination") + 1]
                        guest_ip, _, guest_port = destination.partition(":")
                        out.append({"protocol": proto, "host_port": host_port,
                                    "guest_port": int(guest_port), "guest_ip": guest_ip})
            return out
        binary = await self.lxc_binary()
        result = await self.run([binary, "config", "device", "show", name], timeout=30)
        return _parse_devices(result.stdout)

    async def local_ip(self, name: str, kind: Virtualisation) -> str:
        """The address the node uses to reach this server ("get ip local")."""
        if kind is Virtualisation.KVM:
            return await self._kvm_ip(name)
        binary = await self.lxc_binary()
        result = await self.run([binary, "list", name, "--format=json"], timeout=30)
        rows = util.json_loads(result.stdout, [])
        if isinstance(rows, list) and rows:
            return _first_address(rows[0].get("network")) or ""
        return ""

    async def node_local_ip(self) -> str:
        """The node's own Tailscale address, as reported by the node itself."""
        result = await self.script(
            "if command -v tailscale >/dev/null 2>&1; then tailscale ip -4 2>/dev/null | head -n1; fi\n"
            "ip -4 -brief addr show 2>/dev/null | awk '$3 ~ /^100\\./ {print $3}' | head -n1",
            timeout=25,
        )
        for line in result.stdout.splitlines():
            candidate = line.strip().split("/", 1)[0]
            if candidate.startswith("100."):
                return candidate
        return self.spec.host

    # ── resize / snapshots ───────────────────────────────────────────────────
    async def resize(self, name: str, kind: Virtualisation, *, ram_mb: int = 0,
                     vcpu: int = 0, disk_gb: int = 0) -> NodeResult:
        if kind is Virtualisation.KVM:
            changes = []
            if ram_mb:
                changes.append(["virsh", "setmaxmem", name, f"{int(ram_mb)}M", "--config"])
                changes.append(["virsh", "setmem", name, f"{int(ram_mb)}M", "--config"])
            if vcpu:
                changes.append(["virsh", "setvcpus", name, str(int(vcpu)), "--config"])
            if not changes:
                return NodeResult.failure("Nothing to change")
            failed = []
            for command in changes:
                result = await self.run(command, timeout=60)
                if not result.ok:
                    failed.append(command[1])
            if disk_gb:
                image = await self._kvm_disk_path(name)
                if image:
                    result = await self.run(
                        ["qemu-img", "resize", image, f"{int(disk_gb)}G"], timeout=300
                    )
                    if not result.ok:
                        failed.append("disk resize")
            if failed:
                return NodeResult(False, "Some changes failed: " + ", ".join(failed))
            return NodeResult(True, "VM resized — reboot the guest to apply CPU/RAM changes")

        binary = await self.lxc_binary()
        applied: List[str] = []
        if ram_mb:
            result = await self.run([binary, "config", "set", name, "limits.memory",
                                     f"{int(ram_mb)}MB"], timeout=40)
            if result.ok:
                applied.append(f"RAM {int(ram_mb)}MB")
        if vcpu:
            result = await self.run([binary, "config", "set", name, "limits.cpu",
                                     str(int(vcpu))], timeout=40)
            if result.ok:
                applied.append(f"{int(vcpu)} vCPU")
        if disk_gb:
            result = await self.run(
                [binary, "config", "device", "set", name, "root", "size", f"{int(disk_gb)}GB"],
                timeout=120,
            )
            if not result.ok:
                result = await self.run(
                    [binary, "config", "device", "add", name, "root", "disk",
                     "path=/", "pool=default", f"size={int(disk_gb)}GB"], timeout=120,
                )
            if result.ok:
                applied.append(f"disk {int(disk_gb)}GB")
        if not applied:
            return NodeResult.failure("Nothing was changed")
        return NodeResult(True, "Resized: " + ", ".join(applied))

    async def snapshot(self, name: str, label: str, kind: Virtualisation) -> NodeResult:
        safe = util.slugify(label, max_length=32) or f"snap-{int(time.time())}"
        if kind is Virtualisation.KVM:
            image = await self._kvm_disk_path(name)
            if not image:
                return NodeResult.failure("Could not find the VM's disk image")
            target = f"{image}.{safe}.qcow2"
            result = await self.run(
                ["qemu-img", "convert", "-O", "qcow2", image, target], timeout=1800
            )
            return result.as_node_result(f"Snapshot saved as `{Path(target).name}`"
                                         if result.ok else "Snapshot failed")
        binary = await self.lxc_binary()
        result = await self.run([binary, "snapshot", name, safe], timeout=1800)
        return result.as_node_result(f"Snapshot `{safe}` created" if result.ok else "Snapshot failed")

    async def restore(self, name: str, label: str, kind: Virtualisation) -> NodeResult:
        safe = util.slugify(label, max_length=32) or label
        binary = await self.lxc_binary()
        if kind is Virtualisation.KVM:
            return NodeResult.failure(
                "KVM rollback needs the VM to be stopped and the snapshot path; "
                "use the node shell for that operation"
            )
        await self.run([binary, "stop", name, "--force"], timeout=90)
        result = await self.run([binary, "restore", name, safe], timeout=1800)
        if result.ok:
            await self.run([binary, "start", name], timeout=120)
        return result.as_node_result(f"Restored `{safe}`" if result.ok else "Restore failed")

    async def _kvm_disk_path(self, name: str) -> str:
        result = await self.run(["virsh", "domblklist", name, "--details"], timeout=25)
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts and parts[0].lower() in ("file", "block") and parts[-1].startswith("/"):
                return parts[-1]
        return ""

    async def _kvm_clear_nat(self, name: str) -> None:
        await self.script(f"rm -f /etc/hosting-bot/nat-{util.shell_quote(name)}.rules", timeout=20)

    # ── creation ─────────────────────────────────────────────────────────────
    async def create(self, blueprint: ServerBlueprint, *,
                     on_step: Optional[Any] = None) -> NodeResult:
        if blueprint.kind is Virtualisation.KVM:
            return await self._kvm_create(blueprint, on_step=on_step)
        return await self._lxc_create(blueprint, on_step=on_step)

    async def rebuild(self, blueprint: ServerBlueprint, *,
                      on_step: Optional[Any] = None) -> NodeResult:
        await self._step(on_step, "Removing the old instance", "running")
        await self.destroy(blueprint.name, blueprint.kind)
        await self._step(on_step, "Rebuilding", "done")
        return await self.create(blueprint, on_step=on_step)

    async def _lxc_create(self, bp: ServerBlueprint, *, on_step: Optional[Any]) -> NodeResult:
        binary = await self.lxc_binary()
        image = os_image(bp.os or DEFAULT_OS, Virtualisation.LXC)
        name = util.shell_quote(bp.name)

        await self._step(on_step, "Preparing the node", "running")
        await self.run(["mkdir", "-p", REMOTE_STATE_DIR], timeout=30)
        await self._step(on_step, "Preparing the node", "done")

        await self._step(on_step, f"Downloading {os_label(bp.os)}", "running",
                         f"`{image}`")
        pull = await self.run([binary, "image", "list", image], timeout=60)
        if not pull.ok or not pull.stdout.strip():
            pull = await self.run([binary, "image", "copy", image, "local:"], timeout=900)
            if not pull.ok:
                await self._step(on_step, f"Downloading {os_label(bp.os)}", "failed",
                                 util.truncate(pull.stderr, 120))
                return pull.as_node_result("Could not download the OS image")
        await self._step(on_step, f"Downloading {os_label(bp.os)}", "done")

        await self._step(on_step, "Creating the container", "running")
        launch = await self.run([binary, "launch", image, bp.name], timeout=600)
        if not launch.ok:
            await self._step(on_step, "Creating the container", "failed",
                             util.truncate(launch.stderr, 120))
            return launch.as_node_result("Could not create the container")
        await self._step(on_step, "Creating the container", "done")

        await self._step(on_step, "Applying limits", "running",
                         f"{util.mb_to_text(bp.ram_mb)} • {bp.vcpu} vCPU • {bp.disk_gb} GB")
        for command in (
            [binary, "config", "set", bp.name, "limits.memory", f"{int(bp.ram_mb)}MB"],
            [binary, "config", "set", bp.name, "limits.cpu", str(int(bp.vcpu))],
            [binary, "config", "set", bp.name, "boot.autostart", "true"],
            [binary, "config", "set", bp.name, "security.privileged", "false"],
            [binary, "config", "set", bp.name, "security.nesting", "false"],
            [binary, "config", "set", bp.name, "security.idmap.isolated", "true"],
            [binary, "config", "set", bp.name, "security.devtty", "false"],
            [binary, "config", "device", "set", bp.name, "root", "size", f"{int(bp.disk_gb)}GB"],
        ):
            await self.run(command, timeout=90)
        await self.run([binary, "config", "set", bp.name, "user.owner", str(bp.user_id)], timeout=30)
        await self.run([binary, "config", "set", bp.name, "user.plan", bp.plan_key or "free"], timeout=30)
        await self.run([binary, "config", "set", bp.name, "user.hosting",
                        self.spec.name], timeout=30)
        await self._step(on_step, "Applying limits", "done")

        await self._step(on_step, "Waiting for the network", "running")
        address = await self._wait_for_address(binary, bp.name, timeout=180)
        await self._step(on_step, "Waiting for the network",
                         "done" if address else "warning", address or "no address yet")

        await self._step(on_step, "Installing SSH", "running")
        ssh = await self._install_ssh(binary, bp)
        await self._step(on_step, "Installing SSH", "done" if ssh.ok else "warning",
                         "" if ssh.ok else util.truncate(ssh.stderr, 120))

        await self._step(on_step, "Hardening", "running")
        await self._harden(binary, bp)
        await self._step(on_step, "Hardening", "done")

        await self._step(on_step, "Branding", "running")
        await self._brand(bp)
        await self._step(on_step, "Branding", "done")

        return NodeResult(
            True,
            "Container created",
            seconds=ssh.seconds,
            data={"ipv4": address, "ssh_ready": bool(ssh.ok)},
        )

    async def _kvm_create(self, bp: ServerBlueprint, *, on_step: Optional[Any]) -> NodeResult:
        if not await self.kvm_ready():
            return NodeResult.failure(
                f"`{self.name}` has no `virsh`. Install libvirt ("
                f"`apt install qemu-kvm libvirt-daemon-system virtinst`) or use an LXC node."
            )
        flavour = os_image(bp.os or DEFAULT_OS, Virtualisation.KVM)
        image_dir = f"{REMOTE_STATE_DIR}/images"
        disk = f"{image_dir}/{bp.name}.qcow2"
        seed = f"{image_dir}/{bp.name}-seed.img"

        await self._step(on_step, "Preparing the node", "running")
        await self.script(
            f"mkdir -p {util.shell_quote(image_dir)} {util.shell_quote(REMOTE_STATE_DIR)}\n"
            f"command -v qemu-img >/dev/null || {{ echo NO_QEMU_IMG >&2; exit 3; }}\n"
            f"command -v virt-install >/dev/null || {{ echo NO_VIRT_INSTALL >&2; exit 3; }}\n",
            timeout=60,
        )
        await self._step(on_step, "Preparing the node", "done")

        await self._step(on_step, "Allocating the disk", "running",
                         f"{bp.disk_gb} GB qcow2 (thin)")
        made = await self.run(
            ["qemu-img", "create", "-f", "qcow2", disk, f"{int(bp.disk_gb)}G"], timeout=120
        )
        if not made.ok:
            await self._step(on_step, "Allocating the disk", "failed")
            return made.as_node_result("Could not create the disk image")
        await self._step(on_step, "Allocating the disk", "done")

        await self._step(on_step, "Building cloud-init seed", "running")
        seed_ok = await self._kvm_seed(bp, seed, disk)
        await self._step(on_step, "Building cloud-init seed",
                         "done" if seed_ok else "warning")

        await self._step(on_step, f"Installing {os_label(bp.os)}", "running",
                         f"`{flavour}` • this takes a few minutes")
        bridge = bp.labels.get("bridge") or DEFAULT_BRIDGE
        argv = [
            "virt-install",
            "--name", bp.name,
            "--memory", str(int(bp.ram_mb)),
            "--vcpus", str(int(bp.vcpu)),
            "--cpu", "host-model",
            "--os-variant", flavour.split("/", 1)[-1],
            "--disk", f"path={disk},format=qcow2,bus=virtio,cache=none,io=threads",
            "--network", f"bridge={bridge},model=virtio",
            "--graphics", "none",
            "--serial", "pty",
            "--console", "pty,target.type=serial",
            "--noautoconsole",
            "--noreboot",
        ]
        if seed_ok:
            argv += [
                "--cloud-init",
                f"user-data={REMOTE_STATE_DIR}/cloud/{bp.name}-user-data,"
                f"meta-data={REMOTE_STATE_DIR}/cloud/{bp.name}-meta-data",
            ]
        else:
            argv.append("--import")
        install = await self.run(argv, timeout=int(self.options.provisioning_timeout))
        if not install.ok and "--cloud-init" in install.stderr:
            # Older virt-install has no --cloud-init: fall back to a seed ISO.
            argv = [part for part in argv if not part.startswith(("user-data", "--cloud-init"))]
            argv += ["--disk", f"path={seed},device=cdrom"]
            install = await self.run(argv, timeout=int(self.options.provisioning_timeout))
        if not install.ok:
            await self._step(on_step, f"Installing {os_label(bp.os)}", "failed",
                             util.truncate(install.stderr, 150))
            await self.run(["virsh", "undefine", bp.name, "--remove-all-storage"], timeout=120)
            return install.as_node_result("Could not install the VM")
        await self._step(on_step, f"Installing {os_label(bp.os)}", "done")

        await self._step(on_step, "Booting the guest", "running")
        await self.run(["virsh", "start", bp.name], timeout=180)
        address = ""
        for _ in range(40):
            address = await self._kvm_ip(bp.name)
            if address:
                break
            await asyncio.sleep(5)
        await self._step(on_step, "Booting the guest", "done" if address else "warning",
                         address or "waiting for a DHCP lease")

        await self._step(on_step, "Recording metadata", "running")
        await self.run(
            ["virsh", "metadata", bp.name, f"<hosting:owner>{bp.user_id}</hosting:owner>",
             "--uri", "http://hosting.bot/"], timeout=30,
        )
        await self._step(on_step, "Recording metadata", "done")

        return NodeResult(True, "Virtual machine created", seconds=install.seconds,
                          data={"ipv4": address, "disk": disk})

    async def _kvm_seed(self, bp: ServerBlueprint, seed: str, disk: str) -> bool:
        """Write cloud-init user/meta data (and optionally a seed ISO)."""
        cloud_dir = f"{REMOTE_STATE_DIR}/cloud"
        user_data = (
            "#cloud-config\n"
            f"hostname: {bp.hostname or bp.name}\n"
            "ssh_pwauth: true\n"
            "disable_root: false\n"
            "users:\n"
            "  - name: root\n"
            "    lock_passwd: false\n"
            f"chpasswd:\n  list: |\n    {bp.ssh_user}:{bp.password}\n  expire: false\n"
            "package_update: true\n"
            "packages: [openssh-server]\n"
            "runcmd:\n"
            "  - systemctl enable --now ssh || systemctl enable --now sshd\n"
            f"  - echo '{util.strip_control(self._motd(bp))}' > /etc/motd\n"
        )
        meta_data = f"instance-id: {bp.name}\nlocal-hostname: {bp.hostname or bp.name}\n"
        script = f"""
set -e
mkdir -p {util.shell_quote(cloud_dir)}
cat > {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-user-data <<'EOU'
{user_data}
EOU
cat > {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-meta-data <<'EOM'
{meta_data}
EOM
chmod 600 {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-user-data
if command -v cloud-localds >/dev/null 2>&1; then
  cloud-localds {util.shell_quote(seed)} \\
    {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-user-data \\
    {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-meta-data
elif command -v genisoimage >/dev/null 2>&1; then
  genisoimage -output {util.shell_quote(seed)} -volid cidata -joliet -rock \\
    {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-user-data \\
    {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-meta-data
elif command -v mkisofs >/dev/null 2>&1; then
  mkisofs -output {util.shell_quote(seed)} -volid cidata -joliet -rock \\
    {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-user-data \\
    {util.shell_quote(cloud_dir)}/{util.shell_quote(bp.name)}-meta-data
else
  echo NO_SEED_TOOL
  exit 4
fi
echo SEED_OK
"""
        result = await self.script(script, timeout=180)
        return result.ok and "SEED_OK" in result.stdout

    async def _wait_for_address(self, binary: str, name: str, *, timeout: int = 180) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = await self.run([binary, "list", name, "--format=json"], timeout=30)
            rows = util.json_loads(result.stdout, [])
            if isinstance(rows, list) and rows:
                address = _first_address(rows[0].get("network"))
                if address:
                    return address
            await asyncio.sleep(4)
        return ""

    async def _install_ssh(self, binary: str, bp: ServerBlueprint) -> CommandResult:
        """Install and configure sshd inside the container.

        The password is piped over stdin, never placed on a command line.  The
        script prints ``SSH_SETUP_OK`` or ``SSH_ERROR`` so the caller can tell
        success from a partial install.
        """
        family = os_family(bp.os)
        if family == "alpine":
            install = "apk add --no-cache openssh openrc"
            service = "rc-update add sshd; rc-service sshd start"
            config_path = "/etc/ssh/sshd_config"
        elif family == "rhel":
            install = "(command -v dnf >/dev/null && dnf install -y openssh-server) || yum install -y openssh-server"
            service = "systemctl enable --now sshd"
            config_path = "/etc/ssh/sshd_config"
        elif family == "suse":
            install = "zypper --non-interactive install openssh-server"
            service = "systemctl enable --now sshd"
            config_path = "/etc/ssh/sshd_config"
        else:
            install = "DEBIAN_FRONTEND=noninteractive apt-get update -qq && " \
                      "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server"
            service = "systemctl enable --now ssh 2>/dev/null || service ssh start"
            config_path = "/etc/ssh/sshd_config"

        script = f"""
set -e
export DEBIAN_FRONTEND=noninteractive
{install} >/dev/null 2>&1 || {{ echo SSH_ERROR install >&2; exit 3; }}
mkdir -p /run/sshd /etc/ssh
ssh-keygen -A >/dev/null 2>&1 || true
sed -i 's/^#\\?PermitRootLogin.*/PermitRootLogin yes/' {config_path} 2>/dev/null || true
sed -i 's/^#\\?PasswordAuthentication.*/PasswordAuthentication yes/' {config_path} 2>/dev/null || true
grep -q '^PermitRootLogin' {config_path} 2>/dev/null || echo 'PermitRootLogin yes' >> {config_path}
grep -q '^PasswordAuthentication' {config_path} 2>/dev/null || echo 'PasswordAuthentication yes' >> {config_path}
grep -q '^UseDNS no' {config_path} 2>/dev/null || echo 'UseDNS no' >> {config_path}
PASS=$(cat)
USER_NAME={util.shell_quote(bp.ssh_user)}
if [ "$USER_NAME" != "root" ] && ! id "$USER_NAME" >/dev/null 2>&1; then
  (command -v useradd >/dev/null && useradd -m -s /bin/bash "$USER_NAME") || adduser -D "$USER_NAME"
fi
printf '%s:%s\\n' "$USER_NAME" "$PASS" | chpasswd
{service} >/dev/null 2>&1 || /usr/sbin/sshd 2>/dev/null || true
sleep 1
if pgrep -x sshd >/dev/null 2>&1 || ss -ltn 2>/dev/null | grep -q ':22 '; then
  echo SSH_SETUP_OK
else
  echo SSH_ERROR sshd-not-running >&2
  exit 4
fi
"""
        return await self.run(
            [binary, "exec", bp.name, "--", "sh", "-s"],
            timeout=600, stdin=f"{script}\n{bp.password}\n",
        )

    async def _harden(self, binary: str, bp: ServerBlueprint) -> None:
        """Apply strict unprivileged-container isolation profile."""
        settings = {
            "security.privileged": "false",
            "security.nesting": "false",
            "security.idmap.isolated": "true",
            "security.devtty": "false",
            "security.protection.shift": "false",
            "security.syscalls.deny_default": "true",
            "security.syscalls.deny": (
                "bpf, chroot, create_module, delete_module, fanotify_init, finit_module, "
                "init_module, io_uring_enter, io_uring_register, io_uring_setup, keyctl, "
                "kexec_file_load, kexec_load, lookup_dcookie, modify_ldt, mount, move_pages, "
                "name_to_handle_at, open_by_handle_at, perf_event_open, personality, "
                "pivot_root, process_vm_readv, process_vm_writev, ptrace, reboot, setns, "
                "swapoff, swapon, syslog, umount, umount2, unshare, userfaultfd, vhangup"
            ),
            "security.syscalls.intercept.mknod": "false",
            "security.syscalls.intercept.mount": "false",
            "security.syscalls.intercept.setxattr": "false",
            "security.syscalls.intercept.bpf": "false",
            "limits.memory.enforce": "hard",
            "limits.memory.swap": "false",
            "limits.processes": "1024",
            "boot.autostart": "true",
            "boot.autostart.delay": "5",
        }
        for key, value in settings.items():
            await self.run([binary, "config", "set", bp.name, key, value], timeout=40)
        # Strip any leftover raw.lxc directives (bind mounts, hooks, apparmor overrides)
        await self.run([binary, "config", "unset", bp.name, "raw.lxc"], timeout=20)

    async def _brand(self, bp: ServerBlueprint) -> None:
        """Write the hosting MOTD and hostname into the new server."""
        motd = self._motd(bp)
        script = f"""
hostnamectl set-hostname {util.shell_quote(bp.hostname or bp.name)} 2>/dev/null || \\
  echo {util.shell_quote(bp.hostname or bp.name)} > /etc/hostname
cat > /etc/motd <<'EOM'
{motd}
EOM
chmod 644 /etc/motd
echo BRANDED
"""
        await self.execute(bp.name, script, Virtualisation.LXC, timeout=60)

    def _motd(self, bp: ServerBlueprint) -> str:
        """The message a user sees on login — built from the config's MOTD.

        Unlike the reference hosting, nothing is piped in from a remote script:
        the text is generated locally so the banner cannot be changed by a
        third party after the server is built.
        """
        from .config import DEFAULT_BRAND

        configured = (self.spec.group and "") or ""
        header = os.environ.get("HOST_MOTD_HEADER") or ""
        lines = [
            "──────────────────────────────────────────────",
            f"  {bp.hostname or bp.name} • {os_label(bp.os)} • {bp.kind.value.upper()}",
            f"  {util.mb_to_text(bp.ram_mb)} RAM • {bp.vcpu} vCPU • {bp.disk_gb} GB disk",
            f"  Node {self.name} • owner {bp.user_id}",
            "──────────────────────────────────────────────",
        ]
        if header:
            lines.insert(1, f"  {header}")
        if configured:
            lines.append(f"  Pool: {configured}")
        lines.append(f"  {DEFAULT_BRAND}")
        lines.append("")
        return "\n".join(lines)


# ═════════════════════════════════════════════════════════════════════════════
# Local driver (the bot host is the node)
# ═════════════════════════════════════════════════════════════════════════════


class LocalDriver(SshNodeDriver):
    """Same tooling as :class:`SshNodeDriver` but executed on this machine."""

    kind = "local"

    async def run(self, command: Sequence[str] | str, *, timeout: Optional[int] = None,
                  stdin: Optional[str] = None, check: bool = False) -> CommandResult:
        argv = list(command) if isinstance(command, (list, tuple)) else ["bash", "-lc", str(command)]
        limit = int(timeout or self.timeout)
        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_child_env(),
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(stdin.encode() if stdin else None), timeout=limit
            )
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            return CommandResult(124, "", f"Timed out after {limit}s", limit, timed_out=True)
        except (OSError, FileNotFoundError) as exc:
            return CommandResult(127, "", str(exc), time.monotonic() - started)
        return CommandResult(
            int(process.returncode or 0),
            (stdout or b"").decode("utf-8", "replace"),
            (stderr or b"").decode("utf-8", "replace"),
            time.monotonic() - started,
        )

    async def ping(self) -> PingResult:
        return PingResult(True, "local node")


# ═════════════════════════════════════════════════════════════════════════════
# HTTP agent driver
# ═════════════════════════════════════════════════════════════════════════════


class AgentDriver(NodeDriver):
    """Talks to ``agent/node_agent.py`` over Tailscale with a per-node key."""

    kind = "agent"

    def __init__(self, spec: NodeSpec, options: Optional[ClusterOptions] = None) -> None:
        super().__init__(spec, options)
        if not spec.api_key:
            raise DriverError(f"Node {spec.name!r} needs NODE_{spec.name.upper()}_API_KEY")
        self.base = spec.agent_url.rstrip("/")
        self._session = None

    async def _client(self):
        if self._session is None or self._session.closed:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=max(10.0, self.options.command_timeout))
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                headers={
                    "X-Node-Key": self.spec.api_key,
                    "Content-Type": "application/json",
                    "User-Agent": "hosting-bot/1.0",
                },
            )
        return self._session

    async def call(self, path: str, payload: Optional[Dict[str, Any]] = None,
                   *, timeout: Optional[float] = None) -> NodeResult:
        import hashlib
        import hmac as _hmac
        import json as _json
        import secrets as _secrets
        import aiohttp

        started = time.monotonic()
        body_bytes = _json.dumps(payload or {}, separators=(",", ":"), default=str).encode("utf-8")
        ts = str(int(time.time()))
        nonce = _secrets.token_hex(16)
        body_hash = hashlib.sha256(body_bytes).hexdigest()
        canonical = f"{ts}.{nonce}.POST.{path}.{body_hash}".encode("utf-8")
        sig = _hmac.new(self.spec.api_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
        headers = {
            "X-Node-Timestamp": ts,
            "X-Node-Nonce": nonce,
            "X-Node-Signature": sig,
            "Content-Type": "application/json",
        }
        try:
            session = await self._client()
            async with session.post(
                f"{self.base}{path}", data=body_bytes, headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout or self.options.command_timeout),
            ) as response:
                text = await response.text()
                data = util.json_loads(text, {})
                seconds = time.monotonic() - started
                if response.status == 200:
                    return NodeResult(True, str(data.get("message", "OK")),
                                      stdout=str(data.get("stdout", "")),
                                      stderr=str(data.get("stderr", "")),
                                      code=int(data.get("code", 0) or 0),
                                      seconds=seconds,
                                      data=dict(data.get("data") or {}))
                if response.status >= 400:
                    LOGGER.warning("agent %s POST %s failed: HTTP %s %s",
                                   self.name, path, response.status, text[:400])
                return NodeResult(False, str(data.get("error") or f"HTTP {response.status}"),
                                  stdout=text[:2000], seconds=seconds)
        except asyncio.TimeoutError:
            return NodeResult.failure(f"The agent on {self.name} did not reply in time",
                                      seconds=time.monotonic() - started)
        except Exception as exc:
            return NodeResult.failure(f"Agent error: {util.truncate(exc, 160)}",
                                      seconds=time.monotonic() - started)

    async def ping(self) -> PingResult:
        started = time.monotonic()
        result = await self.call("/api/ping", timeout=self.options.health_timeout + 5)
        return PingResult(result.ok, result.message,
                          load=result.data.get("stats") or None,
                          seconds=time.monotonic() - started)

    async def host_stats(self) -> Dict[str, Any]:
        result = await self.call("/api/stats", timeout=20)
        return result.data if result.ok else {}

    async def list_servers(self) -> List[Dict[str, Any]]:
        result = await self.call("/api/list", timeout=30)
        rows = result.data.get("servers") if result.ok else []
        return list(rows or [])

    async def audit_isolation(self, name: str, kind: Virtualisation = Virtualisation.LXC) -> Dict[str, Any]:
        result = await self.call("/api/audit-isolation", {"name": name, "type": kind.value}, timeout=30)
        return result.data if result.ok else {"name": name, "exposed": True, "error": result.detail}

    async def harden(self, name: str, kind: Virtualisation = Virtualisation.LXC,
                     *, allow_restart: bool = True) -> NodeResult:
        return await self.call("/api/harden", {
            "name": name, "type": kind.value, "allow_restart": allow_restart,
        }, timeout=120)

    async def create(self, blueprint: ServerBlueprint, *, on_step: Optional[Any] = None) -> NodeResult:
        payload = {
            "name": blueprint.name, "user_id": blueprint.user_id,
            "type": blueprint.kind.value, "os": blueprint.os,
            "ram_mb": blueprint.ram_mb, "vcpu": blueprint.vcpu,
            "disk_gb": blueprint.disk_gb, "ssh_port": blueprint.ssh_port,
            "ssh_user": blueprint.ssh_user, "password": blueprint.password,
            "hostname": blueprint.hostname, "plan": blueprint.plan_key,
        }
        await self._step(on_step, "Provisioning via agent", "running", self.name)
        result = await self.call("/api/create", payload,
                                 timeout=float(self.options.provisioning_timeout))
        await self._step(on_step, "Provisioning via agent",
                         "done" if result.ok else "failed", result.detail[:120])
        return result

    async def rebuild(self, blueprint: ServerBlueprint, *, on_step: Optional[Any] = None) -> NodeResult:
        return await self.create(blueprint, on_step=on_step)

    async def destroy(self, name: str, kind: Virtualisation) -> NodeResult:
        return await self.call("/api/destroy", {"name": name, "type": kind.value}, timeout=300)

    async def start(self, name: str, kind: Virtualisation) -> NodeResult:
        return await self.call("/api/start", {"name": name, "type": kind.value}, timeout=180)

    async def stop(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        return await self.call("/api/stop", {"name": name, "type": kind.value, "force": force},
                               timeout=180)

    async def restart(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        return await self.call("/api/restart", {"name": name, "type": kind.value, "force": force},
                               timeout=240)

    async def state(self, name: str, kind: Virtualisation) -> str:
        result = await self.call("/api/state", {"name": name, "type": kind.value}, timeout=30)
        return str(result.data.get("state", "unknown")) if result.ok else "unknown"

    async def stats(self, name: str, kind: Virtualisation) -> ServerInfo:
        result = await self.call("/api/stats/server", {"name": name, "type": kind.value}, timeout=30)
        data = result.data if result.ok else {}
        return ServerInfo(
            name=name, kind=kind, node=self.name,
            state=str(data.get("state", "unknown")),
            ipv4=str(data.get("ipv4", "")), ipv6=str(data.get("ipv6", "")),
            cpu=float(data.get("cpu", 0) or 0),
            ram_used_mb=float(data.get("ram_used_mb", 0) or 0),
            ram_total_mb=float(data.get("ram_total_mb", 0) or 0),
            disk_used_gb=float(data.get("disk_used_gb", 0) or 0),
            disk_total_gb=float(data.get("disk_total_gb", 0) or 0),
            raw=data,
        )

    async def execute(self, name: str, command: str, kind: Virtualisation, *,
                      user: str = "root", timeout: Optional[int] = None) -> CommandResult:
        result = await self.call("/api/exec", {
            "name": name, "type": kind.value, "command": command, "user": user,
        }, timeout=float(timeout or self.options.command_timeout))
        return CommandResult(result.code, result.stdout, result.stderr, result.seconds,
                             timed_out=not result.ok and "did not reply" in result.message)

    async def console(self, name: str, kind: Virtualisation, *, lines: int = 80) -> NodeResult:
        return await self.call("/api/console", {"name": name, "type": kind.value, "lines": lines},
                               timeout=60)

    async def set_password(self, name: str, password: str, kind: Virtualisation,
                           *, user: str = "root") -> NodeResult:
        return await self.call("/api/password", {
            "name": name, "type": kind.value, "user": user, "password": password,
        }, timeout=90)

    async def add_ssh_key(self, name: str, public_key: str, kind: Virtualisation,
                          *, user: str = "root") -> NodeResult:
        return await self.call("/api/ssh-key", {
            "name": name, "type": kind.value, "user": user, "key": public_key,
        }, timeout=90)

    async def forward_port(self, name: str, guest_port: int, host_port: int,
                           kind: Virtualisation, *, protocol: str = "both",
                           guest_ip: str = "") -> NodeResult:
        return await self.call("/api/forward", {
            "name": name, "type": kind.value, "guest_port": guest_port,
            "host_port": host_port, "protocol": protocol, "guest_ip": guest_ip,
        }, timeout=60)

    async def remove_forward(self, name: str, guest_port: int, kind: Virtualisation,
                             *, protocol: str = "both") -> NodeResult:
        return await self.call("/api/forward/remove", {
            "name": name, "type": kind.value, "guest_port": guest_port, "protocol": protocol,
        }, timeout=60)

    async def list_forwards(self, name: str, kind: Virtualisation) -> List[Dict[str, Any]]:
        result = await self.call("/api/forward/list", {"name": name, "type": kind.value}, timeout=30)
        return list(result.data.get("forwards") or []) if result.ok else []

    async def local_ip(self, name: str, kind: Virtualisation) -> str:
        result = await self.call("/api/ip", {"name": name, "type": kind.value}, timeout=30)
        return str(result.data.get("ip", "")) if result.ok else ""

    async def node_local_ip(self) -> str:
        """``/api/localip`` — the node reports its own tailnet (or LAN) address."""
        result = await self.call("/api/localip", {}, timeout=25)
        address = str((result.data or {}).get("ip") or "").strip()
        return address or self.spec.host

    async def snapshot(self, name: str, label: str, kind: Virtualisation) -> NodeResult:
        return await self.call("/api/snapshot", {"name": name, "type": kind.value, "label": label},
                               timeout=1800)

    async def resize(self, name: str, kind: Virtualisation, *, ram_mb: int = 0,
                     vcpu: int = 0, disk_gb: int = 0) -> NodeResult:
        return await self.call("/api/resize", {
            "name": name, "type": kind.value, "ram_mb": ram_mb, "vcpu": vcpu,
            "disk_gb": disk_gb,
        }, timeout=600)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


# ═════════════════════════════════════════════════════════════════════════════
# Mock driver
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class _MockServer:
    name: str
    kind: Virtualisation
    os: str
    state: str = "running"
    ram_mb: int = 1024
    vcpu: int = 1
    disk_gb: int = 10
    ipv4: str = ""
    password: str = ""
    user: str = "root"
    keys: List[str] = field(default_factory=list)
    forwards: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    snapshots: List[str] = field(default_factory=list)
    created_at: Optional[datetime] = None
    history: List[str] = field(default_factory=list)
    cpu: float = 0.0
    ram_used: float = 0.0
    disk_used: float = 0.0
    uptime: float = 0.0


class MockDriver(NodeDriver):
    """A fully simulated node — no SSH, no LXC, no KVM, no hardware.

    Every operation behaves like the real thing (states transition, statistics
    drift, ports are allocated, snapshots are listed), which makes it possible
    to develop, demo and unit-test the entire bot offline.  Select it with
    ``NODE_DRIVER=mock`` in ``.env`` or per node with ``node1:…:mock``.
    """

    kind = "mock"

    #: Shared across instances so a re-created driver keeps its servers.
    _world: Dict[str, Dict[str, _MockServer]] = {}

    def __init__(self, spec: NodeSpec, options: Optional[ClusterOptions] = None) -> None:
        super().__init__(spec, options)
        self.servers = self._world.setdefault(spec.name, {})
        self._counter = 100
        self.calls: List[str] = []
        self.latency = 0.05

    # ── helpers ──────────────────────────────────────────────────────────────
    def _record(self, action: str) -> None:
        self.calls.append(action)
        if len(self.calls) > 500:
            del self.calls[:250]

    async def _sleep(self, seconds: Optional[float] = None) -> None:
        await asyncio.sleep(seconds if seconds is not None else self.latency)

    def _server(self, name: str) -> Optional[_MockServer]:
        return self.servers.get(name)

    def _next_ip(self) -> str:
        self._counter += 1
        return f"10.77.{self._counter // 250}.{self._counter % 250 + 1}"

    @classmethod
    def reset_world(cls) -> None:
        cls._world.clear()

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def ping(self) -> PingResult:
        self._record("ping")
        await self._sleep(0.01)
        return PingResult(True, "mock node", load=await self.host_stats(), seconds=0.01)

    async def host_stats(self) -> Dict[str, Any]:
        self._record("host_stats")
        total_ram = 65536
        used_ram = sum(s.ram_mb for s in self.servers.values() if s.state == "running")
        total_disk = 960.0
        used_disk = sum(s.disk_gb for s in self.servers.values())
        return {
            "cpu": round(min(95.0, 4.0 + len(self.servers) * 3.5), 1),
            "ram": round(util.percent(used_ram, total_ram), 1),
            "ram_used_mb": used_ram,
            "ram_total_mb": total_ram,
            "disk": round(util.percent(used_disk, total_disk), 1),
            "disk_used_gb": round(used_disk, 1),
            "disk_total_gb": total_disk,
            "uptime": 86400 * 12,
            "net_in": 250_000.0,
            "net_out": 120_000.0,
            "containers": sum(1 for s in self.servers.values() if s.kind is Virtualisation.LXC),
            "vms": sum(1 for s in self.servers.values() if s.kind is Virtualisation.KVM),
            "mock": True,
        }

    async def list_servers(self) -> List[Dict[str, Any]]:
        self._record("list")
        return [
            {
                "name": s.name, "type": s.kind.value, "state": s.state, "ipv4": s.ipv4,
                "ram_mb": s.ram_mb, "vcpu": s.vcpu, "disk_gb": s.disk_gb, "os": s.os,
                "created_at": s.created_at.isoformat() if s.created_at else "",
            }
            for s in self.servers.values()
        ]

    async def create(self, blueprint: ServerBlueprint, *,
                     on_step: Optional[Any] = None) -> NodeResult:
        self._record(f"create:{blueprint.name}")
        if blueprint.name in self.servers:
            return NodeResult.failure(f"`{blueprint.name}` already exists on {self.name}")
        if not self.supports(blueprint.kind):
            return NodeResult.failure(
                f"{self.name} does not offer {blueprint.kind.value.upper()} servers"
            )
        steps = [
            ("Reserving the name", 0.05),
            (f"Pulling {os_label(blueprint.os)}", 0.15),
            ("Creating the " + ("container" if blueprint.kind is Virtualisation.LXC else "VM"), 0.2),
            ("Applying limits", 0.1),
            ("Attaching the network", 0.1),
            ("Installing SSH", 0.15),
            ("Hardening", 0.1),
            ("Branding", 0.05),
            ("Final health check", 0.1),
        ]
        for label, delay in steps:
            await self._step(on_step, label, "running")
            await self._sleep(delay)
            await self._step(on_step, label, "done")
        server = _MockServer(
            name=blueprint.name, kind=blueprint.kind, os=blueprint.os,
            state="running", ram_mb=blueprint.ram_mb, vcpu=blueprint.vcpu,
            disk_gb=blueprint.disk_gb, ipv4=self._next_ip(),
            password=blueprint.password, user=blueprint.ssh_user,
            created_at=util.utcnow(), uptime=0.0,
            cpu=2.0, ram_used=blueprint.ram_mb * 0.18, disk_used=blueprint.disk_gb * 0.09,
        )
        server.history.append(f"created by {blueprint.user_id}")
        self.servers[server.name] = server
        return NodeResult(True, "Server created", seconds=1.05,
                          data={"ipv4": server.ipv4, "ssh_ready": True})

    async def rebuild(self, blueprint: ServerBlueprint, *,
                      on_step: Optional[Any] = None) -> NodeResult:
        self._record(f"rebuild:{blueprint.name}")
        existing = self.servers.get(blueprint.name)
        keep_ip = existing.ipv4 if existing else ""
        forwards = dict(existing.forwards) if existing else {}
        await self.destroy(blueprint.name, blueprint.kind)
        result = await self.create(blueprint, on_step=on_step)
        if result.ok and keep_ip:
            rebuilt = self.servers[blueprint.name]
            rebuilt.ipv4 = keep_ip
            rebuilt.forwards = forwards
            rebuilt.history.append("rebuilt")
        return result

    async def destroy(self, name: str, kind: Virtualisation) -> NodeResult:
        self._record(f"destroy:{name}")
        await self._sleep(0.2)
        if self.servers.pop(name, None) is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        return NodeResult(True, "Server deleted", seconds=0.2)

    async def start(self, name: str, kind: Virtualisation) -> NodeResult:
        return await self._transition(name, "running", "started",
                                      error="already running")

    async def stop(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        return await self._transition(name, "stopped", "stopped", error="already stopped")

    async def restart(self, name: str, kind: Virtualisation, *, force: bool = False) -> NodeResult:
        server = self._server(name)
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        self._record(f"restart:{name}")
        server.state = "restarting"
        await self._sleep(0.25)
        server.state = "running"
        server.uptime = 0.0
        server.history.append("restarted")
        return NodeResult(True, "Server restarted", seconds=0.25)

    async def _transition(self, name: str, target: str, verb: str, *,
                          error: str) -> NodeResult:
        server = self._server(name)
        self._record(f"{verb}:{name}")
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        if server.state == target:
            return NodeResult.failure(f"`{name}` is {error}")
        await self._sleep(0.15)
        server.state = target
        if target == "stopped":
            server.cpu = 0.0
        server.history.append(verb)
        return NodeResult(True, f"Server {verb}", seconds=0.15)

    async def state(self, name: str, kind: Virtualisation) -> str:
        server = self._server(name)
        return server.state if server else "unknown"

    async def stats(self, name: str, kind: Virtualisation) -> ServerInfo:
        server = self._server(name)
        self._record(f"stats:{name}")
        if server is None:
            return ServerInfo(name=name, kind=kind, node=self.name, state="unknown")
        if server.state == "running":
            server.cpu = _clamp(server.cpu + (os.urandom(1)[0] - 128) / 24, 0.4, 96.0)
            server.ram_used = _clamp(
                server.ram_used + (os.urandom(1)[0] - 128) / 8,
                server.ram_mb * 0.08, server.ram_mb * 0.95,
            )
            server.disk_used = _clamp(server.disk_used + 0.01, 0.2, server.disk_gb * 0.98)
            server.uptime += 30
        return ServerInfo(
            name=name, kind=kind, node=self.name, state=server.state,
            ipv4=server.ipv4 if server.state == "running" else "",
            cpu=round(server.cpu, 1),
            ram_used_mb=round(server.ram_used, 1), ram_total_mb=float(server.ram_mb),
            disk_used_gb=round(server.disk_used, 2), disk_total_gb=float(server.disk_gb),
            net_in=round(server.cpu * 4000, 1), net_out=round(server.cpu * 1800, 1),
            uptime_seconds=server.uptime,
            processes=int(28 + server.cpu // 3),
            created_at=server.created_at,
            raw={"history": list(server.history[-10:])},
        )

    async def execute(self, name: str, command: str, kind: Virtualisation, *,
                      user: str = "root", timeout: Optional[int] = None) -> CommandResult:
        server = self._server(name)
        self._record(f"exec:{name}")
        await self._sleep(0.08)
        if server is None:
            return CommandResult(1, "", f"No such server: {name}", 0.08)
        if server.state != "running":
            return CommandResult(1, "", f"{name} is {server.state} — start it first", 0.08)
        return CommandResult(0, _fake_command_output(command, server, self), "", 0.08)

    async def console(self, name: str, kind: Virtualisation, *, lines: int = 80) -> NodeResult:
        server = self._server(name)
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        stamp = util.utcnow().strftime("%b %d %H:%M:%S")
        body = "\n".join([
            f"[{stamp}] {name}: console attached ({kind.value})",
            f"[{stamp}] systemd[1]: Started {os_label(server.os)} userspace.",
            f"[{stamp}] kernel: {server.vcpu} vCPU, {server.ram_mb} MB memory",
            f"[{stamp}] sshd[412]: Server listening on 0.0.0.0 port 22.",
            f"[{stamp}] cloud-init[289]: finished after 3.41 seconds",
            *[f"[{stamp}] {entry}" for entry in server.history[-5:]],
        ][-int(lines):])
        return NodeResult(True, "Console output", stdout=body)

    async def set_password(self, name: str, password: str, kind: Virtualisation,
                           *, user: str = "root") -> NodeResult:
        server = self._server(name)
        self._record(f"password:{name}")
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        verdict = util.validate_password(password, minimum=8)
        if not verdict.ok:
            return NodeResult.failure(verdict.message)
        await self._sleep(0.1)
        server.password = password
        server.history.append(f"password reset for {user}")
        return NodeResult(True, f"Password updated for `{user}`")

    async def add_ssh_key(self, name: str, public_key: str, kind: Virtualisation,
                          *, user: str = "root") -> NodeResult:
        server = self._server(name)
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        if public_key in server.keys:
            return NodeResult.failure("That key is already installed")
        await self._sleep(0.05)
        server.keys.append(public_key)
        server.history.append("ssh key added")
        return NodeResult(True, "SSH key installed")

    async def forward_port(self, name: str, guest_port: int, host_port: int,
                           kind: Virtualisation, *, protocol: str = "both",
                           guest_ip: str = "") -> NodeResult:
        server = self._server(name)
        self._record(f"forward:{name}:{guest_port}")
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        if int(guest_port) in server.forwards:
            return NodeResult.failure(f"Port {guest_port} is already forwarded")
        await self._sleep(0.05)
        server.forwards[int(guest_port)] = {
            "guest_port": int(guest_port), "host_port": int(host_port),
            "protocol": protocol, "guest_ip": guest_ip or server.ipv4,
        }
        return NodeResult(True, f"Forward created: {host_port} → {guest_port}")

    async def remove_forward(self, name: str, guest_port: int, kind: Virtualisation,
                             *, protocol: str = "both") -> NodeResult:
        server = self._server(name)
        if server is None or server.forwards.pop(int(guest_port), None) is None:
            return NodeResult.failure("No matching forward was found")
        return NodeResult(True, "Forward removed")

    async def list_forwards(self, name: str, kind: Virtualisation) -> List[Dict[str, Any]]:
        server = self._server(name)
        return list(server.forwards.values()) if server else []

    async def local_ip(self, name: str, kind: Virtualisation) -> str:
        server = self._server(name)
        return server.ipv4 if server else ""

    async def node_local_ip(self) -> str:
        return self.spec.host

    async def snapshot(self, name: str, label: str, kind: Virtualisation) -> NodeResult:
        server = self._server(name)
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        await self._sleep(0.2)
        server.snapshots.append(label)
        server.history.append(f"snapshot {label}")
        return NodeResult(True, f"Snapshot `{label}` created")

    async def restore(self, name: str, label: str, kind: Virtualisation) -> NodeResult:
        server = self._server(name)
        if server is None or label not in server.snapshots:
            return NodeResult.failure(f"Snapshot `{label}` was not found")
        await self._sleep(0.3)
        server.state = "running"
        server.history.append(f"restored {label}")
        return NodeResult(True, f"Restored `{label}`")

    async def backups(self, name: str, kind: Virtualisation) -> List[str]:
        server = self._server(name)
        return list(server.snapshots) if server else []

    async def resize(self, name: str, kind: Virtualisation, *, ram_mb: int = 0,
                     vcpu: int = 0, disk_gb: int = 0) -> NodeResult:
        server = self._server(name)
        if server is None:
            return NodeResult.failure(f"`{name}` does not exist on {self.name}")
        applied = []
        if ram_mb:
            server.ram_mb = int(ram_mb)
            applied.append(f"RAM {util.mb_to_text(ram_mb)}")
        if vcpu:
            server.vcpu = int(vcpu)
            applied.append(f"{int(vcpu)} vCPU")
        if disk_gb:
            server.disk_gb = int(disk_gb)
            applied.append(f"disk {int(disk_gb)}GB")
        if not applied:
            return NodeResult.failure("Nothing to change")
        server.history.append("resized " + ", ".join(applied))
        return NodeResult(True, "Resized: " + ", ".join(applied))


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


_FAKE_OUTPUTS: Dict[str, str] = {
    "uptime": " 12:34:56 up 3 days,  4:12,  1 user,  load average: 0.12, 0.09, 0.05",
    "whoami": "root",
    "hostname": "mock-server",
    "uname": "Linux mock-server 6.8.0-45-generic #45-Ubuntu SMP x86_64 GNU/Linux",
    "df": "Filesystem      Size  Used Avail Use% Mounted on\n"
          "/dev/sda1        48G  4.2G   42G  10% /",
    "free": "               total        used        free      shared  buff/cache   available\n"
            "Mem:         4030016      712384     3145728        8192      171904     3072000",
    "ps": "  PID TTY          TIME CMD\n    1 ?        00:00:03 systemd\n  412 ?        00:00:00 sshd",
    "ip": "lo               UNKNOWN        127.0.0.1/8\neth0             UP             10.77.0.101/24",
    "ss": "Netid State  Recv-Q Send-Q  Local Address:Port  Peer Address:Port\ntcp   LISTEN 0      128     0.0.0.0:22         0.0.0.0:*",
    "top": "top - 12:34:56 up 3 days,  4:12,  1 user,  load average: 0.12, 0.09, 0.05\n"
           "Tasks:  62 total,   1 running,  61 sleeping\n%Cpu(s):  2.1 us,  0.7 sy, 97.2 id",
}


def _fake_command_output(command: str, server: "_MockServer", driver: "MockDriver") -> str:
    """Plausible output for the handful of commands people type first."""
    text = command.strip()
    lowered = text.lower()
    for key, output in _FAKE_OUTPUTS.items():
        if lowered.startswith(key):
            if key == "hostname":
                return server.name
            return output
    if "echo" in lowered and lowered.startswith("echo"):
        return text.split(" ", 1)[1] if " " in text else ""
    if lowered.startswith(("cat", "head", "tail")):
        return f"(mock) contents requested by: {text}"
    if lowered.startswith(("apt", "apk", "dnf", "yum", "zypper", "pip")):
        return f"(mock) package operation simulated: {text}"
    if lowered.startswith(("systemctl", "service")):
        return f"(mock) service command simulated: {text}"
    if lowered.startswith(("ls", "dir")):
        return "bin  boot  dev  etc  home  lib  media  mnt  opt  proc  root  run  sbin  srv  sys  tmp  usr  var"
    if lowered.startswith(("pwd",)):
        return "/root"
    if lowered.startswith(("date",)):
        return util.utcnow().strftime("%a %d %b %Y %H:%M:%S %p UTC")
    return f"(mock node {driver.name}) executed: {text}"


def _coerce_stats(raw: Dict[str, str]) -> Dict[str, Any]:
    """Turn ``parse_kv`` output into numbers where it makes sense."""
    out: Dict[str, Any] = dict(raw)
    for key in ("cpu", "ram", "disk", "disk_total_gb", "disk_used_gb", "net_in", "net_out"):
        if key in out:
            with contextlib.suppress(ValueError):
                out[key] = float(out[key])
    for key in ("uptime", "ram_total_mb", "ram_used_mb"):
        if key in out:
            with contextlib.suppress(ValueError):
                out[key] = int(float(out[key]))
    return out


def _first_address(network: Any, *, family: int = 4) -> str:
    """Extract the first address of ``family`` from an LXD network dict."""
    if not isinstance(network, dict):
        return ""
    for interface in network.values():
        addresses = (interface or {}).get("addresses") or []
        for entry in addresses:
            if not isinstance(entry, dict):
                continue
            scope = str(entry.get("scope", "")).lower()
            address = str(entry.get("address", ""))
            if family == 4 and entry.get("family") == "inet" and scope != "link":
                return address
            if family == 6 and entry.get("family") == "inet6" and scope == "global":
                return address
    return ""


def _parse_devices(text: str) -> List[Dict[str, Any]]:
    """Parse ``lxc config device show`` YAML-ish output into dicts."""
    devices: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in str(text or "").splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        key, sep, value = line.strip().partition(":")
        if indent == 0 and sep:
            current = {"device": key.strip()}
            devices.append(current)
            continue
        if current is not None and sep:
            current[key.strip()] = value.strip()
    forwards = []
    for device in devices:
        listen = str(device.get("listen", ""))
        connect = str(device.get("connect", ""))
        if not listen or ":" not in listen:
            continue
        protocol, _, host_port = listen.rpartition(":")
        _, _, guest_port = connect.rpartition(":")
        with contextlib.suppress(ValueError):
            forwards.append({
                "device": device.get("device"),
                "protocol": protocol or "tcp",
                "host_port": int(host_port),
                "guest_port": int(guest_port),
            })
    return forwards


def _parse_percent(line: str) -> float:
    """``CPU usage: 12.3%`` -> ``12.3``."""
    match = re.search(r"([\d.]+)\s*%", line)
    return float(match.group(1)) if match else 0.0


def _parse_mb(line: str) -> float:
    """``Memory usage: 512.00MB`` -> ``512.0`` (also handles GB)."""
    match = re.search(r"([\d.]+)\s*(GB|MB|KB|B)", line, re.I)
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = match.group(2).upper()
    return {"B": value / 1024 / 1024, "KB": value / 1024, "MB": value,
            "GB": value * 1024}[unit]


def _parse_gb(line: str) -> float:
    match = re.search(r"([\d.]+)\s*(TB|GB|MB|KB|B)", line, re.I)
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = match.group(2).upper()
    return {"B": value / 1024 ** 3, "KB": value / 1024 ** 2, "MB": value / 1024,
            "GB": value, "TB": value * 1024}[unit]


def _parse_size_mb(value: str) -> float:
    """``2GB`` / ``2048MB`` / ``2147483648`` -> megabytes."""
    text = str(value).strip().upper()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(GB|MB|KB|B)?", text)
    if not match:
        return 0.0
    number = float(match.group(1))
    unit = match.group(2) or "B"
    return {"B": number / 1024 / 1024, "KB": number / 1024, "MB": number,
            "GB": number * 1024}[unit]


# ═════════════════════════════════════════════════════════════════════════════
# Factory
# ═════════════════════════════════════════════════════════════════════════════


def build_driver(spec: NodeSpec, options: Optional[ClusterOptions] = None) -> NodeDriver:
    """Build the driver a node's configuration asks for."""
    opts = options or ClusterOptions()
    driver = (spec.driver or opts.default_driver or "agent").lower()
    try:
        if driver == "mock":
            return MockDriver(spec, opts)
        if driver == "agent":
            return AgentDriver(spec, opts)
        if driver == "local":
            return LocalDriver(spec, opts)
        return SshNodeDriver(spec, opts)
    except DriverError:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise DriverError(f"Could not build a driver for {spec.name}: {exc}") from exc


def make_factory(options: ClusterOptions) -> Any:
    """A ``driver_factory`` bound to the cluster's options."""

    def factory(spec: NodeSpec) -> NodeDriver:
        return build_driver(spec, options)

    return factory


__all__ = [
    "AgentDriver", "CommandResult", "DriverError", "LocalDriver", "MockDriver",
    "NodeDriver", "SshNodeDriver", "build_driver", "make_factory",
]
