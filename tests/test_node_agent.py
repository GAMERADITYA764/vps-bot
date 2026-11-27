"""
Node agent over HTTP
====================

The agent in ``agent/node_agent.py`` is what runs on a node when the operator
chooses ``driver=agent``.  These tests start the real script on loopback and
speak the same HTTP the bot's :class:`~app.drivers.AgentDriver` speaks, so a
change to either side that breaks the contract fails here rather than in
production.

The sandbox has no LXC, no KVM and no Tailscale, so the interesting assertions
are about authentication, payload shape and honest failure — not about actually
building a server.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
AGENT = ROOT / "agent" / "node_agent.py"
KEY = "test-node-key-0123456789abcdef"

pytestmark = pytest.mark.integration


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def call(url: str, payload: Optional[Dict[str, Any]] = None, *, key: Optional[str] = KEY,
         method: str = "POST", timeout: float = 20.0) -> Tuple[int, Dict[str, Any]]:
    """One HTTP call, returning ``(status, body)`` without raising on 4xx/5xx."""
    body = json.dumps(payload if payload is not None else {}).encode()
    request = urllib.request.Request(url, data=body, method=method)
    request.add_header("Content-Type", "application/json")
    if key:
        request.add_header("X-Node-Key", key)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode()
            return response.status, json.loads(raw or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw or "{}")
        except ValueError:
            return exc.code, {"raw": raw}


class Agent:
    def __init__(self, base: str, process: subprocess.Popen) -> None:
        self.base = base
        self.process = process

    def url(self, path: str) -> str:
        return f"{self.base}{path}"

    def post(self, path: str, payload: Optional[Dict[str, Any]] = None,
             *, key: Optional[str] = KEY) -> Tuple[int, Dict[str, Any]]:
        return call(self.url(path), payload, key=key)

    def get(self, path: str, *, key: Optional[str] = KEY) -> Tuple[int, Dict[str, Any]]:
        return call(self.url(path), None, key=key, method="GET")


@pytest.fixture(scope="module")
def agent(tmp_path_factory) -> Agent:
    """Start the agent on loopback for the whole module, then stop it."""
    if not AGENT.exists():                                    # pragma: no cover
        pytest.skip("agent/node_agent.py is missing")
    port = free_port()
    state = tmp_path_factory.mktemp("agent-state")
    environment = dict(os.environ)
    environment.update({
        "NODE_AGENT_KEY": KEY,
        "NODE_AGENT_STATE": str(state),
        "PYTHONUNBUFFERED": "1",
    })
    process = subprocess.Popen(
        [sys.executable, str(AGENT), "--host", "127.0.0.1", "--port", str(port),
         "--name", "testnode"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if process.poll() is not None:                          # pragma: no cover
            output = process.stdout.read() if process.stdout else ""
            pytest.fail(f"the agent exited during startup:\n{output}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.2)
    else:                                                       # pragma: no cover
        process.terminate()
        pytest.fail("the agent did not open its port in time")

    yield Agent(base, process)

    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:                           # pragma: no cover
        process.kill()


# ── liveness & authentication ─────────────────────────────────────────────────


def test_healthz_answers_without_a_key(agent):
    status, body = agent.get("/healthz", key=None)
    assert status == 200
    assert body.get("ok") is True


def test_a_call_without_the_key_is_refused(agent):
    status, body = agent.post("/api/ping", {}, key=None)
    assert status == 403
    assert body.get("ok") is False


def test_a_wrong_key_is_refused(agent):
    status, _ = agent.post("/api/ping", {}, key="not-the-key")
    assert status == 403


def test_the_key_may_come_from_the_environment(agent):
    # The fixture passes NODE_AGENT_KEY rather than --key, which is how systemd
    # units are expected to carry the secret.
    status, body = agent.post("/api/ping", {})
    assert status == 200
    assert body.get("ok") is True


# ── the payload contract AgentDriver depends on ───────────────────────────────


def test_ping_reports_ok_message_detail_and_data(agent):
    status, body = agent.post("/api/ping", {})
    assert status == 200
    assert body["ok"] is True
    assert body["message"] == "pong"
    assert "data" in body and "detail" in body
    assert isinstance(body.get("seconds"), (int, float))


def test_ping_carries_host_statistics_in_one_round_trip(agent):
    _, body = agent.post("/api/ping", {})
    stats = body["data"]["stats"]
    for metric in ("cpu", "ram", "disk"):
        assert metric in stats
        assert 0.0 <= float(stats[metric]) <= 100.0


def test_stats_reports_the_host(agent):
    status, body = agent.post("/api/stats", {})
    assert status == 200
    data = body["data"]
    assert data["ram_total_mb"] > 0
    assert data["disk_total_gb"] > 0
    assert data["uptime"] >= 0
    assert data["cores"] >= 1
    assert isinstance(data["addresses"], list)


def test_list_returns_a_servers_array_even_with_no_virtualisation(agent):
    status, body = agent.post("/api/list", {})
    assert status == 200
    assert body["ok"] is True
    assert isinstance(body["data"]["servers"], list)


def test_localip_answers_even_off_a_tailnet(agent):
    # The sandbox has no Tailscale.  The agent must still answer honestly with
    # whatever address it has, so the bot can show it instead of "unreachable".
    status, body = agent.post("/api/localip", {})
    assert status == 200
    assert body["ok"] is True
    assert body["data"]["tailscale"] is False
    assert isinstance(body["data"]["addresses"], list)
    assert "tailnet" in body["detail"]


def test_an_unknown_route_is_a_404_not_a_crash(agent):
    # A well-formed payload, so this is about the path and not the arguments:
    # 404 tells an operator their agent predates the bot's request.
    status, body = agent.post("/api/launch-the-missiles", {"name": "ghost", "type": "lxc"})
    assert status == 404
    assert body.get("ok") is False
    assert "unknown path" in body.get("error", "")


def test_a_bad_payload_is_a_400_with_a_reason(agent):
    # AgentDriver.call() reads data["error"] on a non-200, so a failure without
    # one would show up in Discord as a blank panel.
    status, body = agent.post("/api/state", {"name": "not a valid name!", "type": "lxc"})
    assert status == 400
    assert body.get("ok") is False
    assert body.get("error")
    assert "valid instance name" in body["error"]


def test_a_missing_instance_reports_unknown_state(agent):
    status, body = agent.post("/api/state", {"name": "does-not-exist", "type": "lxc"})
    assert status == 200
    assert body["data"]["state"] == "unknown", "no virtualisation here, so no guessing"


# ── operator helpers ──────────────────────────────────────────────────────────


def test_print_key_generates_a_usable_secret():
    done = subprocess.run([sys.executable, str(AGENT), "--print-key"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0
    key = done.stdout.strip().splitlines()[-1].strip()
    assert re.fullmatch(r"[0-9a-f]{64}", key), key


def test_print_systemd_produces_a_unit_file(tmp_path):
    environment = dict(os.environ, NODE_AGENT_KEY=KEY, NODE_AGENT_STATE=str(tmp_path))
    done = subprocess.run([sys.executable, str(AGENT), "--print-systemd"],
                          capture_output=True, text=True, timeout=60, env=environment)
    assert done.returncode == 0
    unit = done.stdout
    assert "[Unit]" in unit and "[Service]" in unit and "[Install]" in unit
    assert "ExecStart=" in unit
    assert "node_agent.py" in unit
    assert "WantedBy=multi-user.target" in unit


def test_binding_a_public_address_needs_an_explicit_opt_in(tmp_path):
    environment = dict(os.environ, NODE_AGENT_KEY=KEY, NODE_AGENT_STATE=str(tmp_path))
    done = subprocess.run(
        [sys.executable, str(AGENT), "--host", "0.0.0.0", "--port", str(free_port())],
        capture_output=True, text=True, timeout=60, env=environment)
    assert done.returncode != 0
    assert "--allow-public" in (done.stderr + done.stdout)
