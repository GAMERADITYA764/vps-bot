"""
Server lifecycle
================

The whole product in one file: deploy, power, ports, rebuild, credentials,
snapshots, renewal, expiry and deletion — driven through the service layer
exactly as the commands and buttons drive it, against the simulated node.
"""

from __future__ import annotations

import datetime

import pytest

from app import util
from app.models import Virtualisation
from app.security import PermissionDenied
from app.services import PROVISION_STEPS, REBUILD_STEPS, DeploymentRequest
from conftest import MEMBER_ID, FakeUser, deployed

SECOND_MEMBER = 444444444444444444


# ── deployment ────────────────────────────────────────────────────────────────


async def test_deploy_produces_a_running_server(free_services):
    outcome = await deployed(free_services)
    row = outcome["server"]
    assert row["state"] == "running"
    assert row["type"] == "lxc"
    assert row["node"] in ("node1", "node2")
    assert row["ipv4"].startswith("10.77."), "guests get an address on the host network"
    assert int(row["ram_mb"]) == 4096
    assert int(row["vcpu"]) == 2


async def test_the_name_follows_the_slug_scheme(free_services):
    row = (await deployed(free_services, user=FakeUser(MEMBER_ID, "Gamer Aditya")))["server"]
    assert row["name"] == "gamer-aditya-vps1"
    second = (await deployed(free_services, user=FakeUser(MEMBER_ID, "Gamer Aditya")))["server"]
    assert second["name"] == "gamer-aditya-vps2"


async def test_the_brand_scheme_uses_the_hosting_prefix(services):
    container = await services("free", NAMING_SCHEME="brand_seq")
    row = (await deployed(container, user=FakeUser(MEMBER_ID, "Gamer Aditya")))["server"]
    assert row["name"] == "tes-gamer-aditya-01", "TestCloud → tes"


async def test_credentials_are_complete_and_dm_ready(free_services):
    outcome = await deployed(free_services)
    credentials = outcome["credentials"]
    node = outcome["node"]
    assert credentials.user == "root"
    assert credentials.password, "a password must exist to be DM'd"
    assert credentials.host == node.host
    assert credentials.ssh_command.endswith(f"root@{node.host}")
    assert credentials.port == int(outcome["server"]["ssh_port"])
    # SSH is reached through a forward on the node, so the command carries -p.
    assert credentials.port != 22
    assert f"-p {credentials.port}" in credentials.ssh_command


async def test_the_stored_password_is_encrypted_at_rest(free_services):
    outcome = await deployed(free_services)
    row = outcome["server"]
    stored = str(free_services.repo.server(row["name"]).get("password") or "")
    assert stored != outcome["credentials"].password
    assert util.looks_hashed(stored) or stored.startswith("enc:")
    assert free_services.servers.stored_password(row) == outcome["credentials"].password


async def test_every_provisioning_step_is_reported(free_services):
    steps: list = []
    request = DeploymentRequest(user=FakeUser(MEMBER_ID), kind=Virtualisation.LXC)
    await free_services.servers.deploy(
        request, on_step=lambda index, state, detail="": steps.append((index, state, detail)))
    assert len(PROVISION_STEPS) == 11
    assert len(steps) >= len(PROVISION_STEPS) - 1
    assert any(state == "failed" for _, state, _ in steps) is False


async def test_kvm_lands_on_a_kvm_capable_node(free_services):
    outcome = await deployed(free_services, kind="kvm")
    assert outcome["server"]["type"] == "kvm"
    assert outcome["server"]["node"] == "node1", "node2 offers LXC only"


async def test_a_requested_os_is_honoured(free_services):
    row = (await deployed(free_services, os_key="ubuntu:24.04"))["server"]
    assert row["os"] == "ubuntu:24.04"


async def test_an_unknown_os_is_refused_before_anything_is_created(free_services):
    with pytest.raises(PermissionDenied) as info:
        await deployed(free_services, os_key="plan9:from-bell-labs")
    assert "image" in str(info.value).lower()
    assert free_services.repo.all_servers() == []


