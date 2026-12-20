#!/usr/bin/env python3
"""
Node agent
==========

Runs **on a node**, not on the bot.  It gives the bot an HTTP API to drive that
machine, which is the alternative to letting the bot SSH in
(``NODES=…:agent`` instead of ``…:ssh``).

Why an agent at all
-------------------
The bot already speaks SSH, and for most setups that is the better choice: nothing
to install, nothing to keep running.  The agent exists for nodes where inbound
SSH is undesirable — a machine behind a restrictive firewall, a provider image
you cannot add a key to, or a node you want to keep read-only for the bot except
through an audited API.  Both drivers implement the same contract, so switching a
node from ``ssh`` to ``agent`` is a one-word change in ``.env``.

Transport
---------
Every request comes over **Tailscale**.  The agent binds to the node's Tailscale
address by default, so it is reachable from the bot and from nothing else: no
public IPv4, no port forwarding, no firewall rules.  Binding to ``0.0.0.0`` is
allowed but prints a loud warning, because that exposes the API to every
interface on the machine.

Authentication
--------------
One shared secret per node, sent as ``X-Node-Key`` and compared in constant time.
Generate it with ``--print-key`` (or ``openssl rand -hex 32``), put it in the
node's environment as ``NODE_AGENT_KEY``, and put the same value in the bot's
``.env`` as ``NODE_<NAME>_API_KEY``.

Install
-------
.. code-block:: bash

    # on the node
    sudo apt install -y python3            # 3.9+ is enough; no pip packages
    sudo mkdir -p /opt/hosting-bot
    sudo cp agent/node_agent.py /opt/hosting-bot/
    sudo NODE_AGENT_KEY=$(openssl rand -hex 32) \\
         /opt/hosting-bot/node_agent.py --print-systemd > /etc/systemd/system/hosting-agent.service
    sudo systemctl daemon-reload && sudo systemctl enable --now hosting-agent

Dependencies: **none beyond the Python standard library.**  A node should not need
a virtualenv to join the cluster.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hmac
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

VERSION = "1.0.0"
DEFAULT_PORT = 8787
DEFAULT_USER = "root"
NAT_DIR = Path("/etc/hosting-bot")
LOG = logging.getLogger("node-agent")

#: Environment handed to child processes.  Deliberately tiny: a node agent that
#: leaks its own secrets into a guest command would be a serious bug.
SAFE_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "HOME": "/root",
    "TERM": "dumb",
}

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


# ═════════════════════════════════════════════════════════════════════════════
# Small helpers
# ═════════════════════════════════════════════════════════════════════════════


def run(argv: Sequence[str], *, timeout: float = 120.0,
        stdin: str = "", user: str = "") -> Tuple[int, str, str, float]:
    """Run one command and return ``(code, stdout, stderr, seconds)``.

    ``argv`` is always a list — never a shell string — so nothing a caller sends
    can inject a second command.  ``user`` uses ``setpriv``/``su`` only when the
    caller is not already root.
    """
    started = time.monotonic()
    command = list(argv)
    if user and user != DEFAULT_USER and shutil.which("setpriv"):
        command = ["setpriv", "--reuid", user, "--regid", user, "--init-groups"] + command
    try:
        proc = subprocess.run(
            command, input=stdin, capture_output=True, text=True,
            timeout=max(1.0, float(timeout)), env=dict(SAFE_ENV), check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", time.monotonic() - started
    except FileNotFoundError:
        return 127, "", f"{command[0]}: not installed on this node", time.monotonic() - started
    except subprocess.TimeoutExpired:
        return 124, "", f"{command[0]} timed out after {timeout:.0f}s", time.monotonic() - started
    except OSError as exc:
        return 1, "", f"{command[0]}: {exc}", time.monotonic() - started


def shell(command: str, *, timeout: float = 120.0, user: str = "") -> Tuple[int, str, str, float]:
    """Run a command line through ``sh -c`` (for guest-side one-liners only)."""
    return run(["/bin/sh", "-c", command], timeout=timeout, user=user)


def valid_name(name: Any) -> bool:
    return bool(NAME_RE.match(str(name or "")))


def tailscale_ip() -> str:
    """This node's own Tailscale IPv4 address, or "" when not on a tailnet."""
    binary = shutil.which("tailscale")
    if binary:
        code, out, _err, _seconds = run([binary, "ip", "-4"], timeout=10)
        if code == 0 and out.strip():
            return out.strip().splitlines()[0].strip()
    # Fall back to scanning the interfaces for a 100.64.0.0/10 address.
    for candidate in _interface_addresses():
        if candidate.startswith("100.") and _in_cgnat(candidate):
            return candidate
    return ""


def _in_cgnat(address: str) -> bool:
    parts = address.split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return False
    first, second = int(parts[0]), int(parts[1])
    return first == 100 and 64 <= second <= 127


def _interface_addresses() -> List[str]:
    found: List[str] = []
    code, out, _err, _seconds = run(["ip", "-4", "-o", "addr", "show"], timeout=10)
    if code != 0:
        return found
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 4:
            found.append(fields[3].split("/")[0])
    return found


def read_first(path: str, default: str = "") -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default


# ═════════════════════════════════════════════════════════════════════════════
# Host statistics
# ═════════════════════════════════════════════════════════════════════════════


def host_stats() -> Dict[str, Any]:
    """CPU, memory, disk and uptime — read from /proc, no external tools."""
    cpu = _cpu_percent()
    mem = _memory()
    disk = _disk()
    uptime = _uptime()
    return {
        "hostname": socket.gethostname(),
        "agent_version": VERSION,
        "python": sys.version.split()[0],
        "cpu": cpu,
        "cores": os.cpu_count() or 1,
        "ram": mem["percent"],
        "ram_used_mb": mem["used_mb"],
        "ram_total_mb": mem["total_mb"],
        "disk": disk["percent"],
        "disk_used_gb": disk["used_gb"],
        "disk_total_gb": disk["total_gb"],
        "uptime": uptime,
        "tailscale_ip": tailscale_ip(),
        "addresses": _interface_addresses(),
        "lxc": lxc_binary(),
        "kvm": bool(shutil.which("virsh")),
        "load_average": list(os.getloadavg()) if hasattr(os, "getloadavg") else [],
    }


_CPU_SAMPLES: List[Tuple[float, float]] = []


def _cpu_percent() -> float:
    """Percentage of CPU busy since the previous call (two /proc/stat reads)."""
    line = read_first("/proc/stat")
    if not line.startswith("cpu "):
        return 0.0
    fields = [int(value) for value in line.split()[1:] if value.isdigit()]
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    total = sum(fields)
    now = time.monotonic()
    previous = _CPU_SAMPLES[-1] if _CPU_SAMPLES else None
    _CPU_SAMPLES.append((float(total), float(idle)))
    del _CPU_SAMPLES[:-2]
    if previous is None:
        # No baseline yet: take a second read 120 ms later so the first answer
        # is already meaningful instead of a flat zero.
        time.sleep(0.12)
        return _cpu_percent()
    delta_total = total - previous[0]
    delta_idle = idle - previous[1]
    if delta_total <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (1 - delta_idle / delta_total) * 100)), 1)


