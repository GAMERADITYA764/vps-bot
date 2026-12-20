"""
Cluster manager
===============

Placement is the decision that keeps a hosting business honest: a server must
land on a node that is online, offers the requested virtualisation type, belongs
to the plan's group and still has capacity.  These tests pin that down against
the simulated ``mock`` driver.
"""

from __future__ import annotations

import pytest

from app import util
from app.cluster import ClusterManager, Load, NodeStatus
from app.models import Virtualisation


@pytest.fixture
async def cluster(free_services) -> ClusterManager:
    manager = free_services.cluster
    await manager.check_all(notify=False)
    return manager


# ── registry ──────────────────────────────────────────────────────────────────


async def test_both_nodes_are_registered(cluster):
    assert len(cluster) == 2
    assert "node1" in cluster and "node2" in cluster
    assert cluster.get("node1").spec.driver == "mock"
    assert cluster.get("missing") is None


async def test_nodes_come_online_after_a_health_pass(cluster):
    assert cluster.online_count == 2
    assert cluster.offline_nodes == []
    for node in cluster.nodes:
        assert node.status is NodeStatus.ONLINE
        assert node.online and node.usable
        assert node.checked_at is not None


async def test_tailscale_coverage_counts_only_tailnet_nodes(cluster):
    # node1 is 100.64.0.11, node2 is *.ts.net — both are tailnet addresses.
    assert cluster.tailscale_coverage == pytest.approx(100.0)


async def test_transport_label_mentions_tailscale(cluster):
    assert "tailscale" in cluster.get("node1").transport.lower()


# ── load ──────────────────────────────────────────────────────────────────────


async def test_simulated_load_stays_within_sane_bounds(cluster):
    for node in cluster.nodes:
        assert 0.0 <= node.load.cpu <= 100.0
        assert 0.0 <= node.load.ram <= 100.0
        assert 0.0 <= node.load.disk <= 100.0
        assert node.latency_ms >= 0.0


async def test_average_load_and_extremes(cluster):
    average = cluster.average_load()
    assert 0.0 <= average <= 100.0
    assert cluster.busiest() in cluster.nodes
    assert cluster.slowest() in cluster.nodes


def test_load_round_trips_through_json_text():
    original = Load(cpu=12.5, ram=40.0, disk=8.0, ram_total_mb=8192, ram_used_mb=3276)
    restored = Load.from_dict(util.json_dumps(original.as_dict()))
    assert restored.cpu == pytest.approx(12.5)
    assert restored.ram_total_mb == 8192
    assert restored.free_ram_mb == 8192 - 3276


def test_load_from_dict_tolerates_junk():
    assert Load.from_dict("{not json").cpu == 0.0
    assert Load.from_dict(None).cpu == 0.0


# ── placement ─────────────────────────────────────────────────────────────────


async def test_lxc_can_land_on_either_node(cluster):
    placement = cluster.place(Virtualisation.LXC)
    assert placement.ok
    assert placement.node.name in ("node1", "node2")
    assert placement.reason


async def test_kvm_only_lands_on_a_kvm_node(cluster):
    # node2 offers LXC only, so every KVM placement must go to node1.
    for _ in range(5):
        placement = cluster.place(Virtualisation.KVM)
        assert placement.ok
        assert placement.node.name == "node1"


async def test_prefer_is_honoured_when_the_node_is_usable(cluster):
    placement = cluster.place(Virtualisation.LXC, prefer="node2")
    assert placement.node.name == "node2"


async def test_prefer_falls_back_when_the_node_cannot_serve_it(cluster):
    placement = cluster.place(Virtualisation.KVM, prefer="node2")
    assert not placement.ok
    assert "KVM" in placement.reason


async def test_exclude_removes_a_node_from_the_pool(cluster):
    placement = cluster.place(Virtualisation.LXC, exclude=["node1", "node2"])
    assert not placement.ok
    assert placement.node is None


async def test_capacity_is_respected(cluster):
    for name in ("node1", "node2"):
        node = cluster.get(name)
        node.spec.max_servers = 1
        node.servers = 1
    placement = cluster.place(Virtualisation.LXC)
    assert not placement.ok
    assert "room" in placement.reason.lower() or "capacity" in placement.reason.lower()