async def test_the_per_member_limit_is_enforced(free_services):
    member = FakeUser(MEMBER_ID)
    await deployed(free_services, user=member)
    await deployed(free_services, user=member)
    with pytest.raises(PermissionDenied) as info:
        await deployed(free_services, user=member)
    assert "2" in str(info.value)
    assert len(free_services.repo.servers_of(MEMBER_ID)) == 2


async def test_the_global_limit_is_enforced(services):
    container = await services("free", FREE_MAX_GLOBAL="2")
    await deployed(container, user=FakeUser(MEMBER_ID))
    await deployed(container, user=FakeUser(SECOND_MEMBER))
    with pytest.raises(PermissionDenied):
        await deployed(container, user=FakeUser(555555555555555555))


async def test_a_deploy_failure_leaves_the_row_in_error_state(free_services, monkeypatch):
    async def explode(*_args, **_kwargs):
        raise RuntimeError("node exploded")

    driver = free_services.cluster.driver_for(free_services.cluster.get("node1"))
    monkeypatch.setattr(driver, "create", explode, raising=False)
    other = free_services.cluster.driver_for(free_services.cluster.get("node2"))
    monkeypatch.setattr(other, "create", explode, raising=False)
    with pytest.raises(Exception):
        await deployed(free_services, user=FakeUser(MEMBER_ID))
    rows = free_services.repo.all_servers()
    assert not rows or all(row["state"] in ("error", "unknown") for row in rows)


# ── power & inspection ────────────────────────────────────────────────────────