def _memory() -> Dict[str, float]:
    info: Dict[str, int] = {}
    for line in read_first("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        digits = re.sub(r"[^0-9]", "", rest)
        if digits:
            info[key.strip()] = int(digits)  # kB
    total_kb = float(info.get("MemTotal", 0))
    available_kb = float(info.get("MemAvailable", info.get("MemFree", 0)))
    used_kb = max(0.0, total_kb - available_kb)
    return {
        "total_mb": round(total_kb / 1024, 1),
        "used_mb": round(used_kb / 1024, 1),
        "percent": round(used_kb / total_kb * 100, 1) if total_kb else 0.0,
    }


def _disk(path: str = "/") -> Dict[str, float]:
    usage = shutil.disk_usage(path)
    return {
        "total_gb": round(usage.total / 1024 ** 3, 1),
        "used_gb": round(usage.used / 1024 ** 3, 1),
        "percent": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
    }


def _uptime() -> float:
    raw = read_first("/proc/uptime").split()
    try:
        return float(raw[0]) if raw else 0.0
    except ValueError:
        return 0.0


# ═════════════════════════════════════════════════════════════════════════════
# LXC backend (lxc or incus)
# ═════════════════════════════════════════════════════════════════════════════


_LXC_BINARY: Optional[str] = None


def lxc_binary() -> str:
    """``lxc`` or ``incus`` — whichever this node has (cached)."""
    global _LXC_BINARY
    if _LXC_BINARY is None:
        for candidate in ("lxc", "incus"):
            if shutil.which(candidate):
                _LXC_BINARY = candidate
                break
        else:
            _LXC_BINARY = ""
        if _LXC_BINARY:
            LOG.info("using %s for LXC containers", _LXC_BINARY)
    return _LXC_BINARY


def lxc(*args: str, timeout: float = 120.0, stdin: str = "") -> Tuple[int, str, str, float]:
    binary = lxc_binary()
    if not binary:
        return 127, "", "neither `lxc` nor `incus` is installed on this node", 0.0
    return run([binary, *args], timeout=timeout, stdin=stdin)


def lxc_list() -> List[Dict[str, Any]]:
    """Every container on this node, via ``list -f json``.

    JSON rather than CSV because the CSV columns differ between ``lxc`` and
    ``incus``, and between versions — the JSON keys do not.
    """
    binary = lxc_binary()
    if not binary:
        return []
    code, out, _err, _seconds = run([binary, "list", "-f", "json"], timeout=60)
    if code != 0:
        return []
    try:
        rows = json.loads(out or "[]")
    except ValueError:
        return []
    servers: List[Dict[str, Any]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "")
        if not name:
            continue
        state = str(row.get("state") or row.get("status") or "unknown")
        addresses = ((row.get("state") or {}) if isinstance(row.get("state"), dict) else {})
        ipv4 = ""
        network = (addresses.get("network") or {}) if isinstance(addresses, dict) else {}
        for interface in network.values() if isinstance(network, dict) else []:
            for entry in (interface.get("addresses") or []):
                if entry.get("family") == "inet" and entry.get("scope") == "global":
                    ipv4 = str(entry.get("address") or "")
                    break
            if ipv4:
                break
        if not ipv4:
            ipv4 = instance_ip(name, "lxc")
        servers.append({
            "name": name,
            "type": "kvm" if str(row.get("type", "")).lower() == "virtual-machine" else "lxc",
            "state": _normalise_state(state),
            "ipv4": ipv4,
            "memory": str((row.get("expanded_config") or {}).get("limits.memory", "")),
        })
    return servers


def _normalise_state(state: Any) -> str:
    value = str(state or "").strip().upper()
    table = {
        "RUNNING": "running", "STOPPED": "stopped", "FROZEN": "frozen",
        "SUSPENDED": "suspended", "READY": "stopped", "SHUT OFF": "stopped",
        "SHUTOFF": "stopped", "PAUSED": "frozen", "IDLE": "stopped",
    }
    return table.get(value, value.lower() or "unknown")


def lxc_create(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Create and configure one container."""
    name = str(spec["name"])
    image = str(spec.get("image") or "images:debian/12/cloud")
    binary = lxc_binary()
    steps: List[str] = []

    code, out, err, _seconds = lxc("launch", image, name, timeout=1800)
    if code != 0 and "already exists" not in (err + out).lower():
        return _fail(f"{binary} launch failed: {(err or out).strip()[:400]}", steps)
    steps.append(f"launched {image}")

    limits = [
        ("limits.memory", f"{int(spec.get('ram_mb') or 1024)}MB"),
        ("limits.cpu", str(int(spec.get("vcpu") or 1))),
    ]
    if int(spec.get("disk_gb") or 0) > 0:
        limits.append(("limits.disk", f"{int(spec['disk_gb'])}GB"))
    for key, value in limits:
        code, _out, err, _seconds = lxc("config", "set", name, key, value, timeout=30)
        if code != 0:
            steps.append(f"⚠️ {key}: {err.strip()[:120]}")
        else:
            steps.append(f"{key}={value}")

    for key, value in (("user.hosting.owner", str(spec.get("user_id") or "")),
                       ("user.hosting.plan", str(spec.get("plan") or "")),
                       ("user.hosting.created", time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                              time.gmtime())),
                       ("user.hosting.agent", VERSION)):
        if value:
            lxc("config", "set", name, key, value, timeout=15)

    hostname = str(spec.get("hostname") or name)
    if hostname:
        lxc("exec", name, "--", "hostnamectl", "set-hostname", hostname, timeout=60)

    address = _wait_for_address(name, kind="lxc", timeout=180)
    steps.append(f"address {address or 'not assigned yet'}")

    password = str(spec.get("password") or "")
    if password:
        ok = _set_password_lxc(name, str(spec.get("ssh_user") or DEFAULT_USER), password)
        steps.append("root password set" if ok else "⚠️ password not set")

    ssh_port = int(spec.get("ssh_port") or 0)
    if ssh_port and address:
        result = _forward_lxc(name, 22, ssh_port, "tcp", address)
        steps.append(f"ssh forwarded to host port {ssh_port}" if result["ok"]
                     else f"⚠️ ssh forward failed: {result.get('detail')}")

    return {"ok": True, "message": f"{name} created", "detail": "; ".join(steps),
            "data": {"name": name, "ipv4": address, "ssh_port": ssh_port}}


def _fail(detail: str, steps: Optional[List[str]] = None,
          status: int = 500) -> Dict[str, Any]:
    """A failure payload in the exact shape :class:`AgentDriver` expects.

    ``detail`` is what the Discord card shows; ``error`` is what the driver reads
    on a non-200 response.  Both are set so neither side ever shows a blank
    reason.
    """
    if steps:
        detail = f"{detail} ({'; '.join(steps[-4:])})"
    return {"ok": False, "message": "failed", "detail": detail, "error": detail,
            "status": status, "data": {}}


def _wait_for_address(name: str, *, kind: str, timeout: float = 180.0) -> str:
    deadline = time.monotonic() + max(5.0, timeout)
    while time.monotonic() < deadline:
        address = instance_ip(name, kind)
        if address:
            return address
        time.sleep(3)
    return ""


def instance_ip(name: str, kind: str) -> str:
    """The address an instance has on this node ("get ip local")."""
    if kind == "kvm":
        code, out, _err, _seconds = run(
            ["virsh", "domifaddr", name, "--source", "agent"], timeout=30)
        if code != 0:
            code, out, _err, _seconds = run(["virsh", "domifaddr", name], timeout=30)
        for line in out.splitlines():
            fields = line.split()
            if len(fields) >= 4 and "." in fields[3]:
                return fields[3].split("/")[0]
        return ""
    code, out, _err, _seconds = lxc("info", name, timeout=30)
    if code != 0:
        return ""
    # Prefer the first global IPv4 on any interface, then fall back to eth0.
    for pattern in (r"inet\s+(\d+\.\d+\.\d+\.\d+)",
                    r"eth0:\s+inet\s+(\d+\.\d+\.\d+\.\d+)"):
        match = re.search(pattern, out)
        if match and not match.group(1).startswith("127."):
            return match.group(1)
    return ""


def _set_password_lxc(name: str, user: str, password: str) -> bool:
    """Set a password from outside the container (chpasswd on stdin)."""
    script = (
        f"set -e\n"
        f"if ! id -u {shlex.quote(user)} >/dev/null 2>&1; then "
        f"useradd -m -s /bin/bash {shlex.quote(user)} || true; fi\n"
        f"echo {shlex.quote(user + ':' + password)} | chpasswd\n"
        f"mkdir -p /home/{shlex.quote(user)}/.ssh 2>/dev/null || true\n"
        f"echo PASSWORD_OK\n"
    )
    code, out, _err, _seconds = lxc("exec", name, "--", "/bin/sh", "-c", "-",
                                    stdin=script, timeout=120)
    return code == 0 and "PASSWORD_OK" in out


def _forward_lxc(name: str, guest_port: int, host_port: int, protocol: str,
                 guest_ip: str = "") -> Dict[str, Any]:
    """LXC forwards a port with a *proxy device*, not with NAT rules."""
    binary = lxc_binary()
    address = guest_ip or instance_ip(name, "lxc")
    if not address:
        return _fail("the container has no address yet")
    protocols = ["tcp", "udp"] if protocol in ("both", "") else [protocol]
    made = []
    for one in protocols:
        device = f"fwd{one}{guest_port}"
        lxc("config", "device", "remove", name, device, timeout=30)
        code, _out, err, _seconds = lxc(
            "config", "device", "add", name, device, "proxy",
            f"listen={one}:0.0.0.0:{int(host_port)}",
            f"connect={one}:{address}:{int(guest_port)}",
            timeout=30,
        )
        if code != 0:
            return _fail(f"{binary} proxy device failed: {err.strip()[:200]}")
        made.append(device)
    _save_forwards(name, guest_port, host_port, protocol, address, backend="proxy",
                   devices=made)
    return {"ok": True, "message": f"{host_port} → {guest_port}",
            "detail": f"proxy device(s): {', '.join(made)}",
            "data": {"host_port": host_port, "guest_port": guest_port,
                     "protocol": protocol, "guest_ip": address}}


def _remove_forward_lxc(name: str, guest_port: int, protocol: str) -> Dict[str, Any]:
    protocols = ["tcp", "udp"] if protocol in ("both", "") else [protocol]
    removed = []
    for one in protocols:
        device = f"fwd{one}{guest_port}"
        code, _out, _err, _seconds = lxc("config", "device", "remove", name, device,
                                         timeout=30)
        if code == 0:
            removed.append(device)
    _forget_forward(name, guest_port)
    return {"ok": True, "message": f"removed {', '.join(removed) or 'nothing'}",
            "detail": "", "data": {"removed": removed}}


# ═════════════════════════════════════════════════════════════════════════════
# KVM backend (libvirt)
# ═════════════════════════════════════════════════════════════════════════════


def virsh(*args: str, timeout: float = 120.0, stdin: str = "") -> Tuple[int, str, str, float]:
    if not shutil.which("virsh"):
        return 127, "", "`virsh` is not installed on this node", 0.0
    return run(["virsh", *args], timeout=timeout, stdin=stdin)


def kvm_list() -> List[Dict[str, Any]]:
    servers = []
    for flag in ("--all",):
        code, out, _err, _seconds = virsh("list", flag, "--name", timeout=30)
        if code != 0:
            continue
        for name in [line.strip() for line in out.splitlines() if line.strip()]:
            state_code, state_out, _e, _s = virsh("domstate", name, timeout=20)
            servers.append({
                "name": name,
                "type": "kvm",
                "state": _normalise_state(state_out if state_code == 0 else "unknown"),
                "ipv4": instance_ip(name, "kvm"),
            })
    return servers


def kvm_create(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Create a VM from a cloud image with a cloud-init seed."""
    name = str(spec["name"])
    image = str(spec.get("image") or "")
    if not image:
        return _fail("no KVM cloud image configured for this OS")
    disk_gb = int(spec.get("disk_gb") or 20)
    ram_mb = int(spec.get("ram_mb") or 2048)
    vcpu = int(spec.get("vcpu") or 2)
    images = Path(os.environ.get("NODE_AGENT_IMAGES", "/var/lib/hosting-bot/images"))
    disks = Path(os.environ.get("NODE_AGENT_DISKS", "/var/lib/hosting-bot/disks"))
    try:
        images.mkdir(parents=True, exist_ok=True)
        disks.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail(f"cannot prepare {disks}: {exc}")

    disk_path = disks / f"{name}.qcow2"
    seed_path = disks / f"{name}-seed.iso"
    steps: List[str] = []

    if not disk_path.exists():
        code, _out, err, _seconds = run(
            ["qemu-img", "create", "-f", "qcow2", "-b", image, "-F", "qcow2",
             str(disk_path), f"{disk_gb}G"], timeout=300)
        if code != 0:
            return _fail(f"qemu-img failed: {err.strip()[:200]}", steps)
        steps.append(f"disk {disk_gb}G")

    user_data = (
        "#cloud-config\n"
        f"hostname: {spec.get('hostname') or name}\n"
        "ssh_pwauth: true\n"
        "disable_root: false\n"
        "users:\n"
        f"  - name: {spec.get('ssh_user') or DEFAULT_USER}\n"
        "    groups: [sudo, wheel]\n"
        "    shell: /bin/bash\n"
        "    lock_passwd: false\n"
        f"    plain_text_passwd: {spec.get('password') or ''}\n"
        "chpasswd:\n"
        "  expire: false\n"
    )
    meta_data = f"instance-id: {name}\nlocal-hostname: {spec.get('hostname') or name}\n"
    try:
        (disks / f"{name}-user-data").write_text(user_data, encoding="utf-8")
        (disks / f"{name}-meta-data").write_text(meta_data, encoding="utf-8")
    except OSError as exc:
        return _fail(f"cannot write cloud-init files: {exc}", steps)
    code, _out, err, _seconds = run(
        ["cloud-localds", str(seed_path), str(disks / f"{name}-user-data"),
         str(disks / f"{name}-meta-data")], timeout=120)
    if code != 0:
        # cloud-localds is part of cloud-image-utils; fall back to genisoimage.
        code, _out, err, _seconds = run(
            ["genisoimage", "-output", str(seed_path), "-volid", "cidata", "-joliet",
             "-rock", str(disks / f"{name}-user-data"), str(disks / f"{name}-meta-data")],
            timeout=180)
        if code != 0:
            return _fail(f"cannot build the cloud-init seed: {err.strip()[:200]}", steps)
    steps.append("cloud-init seed")

    code, _out, err, _seconds = virsh("dominfo", name, timeout=20)
    if code != 0:
        code, _out, err, _seconds = run([
            "virt-install", "--name", name, "--memory", str(ram_mb),
            "--vcpus", str(vcpu), "--cpu", "host-passthrough",
            "--disk", f"path={disk_path},format=qcow2,bus=virtio",
            "--disk", f"path={seed_path},device=cdrom",
            "--import", "--os-variant", "generic", "--graphics", "none",
            "--serial", "pty", "--console", "pty,target.type=virtio",
            "--network", "network=default,model=virtio",
            "--noautoconsole", "--noreboot",
        ], timeout=1800)
        if code != 0:
            return _fail(f"virt-install failed: {err.strip()[:300]}", steps)
        steps.append("virt-install")
    else:
        virsh("start", name, timeout=300)
        steps.append("started existing domain")

    # libvirt has no key/value config like LXC, so the ownership metadata is kept
    # in one small XML element per domain.
    for tag, value in (("owner", str(spec.get("user_id") or "")),
                       ("plan", str(spec.get("plan") or "")),
                       ("agent", VERSION)):
        if value:
            virsh("metadata", name, f"<hosting:{tag}>{value}</hosting:{tag}>",
                  "--live", "--config", timeout=20)

    address = _wait_for_address(name, kind="kvm", timeout=240)
    steps.append(f"address {address or 'not assigned yet'}")

    ssh_port = int(spec.get("ssh_port") or 0)
    if ssh_port and address:
        result = _forward_kvm(name, 22, ssh_port, "tcp", address)
        steps.append("ssh DNAT installed" if result["ok"] else
                     f"⚠️ ssh forward failed: {result.get('detail')}")

    return {"ok": True, "message": f"{name} created", "detail": "; ".join(steps),
            "data": {"name": name, "ipv4": address, "ssh_port": ssh_port}}


def _forward_kvm(name: str, guest_port: int, host_port: int, protocol: str,
                 guest_ip: str = "") -> Dict[str, Any]:
    """KVM has no proxy device, so forwards are DNAT rules kept in a file."""
    address = guest_ip or instance_ip(name, "kvm")
    if not address:
        return _fail("the VM has no address yet")
    protocols = ["tcp", "udp"] if protocol in ("both", "") else [protocol]
    rules: List[str] = []
    for one in protocols:
        rules.append(
            f"iptables -t nat -C PREROUTING -p {one} --dport {int(host_port)} "
            f"-j DNAT --to-destination {address}:{int(guest_port)} 2>/dev/null || "
            f"iptables -t nat -A PREROUTING -p {one} --dport {int(host_port)} "
            f"-j DNAT --to-destination {address}:{int(guest_port)}"
        )
        rules.append(
            f"iptables -C FORWARD -p {one} -d {address} --dport {int(guest_port)} "
            f"-j ACCEPT 2>/dev/null || "
            f"iptables -C FORWARD -p {one} -d {address} --dport {int(guest_port)} "
            f"-j ACCEPT"
        )
    script = "set -e\n" + "\n".join(rules) + "\necho NAT_OK\n"
    code, out, err, _seconds = shell(script, timeout=60)
    if code != 0 or "NAT_OK" not in out:
        return _fail(f"could not install the DNAT rules: {(err or out).strip()[:200]}")
    _persist_nat(name, protocols, host_port, guest_port, address)
    _save_forwards(name, guest_port, host_port, protocol, address, backend="nat")
    return {"ok": True, "message": f"{host_port} → {guest_port}",
            "detail": "DNAT rule installed and persisted",
            "data": {"host_port": host_port, "guest_port": guest_port,
                     "protocol": protocol, "guest_ip": address}}


def _persist_nat(name: str, protocols: List[str], host_port: int, guest_port: int,
                 address: str) -> None:
    """Write the rules to a file so a node reboot does not lose them."""
    try:
        NAT_DIR.mkdir(parents=True, exist_ok=True)
        path = NAT_DIR / f"nat-{name}.rules"
        lines = [f"# hosting-bot forwards for {name} ({address})"]
        for one in protocols:
            lines.append(
                f"iptables -t nat -A PREROUTING -p {one} --dport {host_port} "
                f"-j DNAT --to-destination {address}:{guest_port}")
            lines.append(
                f"iptables -A FORWARD -p {one} -d {address} --dport {guest_port} -j ACCEPT")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:
        LOG.warning("could not persist NAT rules for %s: %s", name, exc)


def _remove_forward_kvm(name: str, guest_port: int, protocol: str) -> Dict[str, Any]:
    address = instance_ip(name, "kvm")
    forwards = _load_forwards(name)
    entry = next((item for item in forwards
                  if int(item.get("guest_port", 0)) == int(guest_port)), None)
    host_port = int((entry or {}).get("host_port", 0) or 0)
    protocols = ["tcp", "udp"] if protocol in ("both", "") else [protocol]
    lines = []
    for one in protocols:
        if host_port:
            lines.append(f"iptables -t nat -D PREROUTING -p {one} --dport {host_port} "
                         f"-j DNAT --to-destination {address}:{guest_port} 2>/dev/null || true")
    code, _out, _err, _seconds = shell("set +e\n" + "\n".join(lines) + "\necho DONE",
                                       timeout=60)
    _forget_forward(name, guest_port)
    path = NAT_DIR / f"nat-{name}.rules"
    if path.exists() and not _load_forwards(name):
        with contextlib.suppress(OSError, ValueError):
            path.unlink()
    return {"ok": True, "message": f"removed the forward on {guest_port}",
            "detail": "", "data": {"removed": [guest_port]}}


# ═════════════════════════════════════════════════════════════════════════════
# Forward bookkeeping (shared by both backends)
# ═════════════════════════════════════════════════════════════════════════════


def _forwards_dir() -> Path:
    path = Path(os.environ.get("NODE_AGENT_STATE", "/var/lib/hosting-bot/state"))
    with contextlib.suppress(OSError, ValueError):
        path.mkdir(parents=True, exist_ok=True)
    return path


def _save_forwards(name: str, guest_port: int, host_port: int, protocol: str,
                   guest_ip: str, *, backend: str, devices: Optional[List[str]] = None
                   ) -> None:
    forwards = _load_forwards(name)
    forwards = [item for item in forwards
                if int(item.get("guest_port", 0)) != int(guest_port)]
    forwards.append({
        "guest_port": int(guest_port), "host_port": int(host_port),
        "protocol": protocol, "guest_ip": guest_ip, "backend": backend,
        "devices": list(devices or []), "created_at": int(time.time()),
    })
    _write_forwards(name, forwards)


def _forget_forward(name: str, guest_port: int) -> None:
    forwards = [item for item in _load_forwards(name)
                if int(item.get("guest_port", 0)) != int(guest_port)]
    _write_forwards(name, forwards)


def _load_forwards(name: str) -> List[Dict[str, Any]]:
    path = _forwards_dir() / f"{name}.forwards.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _write_forwards(name: str, forwards: List[Dict[str, Any]]) -> None:
    path = _forwards_dir() / f"{name}.forwards.json"
    try:
        path.write_text(json.dumps(forwards, indent=2), encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:
        LOG.warning("could not save forwards for %s: %s", name, exc)


# ═════════════════════════════════════════════════════════════════════════════
# Instance operations
# ═════════════════════════════════════════════════════════════════════════════


def instance_action(name: str, kind: str, action: str, *, force: bool = False
                    ) -> Dict[str, Any]:
    if kind == "kvm":
        mapping = {"start": ["start"], "stop": ["shutdown"] if not force else ["destroy"],
                   "restart": ["reboot"] if not force else ["destroy", "start"]}
        for step in mapping.get(action, [action]):
            code, _out, err, _seconds = virsh(step, name, timeout=300)
            if code != 0:
                return _fail(f"virsh {step} failed: {err.strip()[:200]}")
        return {"ok": True, "message": f"{name} {action}ed", "detail": "", "data": {}}

    mapping = {"start": ["start"], "stop": ["stop"] if force else ["stop"],
               "restart": ["restart"]}
    arguments = mapping.get(action, [action])
    code, out, err, seconds = lxc(*arguments, name, timeout=300)
    if code != 0:
        return _fail(f"could not {action}: {(err or out).strip()[:200]}")
    if action in ("start", "restart"):
        # A restart drops the proxy devices' connections; the rules themselves are
        # part of the container config, so they come back on their own.
        _reapply_nat(name)
    return {"ok": True, "message": f"{name} {action}ed",
            "detail": f"{seconds:.1f}s", "data": {}}


def _reapply_nat(name: str) -> None:
    """Re-run the persisted DNAT rules after a start/restart or a node reboot."""
    path = NAT_DIR / f"nat-{name}.rules"
    if not path.exists():
        return
    try:
        script = path.read_text(encoding="utf-8")
    except OSError:
        return
    lines = [line for line in script.splitlines()
             if line.strip() and not line.startswith("#")]
    if lines:
        shell("set +e\n" + "\n".join(lines) + "\necho OK", timeout=60)


def restore_all_nat() -> int:
    """Re-apply every persisted rules file (run once at agent start)."""
    if not NAT_DIR.exists():
        return 0
    count = 0
    for path in sorted(NAT_DIR.glob("nat-*.rules")):
        _reapply_nat(path.stem[4:])
        count += 1
    if count:
        LOG.info("re-applied persisted NAT rules for %s server(s)", count)
    return count


def instance_state(name: str, kind: str) -> str:
    if kind == "kvm":
        code, out, _err, _seconds = virsh("domstate", name, timeout=30)
        return _normalise_state(out if code == 0 else "unknown")
    code, out, _err, _seconds = lxc("info", name, timeout=30)
    if code == 0:
        match = re.search(r"^Status:\s*(\S+)", out, re.MULTILINE)
        if match:
            return _normalise_state(match.group(1))
    return "unknown"


def instance_stats(name: str, kind: str) -> Dict[str, Any]:
    state = instance_state(name, kind)
    address = instance_ip(name, kind) if state == "running" else ""
    data: Dict[str, Any] = {
        "name": name, "type": kind, "state": state, "ipv4": address, "ipv6": "",
        "cpu": 0.0, "ram_used_mb": 0.0, "ram_total_mb": 0.0,
        "disk_used_gb": 0.0, "disk_total_gb": 0.0,
        "net_in": 0.0, "net_out": 0.0, "uptime_seconds": 0.0, "processes": 0,
    }
    if state != "running":
        return data
    if kind == "kvm":
        code, out, _err, _seconds = virsh("domstats", name, "--balloon", "--vcpu",
                                          "--block", timeout=30)
        if code == 0:
            data.update(_parse_domstats(out))
        return data
    code, out, _err, _seconds = lxc("info", name, timeout=30)
    if code == 0:
        data.update(_parse_lxc_info(out))
    return data


def _parse_domstats(text: str) -> Dict[str, Any]:
    values: Dict[str, Any] = {}
    for line in text.splitlines():
        key, _, value = line.strip().partition("=")
        if not value:
            continue
        key, value = key.strip(), value.strip()
        if key == "balloon.current":
            values["ram_used_mb"] = round(float(value) / 1024, 1)
        elif key == "balloon.maximum":
            values["ram_total_mb"] = round(float(value) / 1024, 1)
        elif key == "vcpu.current":
            values["vcpu"] = int(float(value))
        elif key.endswith("capacity") and "block" in key:
            values["disk_total_gb"] = round(float(value) / 1024 ** 3, 1)
        elif key.endswith("allocation") and "block" in key:
            values["disk_used_gb"] = round(float(value) / 1024 ** 3, 1)
    total = float(values.get("ram_total_mb") or 0)
    used = float(values.get("ram_used_mb") or 0)
    if total:
        values["ram_percent"] = round(used / total * 100, 1)
    return values


def _parse_lxc_info(text: str) -> Dict[str, Any]:
    values: Dict[str, Any] = {}
    memory = re.search(r"Memory usage:\s*([\d.]+)([KMGT])B\s*of\s*([\d.]+)([KMGT])B\s*\(([\d.]+)%\)",
                       text)
    if memory:
        values["ram_used_mb"] = round(_to_mb(float(memory.group(1)), memory.group(2)), 1)
        values["ram_total_mb"] = round(_to_mb(float(memory.group(3)), memory.group(4)), 1)
    cpu = re.search(r"CPU usage:\s*([\d.]+)", text)
    if cpu:
        values["cpu"] = round(float(cpu.group(1)), 1)
    disk = re.search(r"Disk usage:\s*([\d.]+)([KMGT])B\s*of\s*([\d.]+)([KMGT])B\s*\(([\d.]+)%\)",
                     text)
    if disk:
        values["disk_used_gb"] = round(_to_mb(float(disk.group(1)), disk.group(2)) / 1024, 1)
        values["disk_total_gb"] = round(_to_mb(float(disk.group(3)), disk.group(4)) / 1024, 1)
    network = re.search(r"eth0:\s*inet\s+([\d.]+)", text)
    if network:
        values["ipv4"] = network.group(1)
    return values


def _to_mb(value: float, unit: str) -> float:
    factor = {"K": 1 / 1024, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024}.get(unit, 1.0)
    return value * factor


def instance_exec(name: str, kind: str, command: str, *, user: str = DEFAULT_USER,
                  timeout: float = 120.0) -> Dict[str, Any]:
    if kind == "kvm":
        payload = json.dumps({"execute": "guest-exec", "arguments": {
            "path": "/bin/sh", "arg": ["-c", command],
            "capture-output": True, "input-data": "",
        }})
        code, out, err, seconds = virsh("qemu-agent-command", name, payload, timeout=timeout)
        if code != 0:
            # No guest agent: fall back to the console-less serial path being
            # unavailable, so report honestly instead of pretending.
            return {"ok": False, "code": code, "stdout": "", "stderr": err.strip(),
                    "seconds": round(seconds, 2),
                    "detail": "the QEMU guest agent is not answering inside this VM "
                              "(install qemu-guest-agent)"}
        try:
            pid = json.loads(out)["return"]["pid"]
        except (ValueError, KeyError):
            return {"ok": False, "code": 1, "stdout": out, "stderr": err,
                    "seconds": round(seconds, 2), "detail": "unexpected agent reply"}
        deadline = time.monotonic() + max(5.0, timeout)
        while time.monotonic() < deadline:
            payload = json.dumps({"execute": "guest-exec-status",
                                  "arguments": {"pid": pid}})
            code, out, err, _seconds = virsh("qemu-agent-command", name, payload, timeout=30)
            if code != 0:
                break
            try:
                status = json.loads(out)["return"]
            except (ValueError, KeyError):
                break
            if status.get("exited"):
                stdout = base64.b64decode(status.get("out-data", "")).decode("utf-8", "replace")
                stderr = base64.b64decode(status.get("err-data", "")).decode("utf-8", "replace")
                exit_code = int(status.get("exitcode", 0) or 0)
                return {"ok": exit_code == 0, "code": exit_code, "stdout": stdout,
                        "stderr": stderr, "seconds": round(seconds, 2), "detail": ""}
            time.sleep(1)
        return {"ok": False, "code": 124, "stdout": "", "stderr": "",
                "seconds": round(timeout, 2), "detail": "command timed out"}

    script = f"cd ~ 2>/dev/null || cd /\nexport USER={shlex.quote(user)}\n{command}\n"
    code, out, err, seconds = lxc("exec", name, "--user", "0", "--", "/bin/sh", "-c",
                                  script, timeout=timeout)
    return {"ok": code == 0, "code": code, "stdout": out, "stderr": err,
            "seconds": round(seconds, 2), "detail": "" if code == 0 else "command failed"}


def instance_console(name: str, kind: str, lines: int = 80) -> Dict[str, Any]:
    lines = max(1, min(int(lines or 80), 500))
    if kind == "kvm":
        code, out, err, _seconds = virsh("domstate", name, timeout=20)
        text = f"domain state: {out.strip()}\n"
        journal = Path(f"/var/log/libvirt/qemu/{name}.log")
        if journal.exists():
            try:
                tail = journal.read_text(encoding="utf-8", errors="replace").splitlines()
                text += "\n".join(tail[-lines:])
            except OSError as exc:
                text += f"could not read {journal}: {exc}"
        else:
            text += f"(no qemu log at {journal})"
        return {"ok": True, "message": "console", "detail": "",
                "data": {"stdout": text[-12000:]}}
    code, out, err, _seconds = lxc("info", name, timeout=30)
    text = out if code == 0 else err
    log_code, log_out, log_err, _s = lxc("exec", name, "--", "/bin/sh", "-c",
                                         "dmesg 2>/dev/null | tail -n "
                                         f"{lines} || journalctl -n {lines} --no-pager 2>/dev/null "
                                         "|| tail -n " + str(lines) + " /var/log/syslog 2>/dev/null",
                                         timeout=60)
    if log_code == 0 and log_out.strip():
        text += "\n\n--- guest log ---\n" + log_out
    return {"ok": True, "message": "console", "detail": "",
            "data": {"stdout": text[-12000:]}}


def instance_resize(name: str, kind: str, *, ram_mb: int = 0, vcpu: int = 0,
                    disk_gb: int = 0) -> Dict[str, Any]:
    steps: List[str] = []
    if kind == "kvm":
        if ram_mb:
            code, _o, err, _s = virsh("setmaxmem", name, f"{int(ram_mb)}M", "--config",
                                      timeout=60)
            if code == 0:
                virsh("setmem", name, f"{int(ram_mb)}M", "--config", timeout=60)
                steps.append(f"memory {ram_mb}MB (needs a restart)")
            else:
                steps.append(f"⚠️ memory: {err.strip()[:120]}")
        if vcpu:
            code, _o, err, _s = virsh("setvcpus", name, str(int(vcpu)), "--config",
                                      "--maximum", timeout=60)
            if code == 0:
                virsh("setvcpus", name, str(int(vcpu)), "--config", timeout=60)
                steps.append(f"vCPU {vcpu} (needs a restart)")
            else:
                steps.append(f"⚠️ vCPU: {err.strip()[:120]}")
        if disk_gb:
            steps.append("disk growth needs `qemu-img resize` while the VM is off")
        return {"ok": True, "message": "; ".join(steps) or "nothing to change",
                "detail": "", "data": {"restart_required": True}}

    if ram_mb:
        lxc("config", "set", name, "limits.memory", f"{int(ram_mb)}MB", timeout=30)
        steps.append(f"memory {ram_mb}MB")
    if vcpu:
        lxc("config", "set", name, "limits.cpu", str(int(vcpu)), timeout=30)
        steps.append(f"vCPU {vcpu}")
    if disk_gb:
        code, _o, err, _s = lxc("config", "device", "override", name, "root", "size",
                                f"{int(disk_gb)}GB", timeout=60)
        if code != 0:
            lxc("config", "set", name, "limits.disk", f"{int(disk_gb)}GB", timeout=30)
        steps.append(f"disk {disk_gb}GB")
    return {"ok": True, "message": "; ".join(steps) or "nothing to change",
            "detail": "", "data": {}}


def instance_snapshot(name: str, kind: str, label: str) -> Dict[str, Any]:
    label = re.sub(r"[^A-Za-z0-9._-]", "-", str(label or "snap"))[:48] or "snap"
    if kind == "kvm":
        code, _out, err, _seconds = virsh("snapshot-create-as", name, label,
                                          "--disk-only", "--atomic", timeout=1800)
        if code != 0:
            return _fail(f"virsh snapshot failed: {err.strip()[:200]}")
        return {"ok": True, "message": f"snapshot {label} created", "detail": "",
                "data": {"label": label}}
    code, _out, err, _seconds = lxc("snapshot", "create", name, label, timeout=1800) \
        if lxc_binary() == "incus" else lxc("snapshot", name, label, timeout=1800)
    if code != 0:
        return _fail(f"snapshot failed: {err.strip()[:200]}")
    return {"ok": True, "message": f"snapshot {label} created", "detail": "",
            "data": {"label": label}}


def instance_backups(name: str, kind: str) -> List[str]:
    if kind == "kvm":
        code, out, _err, _seconds = virsh("snapshot-list", name, "--name", timeout=60)
        return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
    code, out, _err, _seconds = lxc("info", name, timeout=30)
    if code != 0:
        return []
    section = out.split("Snapshots:")[-1] if "Snapshots:" in out else ""
    return [line.split()[0].lstrip("|-+ ") for line in section.splitlines()
            if line.strip().startswith(("|", "-", "+")) and line.split()]


def instance_restore(name: str, kind: str, label: str) -> Dict[str, Any]:
    if kind == "kvm":
        code, _out, err, _seconds = virsh("snapshot-revert", name, label, timeout=1800)
    elif lxc_binary() == "incus":
        code, _out, err, _seconds = lxc("snapshot", "restore", name, label, timeout=1800)
    else:
        code, _out, err, _seconds = lxc("restore", name, label, timeout=1800)
    if code != 0:
        return _fail(f"restore failed: {err.strip()[:200]}")
    return {"ok": True, "message": f"restored {label}", "detail": "", "data": {}}


def instance_destroy(name: str, kind: str) -> Dict[str, Any]:
    if kind == "kvm":
        virsh("destroy", name, timeout=300)
        code, _out, err, _seconds = virsh("undefine", name, "--remove-all-storage",
                                          "--nvram", timeout=600)
        if code != 0:
            code, _out, err, _seconds = virsh("undefine", name, "--remove-all-storage",
                                              timeout=600)
        if code != 0:
            return _fail(f"virsh undefine failed: {err.strip()[:200]}")
    else:
        code, _out, err, _seconds = lxc("delete", name, "--force", timeout=600)
        if code != 0:
            return _fail(f"could not delete: {err.strip()[:200]}")
    for path in (_forwards_dir() / f"{name}.forwards.json", NAT_DIR / f"nat-{name}.rules"):
        with contextlib.suppress(OSError, ValueError):
            path.unlink()
    return {"ok": True, "message": f"{name} destroyed", "detail": "", "data": {}}


def all_servers() -> List[Dict[str, Any]]:
    servers = lxc_list()
    known = {item["name"] for item in servers}
    for entry in kvm_list():
        if entry["name"] not in known:
            servers.append(entry)
    return servers


# ═════════════════════════════════════════════════════════════════════════════
# HTTP layer
# ═════════════════════════════════════════════════════════════════════════════


class AgentState:
    """Shared, thread-safe agent configuration."""

    def __init__(self, key: str, name: str) -> None:
        self.key = key
        self.name = name
        self.started = time.time()
        self.requests = 0
        self.rejected = 0
        self.lock = threading.Lock()


STATE: Optional[AgentState] = None


class Handler(BaseHTTPRequestHandler):
    """One POST endpoint per driver call, plus a GET health probe."""

    server_version = f"hosting-node-agent/{VERSION}"
    protocol_version = "HTTP/1.1"

    # ── plumbing ─────────────────────────────────────────────────────────────
    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.debug("%s %s", self.address_string(), fmt % args)

    def _send(self, payload: Dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(body)

    def _authorised(self) -> bool:
        assert STATE is not None
        supplied = self.headers.get("X-Node-Key", "")
        if hmac.compare_digest(supplied, STATE.key):
            return True
        STATE.rejected += 1
        LOG.warning("rejected a request from %s (bad or missing node key)",
                    self.address_string())
        return False

    def _payload(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 256 * 1024:
            return {}
        try:
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    # ── routes ───────────────────────────────────────────────────────────────
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path in ("/healthz", "/api/ping"):
            self._send(_ping_payload())
            return
        if path == "/":
            self._send({"ok": True, "service": "hosting-node-agent", "version": VERSION,
                        "node": STATE.name if STATE else "",
                        "note": "POST to /api/* with an X-Node-Key header"})
            return
        self._send({"ok": False, "detail": "unknown path"}, status=404)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        assert STATE is not None
        STATE.requests += 1
        if not self._authorised():
            self._send({"ok": False, "message": "forbidden",
                        "detail": "the node key is missing or wrong"}, status=403)
            return
        path = self.path.split("?")[0].rstrip("/")
        data = self._payload()
        started = time.monotonic()
        try:
            payload = dispatch(path, data)
        except Exception as exc:  # noqa: BLE001 - never kill the agent thread
            LOG.exception("handler %s crashed", path)
            payload = {"ok": False, "message": "agent error", "detail": f"{type(exc).__name__}: {exc}"}
        payload.setdefault("ok", True)
        payload["seconds"] = round(time.monotonic() - started, 3)
        status = int(payload.pop("status", 0) or (200 if payload.get("ok") else 500))
        self._send(payload, status=status)


def _ping_payload() -> Dict[str, Any]:
    state = STATE
    return {
        "ok": True, "message": "pong", "detail": "",
        "data": {
            "node": state.name if state else socket.gethostname(),
            "agent_version": VERSION,
            "uptime_seconds": round(time.time() - state.started, 1) if state else 0.0,
            "requests": state.requests if state else 0,
            "rejected": state.rejected if state else 0,
            "hostname": socket.gethostname(),
            "lxc": lxc_binary(), "kvm": bool(shutil.which("virsh")),
            "tailscale_ip": tailscale_ip(),
            # Carrying the load here means one round trip feeds both the health
            # check and the node's CPU/RAM/disk numbers.
            "stats": host_stats(),
        },
    }


def _name_and_kind(data: Dict[str, Any]) -> Tuple[str, str]:
    name = str(data.get("name") or "")
    kind = str(data.get("type") or "lxc").lower()
    return name, ("kvm" if kind in ("kvm", "vm", "qemu") else "lxc")


def dispatch(path: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """Route one API path to its implementation."""
    if path in ("/api/ping", "/ping"):
        return _ping_payload()

    if path in ("/api/stats", "/api/host_stats", "/stats"):
        return {"ok": True, "message": "host stats", "detail": "", "data": host_stats()}

    if path in ("/api/list", "/api/servers", "/list"):
        return {"ok": True, "message": "listed", "detail": "",
                "data": {"servers": all_servers()}}

    if path in ("/api/localip", "/api/local-ip", "/localip"):
        address = tailscale_ip()
        addresses = _interface_addresses()
        # Not being on a tailnet is a fact the bot can act on, not an agent
        # failure: report the best address available and say which kind it is, so
        # an operator who forgot `tailscale up` sees it in the panel instead of
        # getting a blank "node unreachable".
        fallback = next((item for item in addresses
                         if not item.startswith(("127.", "169.254.", "::1"))), "")
        if address:
            detail = ""
        elif fallback:
            detail = f"this node is not on a tailnet — reporting its LAN address {fallback}"
        else:
            detail = "this node has no usable address (no tailnet, no LAN interface)"
        return {"ok": True, "message": "node address", "detail": detail,
                "data": {"ip": address or fallback, "tailscale": bool(address),
                         "tailscale_ip": address, "hostname": socket.gethostname(),
                         "addresses": addresses}}

    if path in ("/api/create", "/api/rebuild", "/create"):
        return api_create(data)

    name, kind = _name_and_kind(data)
    if not valid_name(name):
        # The bot sent something unusable — that is a 400, not a node fault.
        return _fail(f"{name!r} is not a valid instance name", status=400)

    if path in ("/api/destroy", "/api/delete"):
        return instance_destroy(name, kind)
    if path in ("/api/start", "/api/stop", "/api/restart"):
        action = path.rsplit("/", 1)[-1]
        return instance_action(name, kind, action, force=bool(data.get("force")))
    if path == "/api/state":
        return {"ok": True, "message": "state", "detail": "",
                "data": {"state": instance_state(name, kind)}}
    if path in ("/api/stats/server", "/api/server_stats"):
        return {"ok": True, "message": "stats", "detail": "",
                "data": instance_stats(name, kind)}
    if path in ("/api/exec", "/api/execute"):
        command = str(data.get("command") or "")
        if not command.strip():
            return _fail("no command given")
        result = instance_exec(name, kind, command,
                               user=str(data.get("user") or DEFAULT_USER),
                               timeout=float(data.get("timeout") or 120))
        return {"ok": result["ok"], "message": "executed", "detail": result.get("detail", ""),
                "code": result["code"], "stdout": result["stdout"],
                "stderr": result["stderr"], "seconds": result["seconds"],
                "data": {"code": result["code"]}}
    if path == "/api/console":
        return instance_console(name, kind, int(data.get("lines") or 80))
    if path == "/api/ip":
        address = instance_ip(name, kind)
        return {"ok": bool(address), "message": "address",
                "detail": "" if address else "no address assigned yet",
                "data": {"ip": address, "node_ip": tailscale_ip(),
                         "node_local_ip": tailscale_ip() or socket.gethostbyname(
                             socket.gethostname())}}
    if path == "/api/password":
        return api_password(name, kind, data)
    if path == "/api/ssh-key":
        return api_ssh_key(name, kind, data)
    if path == "/api/forward":
        return api_forward(name, kind, data)
    if path == "/api/forward/remove":
        if kind == "kvm":
            return _remove_forward_kvm(name, int(data.get("guest_port") or 0),
                                       str(data.get("protocol") or "both"))
        return _remove_forward_lxc(name, int(data.get("guest_port") or 0),
                                   str(data.get("protocol") or "both"))
    if path == "/api/forward/list":
        return {"ok": True, "message": "forwards", "detail": "",
                "data": {"forwards": _load_forwards(name)}}
    if path == "/api/snapshot":
        return instance_snapshot(name, kind, str(data.get("label") or "snap"))
    if path == "/api/backups":
        return {"ok": True, "message": "snapshots", "detail": "",
                "data": {"backups": instance_backups(name, kind)}}
    if path == "/api/restore":
        return instance_restore(name, kind, str(data.get("label") or ""))
    if path == "/api/resize":
        return instance_resize(name, kind, ram_mb=int(data.get("ram_mb") or 0),
                               vcpu=int(data.get("vcpu") or 0),
                               disk_gb=int(data.get("disk_gb") or 0))
    if path == "/api/processes":
        result = instance_exec(name, kind, "ps -eo pid,ppid,user,pcpu,pmem,comm "
                                            "--sort=-pcpu | head -n 25", timeout=30)
        return {"ok": result["ok"], "message": "processes", "detail": result["detail"],
                "stdout": result["stdout"], "data": {}}
    if path == "/api/logs":
        return instance_console(name, kind, int(data.get("lines") or 40))
    if path == "/api/network":
        result = instance_exec(name, kind,
                               "ip -brief addr; echo '--- routes ---'; ip route; "
                               "echo '--- dns ---'; head -n 5 /etc/resolv.conf", timeout=30)
        return {"ok": result["ok"], "message": "network", "detail": result["detail"],
                "stdout": result["stdout"], "data": {}}
    if path == "/api/suspend":
        if kind == "kvm":
            virsh("suspend", name, timeout=60)
            return {"ok": True, "message": f"{name} suspended", "detail": "", "data": {}}
        code, _out, err, _seconds = lxc("stop", name, "--stateful", timeout=120)
        if code != 0:
            return instance_action(name, kind, "stop")
        return {"ok": True, "message": f"{name} frozen", "detail": err.strip()[:120],
                "data": {}}

    # 404 tells the operator their agent is older than the bot (or the bot asked
    # for something this agent does not do) rather than "the node is broken".
    return _fail(f"unknown path {path!r}", status=404)


# ── the few endpoints that need more than one field ──────────────────────────


def api_create(data: Dict[str, Any]) -> Dict[str, Any]:
    name = str(data.get("name") or "")
    if not valid_name(name):
        return _fail(f"{name!r} is not a valid instance name "
                     f"(lowercase letters, digits, dot, dash, underscore)")
    kind = str(data.get("type") or "lxc").lower()
    kind = "kvm" if kind in ("kvm", "vm", "qemu") else "lxc"
    spec = {
        "name": name, "type": kind,
        "user_id": str(data.get("user_id") or ""),
        "os": str(data.get("os") or ""),
        "image": str(data.get("image") or _image_for(str(data.get("os") or ""), kind)),
        "ram_mb": int(data.get("ram_mb") or 1024),
        "vcpu": int(data.get("vcpu") or 1),
        "disk_gb": int(data.get("disk_gb") or 15),
        "ssh_port": int(data.get("ssh_port") or 0),
        "ssh_user": str(data.get("ssh_user") or DEFAULT_USER),
        "password": str(data.get("password") or ""),
        "hostname": str(data.get("hostname") or name),
        "plan": str(data.get("plan") or ""),
    }
    if spec["ram_mb"] < 128 or spec["ram_mb"] > 524288:
        return _fail(f"RAM {spec['ram_mb']}MB is outside 128MB–512GB")
    if spec["vcpu"] < 1 or spec["vcpu"] > 256:
        return _fail(f"vCPU {spec['vcpu']} is outside 1–256")
    LOG.info("creating %s (%s) %sMB/%svCPU/%sGB", name, kind, spec["ram_mb"],
             spec["vcpu"], spec["disk_gb"])
    result = kvm_create(spec) if kind == "kvm" else lxc_create(spec)
    if result.get("ok"):
        result.setdefault("data", {})["type"] = kind
    return result


_OS_IMAGES = {
    "debian:12": ("images:debian/12/cloud", "debian12"),
    "debian:11": ("images:debian/11/cloud", "debian11"),
    "ubuntu:24.04": ("ubuntu:24.04", "ubuntu24.04"),
    "ubuntu:22.04": ("ubuntu:22.04", "ubuntu22.04"),
    "almalinux:9": ("images:almalinux/9/cloud", "almalinux9"),
    "rockylinux:9": ("images:rockylinux/9/cloud", "rocky9"),
    "fedora:40": ("images:fedora/40/cloud", "fedora40"),
    "alpine:3.20": ("images:alpine/3.20/cloud", "alpine320"),
    "archlinux": ("images:archlinux/current/cloud", "archlinux"),
    "opensuse": ("images:opensuse/tumbleweed/cloud", "opensuse-tumbleweed"),
}


def _image_for(os_key: str, kind: str) -> str:
    """Map an OS key to the image this node should use."""
    entry = _OS_IMAGES.get(os_key.lower())
    if entry is None:
        default = _OS_IMAGES["debian:12"]
        entry = default
    return entry[1] if kind == "kvm" else entry[0]


def api_password(name: str, kind: str, data: Dict[str, Any]) -> Dict[str, Any]:
    password = str(data.get("password") or "")
    user = str(data.get("user") or DEFAULT_USER)
    if len(password) < 8:
        return _fail("the password is too short (8 characters minimum)")
    if kind == "lxc":
        ok = _set_password_lxc(name, user, password)
        return ({"ok": True, "message": "password rotated", "detail": "", "data": {}}
                if ok else _fail("could not set the password inside the container"))
    result = instance_exec(name, kind,
                           f"echo {shlex.quote(user + ':' + password)} | chpasswd && "
                           f"echo PASSWORD_OK", user="root", timeout=60)
    if result["ok"] and "PASSWORD_OK" in result["stdout"]:
        return {"ok": True, "message": "password rotated", "detail": "", "data": {}}
    return _fail(result["stderr"] or "the guest agent did not accept the new password")


def api_ssh_key(name: str, kind: str, data: Dict[str, Any]) -> Dict[str, Any]:
    key = str(data.get("key") or "").strip()
    user = str(data.get("user") or DEFAULT_USER)
    if not key or not key.split()[0].startswith(("ssh-", "ecdsa-", "sk-")):
        return _fail("that does not look like an SSH *public* key "
                     "(it should start with ssh-ed25519, ssh-rsa, ecdsa-…)")
    if len(key) > 8000:
        return _fail("the key is too long")
    quoted = shlex.quote(key)
    script = (
        f"set -e\n"
        f"HOME_DIR=$(getent passwd {shlex.quote(user)} | cut -d: -f6)\n"
        f"mkdir -p \"$HOME_DIR/.ssh\" && chmod 700 \"$HOME_DIR/.ssh\"\n"
        f"touch \"$HOME_DIR/.ssh/authorized_keys\" && chmod 600 \"$HOME_DIR/.ssh/authorized_keys\"\n"
        f"grep -qxF {quoted} \"$HOME_DIR/.ssh/authorized_keys\" || "
        f"echo {quoted} >> \"$HOME_DIR/.ssh/authorized_keys\"\n"
        f"chown -R {shlex.quote(user)} \"$HOME_DIR/.ssh\" 2>/dev/null || true\n"
        f"echo KEY_OK\n"
    )
    if kind == "lxc":
        code, out, err, _seconds = lxc("exec", name, "--", "/bin/sh", "-c", script,
                                       timeout=90)
    else:
        result = instance_exec(name, kind, script, user="root", timeout=90)
        code, out, err = result["code"], result["stdout"], result["stderr"]
    if code == 0 and "KEY_OK" in out:
        return {"ok": True, "message": "SSH key installed",
                "detail": f"{key.split()[0]} …{key[-12:]}", "data": {}}
    return _fail((err or out).strip()[:200] or "could not install the key")


def api_forward(name: str, kind: str, data: Dict[str, Any]) -> Dict[str, Any]:
    guest_port = int(data.get("guest_port") or 0)
    host_port = int(data.get("host_port") or 0)
    protocol = str(data.get("protocol") or "both").lower()
    guest_ip = str(data.get("guest_ip") or "")
    if not 1 <= guest_port <= 65535:
        return _fail(f"guest port {guest_port} is out of range")
    if not 1 <= host_port <= 65535:
        return _fail(f"host port {host_port} is out of range")
    if protocol not in ("tcp", "udp", "both"):
        return _fail(f"protocol {protocol!r} must be tcp, udp or both")
    if host_port < 1024:
        return _fail("host ports below 1024 are reserved for the node itself")
    if kind == "kvm":
        return _forward_kvm(name, guest_port, host_port, protocol, guest_ip)
    return _forward_lxc(name, guest_port, host_port, protocol, guest_ip)


# ═════════════════════════════════════════════════════════════════════════════
# Entry point
# ═════════════════════════════════════════════════════════════════════════════


def bind_address(explicit: str) -> str:
    """Where to listen: the Tailscale address unless the operator says otherwise."""
    if explicit:
        return explicit
    address = tailscale_ip()
    if address:
        return address
    LOG.warning("no Tailscale address found — falling back to 127.0.0.1 "
                "(the bot will not be able to reach this agent)")
    return "127.0.0.1"


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="node_agent.py",
        description="Hosting node agent: gives the bot an API on this machine.",
    )
    parser.add_argument("--host", default="",
                        help="Bind address (default: this node's Tailscale IP)")
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("NODE_AGENT_PORT", DEFAULT_PORT)),
                        help=f"Port to listen on (default {DEFAULT_PORT})")
    parser.add_argument("--name", default=os.environ.get("NODE_NAME", socket.gethostname()),
                        help="Node name reported to the bot")
    parser.add_argument("--key", default=os.environ.get("NODE_AGENT_KEY", ""),
                        help="Shared secret (default: $NODE_AGENT_KEY)")
    parser.add_argument("--print-key", action="store_true",
                        help="Generate a strong node key, print it, and exit")
    parser.add_argument("--print-systemd", action="store_true",
                        help="Print a systemd unit for this agent and exit")
    parser.add_argument("--allow-public", action="store_true",
                        help="Permit binding to 0.0.0.0 without a warning exit")
    parser.add_argument("--debug", action="store_true", help="Verbose logging")
    return parser.parse_args(list(argv) if argv is not None else None)


def generate_key() -> str:
    import secrets

    return secrets.token_hex(32)


SYSTEMD_UNIT = """[Unit]
Description=Hosting node agent ({name})
Documentation=https://github.com/GAMERADITYA764/vps-bot
After=network-online.target tailscale.service lxd.service libvirtd.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 {path} --host {host} --port {port} --name {name}
Environment=NODE_AGENT_KEY={key}
Restart=always
RestartSec=5
# The agent must run as root to manage containers and VMs.
User=root
NoNewPrivileges=false
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    global STATE
    args = parse_args(argv)

    if args.print_key:
        print(generate_key())
        return 0

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s", datefmt="%H:%M:%S",
        stream=sys.stdout,
    )

    host = bind_address(args.host)
    if args.print_systemd:
        print(SYSTEMD_UNIT.format(name=args.name, path=Path(__file__).resolve(),
                                  host=host, port=args.port,
                                  key=args.key or "<put the node key here>"))
        return 0

    if not args.key:
        print("⛔ No node key. Set NODE_AGENT_KEY or pass --key.\n"
              "   Generate one with:  ./node_agent.py --print-key", file=sys.stderr)
        return 2
    if len(args.key) < 16:
        print("⛔ That node key is too short (16 characters minimum).", file=sys.stderr)
        return 2

    if host in ("0.0.0.0", "::") and not args.allow_public:
        print("⛔ Refusing to bind to every interface: that exposes this API beyond the\n"
           "   tailnet. Bind to the Tailscale IP instead, or pass --allow-public if you\n"
           "   really mean it (and put a firewall in front).", file=sys.stderr)
        return 2

    if os.geteuid() != 0:
        LOG.warning("not running as root — container and VM management will fail")

    STATE = AgentState(args.key, args.name)
    restored = restore_all_nat()

    LOG.info("─" * 58)
    LOG.info(" hosting node agent v%s", VERSION)
    LOG.info(" node      %s (%s)", args.name, socket.gethostname())
    LOG.info(" listening http://%s:%s", host, args.port)
    LOG.info(" tailscale %s", tailscale_ip() or "not detected")
    LOG.info(" lxc       %s", lxc_binary() or "not installed")
    LOG.info(" kvm       %s", "virsh available" if shutil.which("virsh") else "not installed")
    LOG.info(" nat       %s persisted rule set(s) re-applied", restored)
    LOG.info("─" * 58)
    LOG.info("put this in the bot's .env:")
    LOG.info("  NODES=…,%s:%s:%s:agent:default:lxc+kvm:0", args.name, host, args.port)
    LOG.info("  NODE_%s_API_KEY=%s", args.name.upper().replace("-", "_"), "•" * 12)

    server = ThreadingHTTPServer((host, int(args.port)), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        LOG.info("stopping")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