async def test_an_offline_node_is_never_chosen(cluster):
    cluster.get("node2").set_status(NodeStatus.OFFLINE, note="test")
    cluster.get("node1").set_status(NodeStatus.OFFLINE, note="test")
    placement = cluster.place(Virtualisation.LXC)
    assert not placement.ok
    assert "offline" in placement.reason.lower()


async def test_an_unknown_group_has_no_nodes(cluster):
    placement = cluster.place(Virtualisation.LXC, group="premium")
    assert not placement.ok


# ── reporting ─────────────────────────────────────────────────────────────────


async def test_health_line_and_status_lines(cluster):
    line = cluster.health_line()
    assert "2/2 online" in line
    assert "server(s)" in line

    lines = cluster.status_lines(limit=1)
    assert "node1" in lines[0]
    assert len(lines) == 2, "a truncation note follows the single card"
    assert "more" in lines[1]


async def test_node_as_dict_is_json_serialisable(cluster):
    payload = cluster.get("node1").as_dict()
    text = util.json_dumps(payload)
    assert "node1" in text
    assert payload["status"] == "online"
    assert payload["tailscale"] is True
    assert payload["usable"] is True
    assert payload["maintenance"] is False
    assert payload["capacity_left"] > 0


async def test_recount_from_rebuilds_the_server_counts(cluster):
    rows = [
        {"name": "a", "node": "node1", "type": "lxc", "state": "running"},
        {"name": "b", "node": "node1", "type": "kvm", "state": "stopped"},
        {"name": "c", "node": "node2", "type": "lxc", "state": "running"},
    ]
    cluster.recount_from(rows)
    assert cluster.get("node1").servers == 2
    assert cluster.get("node1").lxc_servers == 1
    assert cluster.get("node1").kvm_servers == 1
    assert cluster.get("node2").servers == 1
    assert cluster.total_servers == 3


# ── status changes ────────────────────────────────────────────────────────────


async def test_status_change_callback_fires(free_services):
    manager = free_services.cluster
    seen: list = []

    async def watcher(node, previous):
        seen.append((node, previous))

    manager.on_status_change(watcher)
    for node in manager.nodes:
        node.set_status(NodeStatus.OFFLINE, note="forced")
    await manager.check_all(notify=True)
    assert seen, "flipping a node back online must notify the dashboard"
    # The callback receives the node and the status it is leaving.
    assert all(previous is NodeStatus.OFFLINE for _, previous in seen)
    assert all(node.status is NodeStatus.ONLINE for node, _ in seen)


async def test_set_status_only_reports_a_real_change(cluster):
    node = cluster.get("node1")
    assert node.set_status(NodeStatus.ONLINE) is False, "already online"
    assert node.set_status(NodeStatus.OFFLINE) is True


async def test_health_is_persisted_for_the_next_boot(free_services):
    manager = free_services.cluster
    await manager.check_all(notify=False)
    stored = free_services.repo.health("node1")
    assert stored is not None
    assert stored["status"] == NodeStatus.ONLINE.value


async def test_maintenance_keeps_a_node_out_of_placement(free_services):
    cluster = free_services.cluster
    await cluster.check_all(notify=False)
    result = await free_services.nodes.maintenance("node2", enable=True)
    assert result.ok

    node = cluster.get("node2")
    assert node.in_maintenance is True
    assert node.healthy is True, "a parked node is still answering health checks"
    assert node.usable is False, "but it must not accept new servers"

    for _ in range(5):
        assert cluster.place(Virtualisation.LXC).node.name == "node1"
    assert cluster.candidates(Virtualisation.LXC, include_maintenance=True)
    assert "🔧" in cluster.status_lines(limit=2)[1]

    await free_services.nodes.maintenance("node2", enable=False)
    assert cluster.get("node2").in_maintenance is False


async def test_a_fully_parked_cluster_says_so(free_services):
    cluster = free_services.cluster
    await cluster.check_all(notify=False)
    for name in ("node1", "node2"):
        await free_services.nodes.maintenance(name, enable=True)
    placement = cluster.place(Virtualisation.LXC)
    assert not placement.ok
    assert "maintenance" in placement.reason