async def test_stop_start_restart_move_the_state(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    service = free_services.servers

    stopped = await service.power(row, "stop", actor=member)
    assert stopped.ok
    refreshed = free_services.repo.server(row["name"])
    assert refreshed["state"] == "stopped"

    started = await service.power(row, "start", actor=member)
    assert started.ok
    assert free_services.repo.server(row["name"])["state"] == "running"

    assert (await service.power(row, "restart", actor=member)).ok


async def test_power_rejects_an_unknown_action(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    result = await free_services.servers.power(row, "teleport", actor=member)
    assert result.ok is False


async def test_info_reports_live_statistics(free_services):
    row = (await deployed(free_services))["server"]
    info = await free_services.servers.info(row)
    assert info.state == "running"
    assert 0.0 <= info.cpu <= 100.0
    assert 0.0 <= info.ram_percent <= 100.0


async def test_execute_runs_a_command_inside_the_guest(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    result = await free_services.servers.execute(row, "uptime", actor=member)
    assert result.ok
    assert result.stdout.strip()


async def test_console_returns_the_boot_log(free_services):
    row = (await deployed(free_services))["server"]
    result = await free_services.servers.console(row, lines=20)
    assert result.ok
    assert result.stdout


async def test_local_ip_reports_both_the_guest_and_the_node_address(free_services):
    row = (await deployed(free_services))["server"]
    result = await free_services.servers.local_ip(row)
    assert result.ok
    assert result.data["guest_ip"] == row["ipv4"]
    assert result.data["node_tailscale"] is True


# ── port forwarding ───────────────────────────────────────────────────────────


async def test_ssh_is_forwarded_at_deploy_time(free_services):
    row = (await deployed(free_services))["server"]
    forwards = free_services.repo.forwards_for(row["name"])
    assert any(int(item["guest_port"]) == 22 for item in forwards)
    assert int(row["ssh_port"]) >= 22


async def test_a_member_can_forward_a_game_port(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    result = await free_services.ports.add(row, 25565, user_id=member.id)
    assert result.ok
    host_port = int(result.data["host_port"])
    assert 1024 <= host_port <= 65535
    assert free_services.repo.forwards_for(row["name"])


async def test_the_same_guest_port_cannot_be_forwarded_twice(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    assert (await free_services.ports.add(row, 8080, user_id=member.id)).ok
    duplicate = await free_services.ports.add(row, 8080, user_id=member.id)
    assert duplicate.ok is False


async def test_a_guest_port_may_be_any_valid_port(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    # Inside the member's own server, 80 and 443 are perfectly ordinary.
    assert (await free_services.ports.add(row, 80, user_id=member.id)).ok is True
    assert (await free_services.ports.add(row, 443, user_id=member.id)).ok is True


async def test_an_invalid_guest_port_is_refused(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    for bad in (0, 70000, -1):
        assert (await free_services.ports.add(row, bad, user_id=member.id)).ok is False


async def test_host_ports_stay_out_of_the_nodes_own_range(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    # Asking for host port 22 must not be honoured: that is the node's sshd.
    result = await free_services.ports.add(row, 25565, host_port=22, user_id=member.id)
    assert result.ok
    assert int(result.data["host_port"]) >= free_services.config.limits.min_port


async def test_the_port_quota_comes_from_the_entitlement(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    # SSH already used one of the five slots; four remain.
    for guest_port in (3000, 3001, 3002, 3003):
        assert (await free_services.ports.add(row, guest_port, user_id=member.id)).ok
    refused = await free_services.ports.add(row, 3004, user_id=member.id)
    assert refused.ok is False
    assert "port" in refused.message.lower()


async def test_a_forward_can_be_removed(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    await free_services.ports.add(row, 9000, user_id=member.id)
    forward = [item for item in free_services.repo.forwards_for(row["name"])
               if int(item["guest_port"]) == 9000][0]
    result = await free_services.ports.remove(int(forward["id"]), actor=member)
    assert result.ok
    assert not [item for item in free_services.repo.forwards_for(row["name"])
                if int(item["guest_port"]) == 9000]


async def test_forwards_are_re_applied_after_a_reboot(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    await free_services.ports.add(row, 27015, user_id=member.id)
    applied = await free_services.ports.rebuild_for(row, actor=member)
    assert applied


# ── rebuild, password, snapshots ──────────────────────────────────────────────


async def test_rebuild_switches_the_operating_system(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, os_key="ubuntu:24.04", user=member))["server"]
    steps: list = []
    outcome = await free_services.servers.rebuild(
        row, os_key="debian:12", actor=member,
        on_step=lambda index, state, detail="": steps.append((index, state, detail)))
    assert outcome["server"]["os"] == "debian:12"
    assert outcome["server"]["state"] == "running"
    assert len(REBUILD_STEPS) == 9
    assert len(steps) >= len(REBUILD_STEPS) - 1


async def test_rotating_the_password_changes_it(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    before = free_services.servers.stored_password(row)
    outcome = await free_services.servers.set_password(row, actor=member)
    after = outcome["credentials"].password
    assert after != before
    assert len(after) >= 16
    assert free_services.servers.stored_password(free_services.repo.server(row["name"])) == after


async def test_a_weak_chosen_password_is_refused(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    before = free_services.servers.stored_password(row)
    with pytest.raises(PermissionDenied):
        await free_services.servers.set_password(row, password="short", actor=member)
    assert free_services.servers.stored_password(
        free_services.repo.server(row["name"])) == before


async def test_snapshots_can_be_taken_listed_and_restored(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    service = free_services.servers
    taken = await service.snapshot(row, "before-upgrade", actor=member)
    assert taken.ok
    labels = await service.backups(row)
    assert any("before-upgrade" in label for label in labels)
    restored = await service.restore(row, "before-upgrade", actor=member)
    assert restored.ok


# ── suspension, renewal, expiry ───────────────────────────────────────────────


async def test_suspend_and_unsuspend(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    assert (await free_services.servers.suspend(row, reason="test", actor=member)).ok
    assert free_services.repo.server(row["name"])["state"] == "suspended"
    assert (await free_services.servers.unsuspend(row, actor=member)).ok
    assert free_services.repo.server(row["name"])["state"] == "running"


async def test_a_web_console_refuses_a_suspended_server(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    await free_services.servers.suspend(row, reason="test", actor=member)
    result = await free_services.servers.execute(row, "uptime", actor=member)
    assert result.ok is False


async def test_renewal_is_refused_until_the_window_opens(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    renewable, reason = free_services.servers.renewable(row)
    assert renewable is False
    assert reason


async def test_renewal_works_inside_the_window(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    soon = util.utcnow() + datetime.timedelta(days=2)
    free_services.repo.patch_server(row["name"], expires_at=soon.isoformat())
    refreshed = free_services.repo.server(row["name"])
    renewable, _ = free_services.servers.renewable(refreshed)
    assert renewable is True
    result = await free_services.servers.renew(refreshed, actor=member)
    assert result.ok
    assert "30 day" in result.message


async def test_the_expiry_pass_suspends_what_expired(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    past = util.utcnow() - datetime.timedelta(days=1)
    free_services.repo.patch_server(row["name"], expires_at=past.isoformat())

    report = await free_services.servers.expiry_pass()
    assert {key: len(value) for key, value in report.items()}["suspended"] == 1
    assert free_services.repo.server(row["name"])["state"] == "suspended"


async def test_the_expiry_pass_wipes_what_has_been_gone_too_long(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    long_past = util.utcnow() - datetime.timedelta(days=40)
    free_services.repo.patch_server(
        row["name"], expires_at=long_past.isoformat(), state="suspended")
    report = await free_services.servers.expiry_pass()
    assert len(report["wiped"]) == 1
    assert free_services.repo.server(row["name"]) is None


async def test_the_expiry_pass_leaves_a_live_server_alone(free_services):
    await deployed(free_services, user=FakeUser(MEMBER_ID))
    report = await free_services.servers.expiry_pass()
    assert all(not value for value in report.values())


# ── deletion & migration ──────────────────────────────────────────────────────


async def test_delete_removes_the_row_and_frees_the_slot(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    result = await free_services.servers.delete(row, actor=member)
    assert result.ok
    assert free_services.repo.server(row["name"]) is None
    assert free_services.entitlements.for_user(member.id, refresh=True).servers_left == 2


async def test_a_forwarded_port_is_cleaned_up_with_the_server(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    await free_services.ports.add(row, 5000, user_id=member.id)
    await free_services.servers.delete(row, actor=member)
    assert free_services.repo.forwards_for(row["name"]) == []


async def test_migration_moves_a_server_to_another_node(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, user=member))["server"]
    target = "node2" if row["node"] == "node1" else "node1"
    result = await free_services.servers.migrate(row, target, actor=member)
    assert result.ok
    assert free_services.repo.server(row["name"])["node"] == target


async def test_migration_refuses_a_node_without_the_type(free_services):
    member = FakeUser(MEMBER_ID)
    row = (await deployed(free_services, kind="kvm", user=member))["server"]
    result = await free_services.servers.migrate(row, "node2", actor=member)
    assert result.ok is False


# ── node reporting ────────────────────────────────────────────────────────────


async def test_the_cluster_overview_counts_everything(free_services):
    await deployed(free_services, user=FakeUser(MEMBER_ID))
    await deployed(free_services, user=FakeUser(SECOND_MEMBER))
    overview = free_services.nodes.overview()
    assert overview["servers"] == 2
    assert overview["running"] == 2
    assert overview["online"] == 2
    assert overview["total_nodes"] == 2
    assert overview["users"] == 2
    assert 0.0 <= overview["average_cpu"] <= 100.0
    assert overview["health_line"]
    assert len(overview["nodes"]) == 2


async def test_node_stats_list_the_servers_on_it(free_services):
    outcome = await deployed(free_services)
    node_name = outcome["server"]["node"]
    stats = await free_services.nodes.stats(node_name)
    assert stats["node"]["name"] == node_name
    assert stats["servers"]
    listed = await free_services.nodes.servers_on(node_name)
    assert any(row["name"] == outcome["server"]["name"] for row in listed)


async def test_an_orphan_scan_finds_nothing_after_a_clean_deploy(free_services):
    await deployed(free_services)
    assert await free_services.nodes.orphans() == []


async def test_the_naming_service_explains_itself(free_services):
    member = FakeUser(MEMBER_ID, "Gamer Aditya")
    naming = free_services.naming
    assert naming.slug_for(member) == "gamer-aditya"
    assert naming.next_name(member).startswith("gamer-aditya-vps")
    assert "gamer-aditya" in naming.explain(member)


async def test_the_audit_log_records_a_deployment(free_services):
    member = FakeUser(MEMBER_ID)
    await deployed(free_services, user=member)
    entries = free_services.repo.db.all(
        "SELECT * FROM audit_log WHERE action = 'server.create'")
    assert entries
    assert str(entries[-1]["actor"]) == str(MEMBER_ID)
    assert int(entries[-1]["success"]) == 1
