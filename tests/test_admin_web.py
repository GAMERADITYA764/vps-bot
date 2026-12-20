"""
Admin dashboard over HTTP
=========================

``/admin`` is the second front door into the hosting's configuration, and it is
the one that is reachable from the internet.  These tests drive the real aiohttp
application end to end — same server, same routes, same cookie handling a browser
would use — because the rules that matter here are HTTP rules:

* **fail closed**: with no ``ADMIN_SECRET`` nothing under ``/admin`` is served at
  all, while the members' dashboard keeps working;
* **sign-in is throttled**: a wrong secret costs attempts, and enough wrong
  attempts lock the address out rather than letting it grind;
* **the session cookie is signed, scoped and http-only**, and rotating a secret
  ends every session;
* **every mutation carries a CSRF token**, so a page the operator visits elsewhere
  cannot reconfigure their hosting;
* **a refusal is a clean 4xx with the reason**, never a half-applied change and
  never a stack trace.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, Optional

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.admin_web import COOKIE_NAME, CSRF_HEADER, LOCKOUT_SECONDS
from app.dashboard import DashboardService
from app.webconsole import WebConsole
from conftest import MEMBER_ID, FakeBot, FakeUser, deployed

#: Matches ``ADMIN_SECRET`` in the shared test template.
ADMIN_SECRET = "test-admin-secret-value"


class AdminSite:
    """A signed-in (or signable) admin dashboard, over a real HTTP server."""

    def __init__(self, client: TestClient, console: WebConsole) -> None:
        self.client = client
        self.console = console
        self.admin = console.admin
        self.config = console.config
        self.services = console.services
        self.csrf = ""

    # ── helpers ─────────────────────────────────────────────────────────────
    async def login(self, secret: str = ADMIN_SECRET) -> Any:
        response = await self.client.post("/admin/api/login", json={"secret": secret})
        if response.status == 200:
            self.csrf = (await response.json()).get("csrf", "")
        return response

    async def get(self, path: str) -> Any:
        return await self.client.get(path)

    async def post(self, path: str, payload: Optional[Dict[str, Any]] = None,
                   *, csrf: Optional[str] = "__use_session__") -> Any:
        headers = {}
        token = self.csrf if csrf == "__use_session__" else csrf
        if token:
            headers[CSRF_HEADER] = token
        return await self.client.post(path, json=payload or {}, headers=headers)

    async def json_of(self, response: Any) -> Dict[str, Any]:
        return await response.json()

    def drop_cookies(self) -> None:
        self.client.session.cookie_jar.clear()


@pytest.fixture
async def site(free_services) -> AdminSite:
    """The dashboard as the bot serves it: one aiohttp app, all routes mounted.

    ``console.dashboard`` is set exactly where :meth:`app.bot._start_web` sets it,
    because ``/admin/api/overview`` serves the same snapshot the Discord dashboard
    renders — without it the load and history panels would silently be empty.
    """
    console = WebConsole(free_services, free_services.config)
    console.dashboard = DashboardService(FakeBot(), free_services)
    app = console.build_app()
    async with TestClient(TestServer(app)) as client:
        yield AdminSite(client, console)


@pytest.fixture
async def signed_in(site: AdminSite) -> AdminSite:
    """A site with a valid session and a CSRF token, ready to mutate."""
    response = await site.login()
    assert response.status == 200, await response.text()
    return site


# ══════════════════════════════════════════════════════════════════════════════
# Fail closed
# ══════════════════════════════════════════════════════════════════════════════


async def test_without_a_secret_nothing_under_admin_is_served(services):
    """No ``ADMIN_SECRET`` means no dashboard — not a login form, a 404.

    Serving the page with an empty secret would invite someone to try it, and a
    login form that compares against "" could be walked straight through.
    """
    container = await services("free", ADMIN_SECRET="")
    console = WebConsole(container, container.config)
    app = console.build_app()
    async with TestClient(TestServer(app)) as client:
        assert console.admin.enabled is False
        assert (await client.get("/admin")).status == 404
        assert (await client.get("/admin/api/state")).status == 404
        assert (await client.get("/admin/api/settings")).status == 404
        assert (await client.post("/admin/api/login",
                                  json={"secret": ""})).status == 404
        # The members' dashboard is a different feature and keeps working.
        assert (await client.get("/dashboard")).status == 200
        assert (await client.get("/healthz")).status == 200


async def test_the_dashboard_can_be_switched_off_even_with_a_secret(services):
    """``ADMIN_WEB_ENABLED=false`` is an operator's off switch."""
    container = await services("free", ADMIN_WEB_ENABLED="false")
    console = WebConsole(container, container.config)
    app = console.build_app()
    async with TestClient(TestServer(app)) as client:
        assert console.admin.enabled is False
        assert (await client.get("/admin")).status == 404


async def test_status_reports_whether_the_dashboard_is_reachable(signed_in):
    status = signed_in.admin.status()
    assert status["enabled"] is True
    assert status["configured"] is True
    assert status["url"].endswith("/admin")
    assert status["session_hours"] == 12
    # The same status rides along in the console's own stats payload.
    assert signed_in.console.stats()["admin"]["enabled"] is True


# ══════════════════════════════════════════════════════════════════════════════
# The page itself
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_page_renders_with_branding_and_no_leftover_placeholders(site):
    """The SPA is a template; an unreplaced token would show up in the UI."""
    response = await site.get("/admin")
    assert response.status == 200
    html = await response.text()
    assert len(html) > 10_000, "the admin app should be the whole single page"
    assert "TestCloud" in html, "the hosting name is substituted in"
    assert not re.search(r"__(BRAND|TAGLINE|CREDIT|VERSION|PREFIX|ACCENT|ACCENT2|BG|PLUM"
                         r"|SUCCESS|DANGER|WARNING|CSRF)__", html), "placeholder left behind"


async def test_the_page_is_framed_out_and_uncacheable(site):
    """It holds credentials and configuration: no framing, no caching, no sniffing."""
    response = await site.get("/admin")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"


# ══════════════════════════════════════════════════════════════════════════════
# Sign-in
# ══════════════════════════════════════════════════════════════════════════════


async def test_state_before_signing_in_says_so_without_leaking_settings(site):
    """The login form needs the branding; it does not need the configuration."""
    payload = await site.json_of(await site.get("/admin/api/state"))
    assert payload["enabled"] is True
    assert payload["signed_in"] is False
    assert payload["csrf"] == ""
    assert payload["branding"]["name"] == "TestCloud"
    assert "summary" not in payload, "settings belong to a signed-in session"


async def test_a_wrong_secret_is_refused_and_counts_down(site):
    response = await site.login("not-the-secret")
    assert response.status == 401
    payload = await site.json_of(response)
    assert payload["ok"] is False
    assert "not correct" in payload["error"].lower()
    assert payload["attempts_left"] == site.config.admin_max_attempts - 1


async def test_the_countdown_is_spelled_out_near_a_lockout(site):
    """An operator about to be locked out is told so, rather than surprised."""
    for _ in range(site.config.admin_max_attempts - 3):
        await site.login("wrong")
    payload = await site.json_of(await site.login("wrong"))
    assert "attempt" in payload["error"].lower()
    assert payload["attempts_left"] == 2


async def test_the_right_secret_signs_in_and_sets_a_scoped_cookie(site):
    response = await site.login()
    assert response.status == 200
    payload = await site.json_of(response)
    assert payload["ok"] is True and payload["csrf"]
    assert payload["summary"]["mode"] == "free"

    cookie = response.cookies.get(COOKIE_NAME)
    assert cookie, "signing in must set the session cookie"
    assert cookie["httponly"], "javascript must not be able to read the session"
    assert str(cookie["samesite"]).lower() == "strict", "no cross-site sending"
    assert cookie["path"] == "/admin", "the cookie is scoped to the dashboard"


async def test_signing_out_clears_the_session(signed_in):
    assert (await signed_in.get("/admin/api/settings")).status == 200
    response = await signed_in.post("/admin/api/logout")
    assert response.status == 200
    signed_in.drop_cookies()
    assert (await signed_in.get("/admin/api/settings")).status == 401


async def test_settings_are_refused_without_a_session(site):
    response = await site.get("/admin/api/settings")
    assert response.status == 401
    assert "signed in" in (await site.json_of(response))["error"].lower()


async def test_enough_failures_lock_the_address_out(site):
    """Throttling is per address, so a leak elsewhere cannot grind the secret."""
    limit = site.config.admin_max_attempts
    for _ in range(limit):
        response = await site.login("wrong")
        assert response.status in (401, 429)
    locked = await site.login(ADMIN_SECRET)
    assert locked.status == 429, "the correct secret is refused while locked out"
    payload = await site.json_of(locked)
    assert payload["retry_after"] > 0
    assert payload["retry_after"] <= LOCKOUT_SECONDS


async def test_a_successful_sign_in_clears_the_failure_count(site):
    """An operator who typo'd once should not stay one mistake from a lockout."""
    await site.login("wrong")
    await site.login("wrong")
    assert any(failures >= 2 for failures, _, _ in site.admin._attempts.values()), \
        "two failures should be on record"

    assert (await site.login()).status == 200
    assert not any(failures for failures, _, _ in site.admin._attempts.values()), \
        "signing in wipes the slate"

    # One more mistake now costs a full allowance again.
    refused = await site.login("wrong")
    payload = await site.json_of(refused)
    assert payload["attempts_left"] == site.config.admin_max_attempts - 1


# ══════════════════════════════════════════════════════════════════════════════
# Sessions
# ══════════════════════════════════════════════════════════════════════════════


async def test_a_session_cookie_is_signed_and_cannot_be_forged(signed_in):
    cookie = signed_in.client.session.cookie_jar.filter_cookies(
        signed_in.client.make_url("/admin"))[COOKIE_NAME].value
    assert signed_in.admin.session_valid(cookie) is True
    version, expires, signature = cookie.split(".")
    # A different signature on the same expiry is not a session.
    forged = f"{version}.{expires}." + ("0" * len(signature))
    assert signed_in.admin.session_valid(forged) is False
    # Neither is a cookie that simply claims a later expiry.
    tampered = f"{version}.{int(expires) + 99999}.{signature}"
    assert signed_in.admin.session_valid(tampered) is False
    assert signed_in.admin.session_valid("nonsense") is False
    assert signed_in.admin.session_valid("") is False


async def test_an_expired_session_is_refused(signed_in):
    cookie, expires = signed_in.admin.make_session()
    assert signed_in.admin.session_valid(cookie) is True
    # Re-sign with an expiry already in the past.
    stale = signed_in.admin._sign(f"admin:{int(time.time()) - 60}")
    expired_cookie = f"v1.{int(time.time()) - 60}.{stale}"
    assert signed_in.admin.session_valid(expired_cookie) is False


async def test_rotating_the_secret_ends_every_session(signed_in):
    """How an operator kicks everyone out: change ``ADMIN_SECRET``."""
    cookie = signed_in.client.session.cookie_jar.filter_cookies(
        signed_in.client.make_url("/admin"))[COOKIE_NAME].value
    assert signed_in.admin.session_valid(cookie) is True
    signed_in.config.admin_secret = "a-completely-different-secret"
    assert signed_in.admin.session_valid(cookie) is False
    signed_in.config.admin_secret = ADMIN_SECRET
    assert signed_in.admin.session_valid(cookie) is True


# ══════════════════════════════════════════════════════════════════════════════
# CSRF
# ══════════════════════════════════════════════════════════════════════════════


async def test_a_mutation_without_a_csrf_token_is_refused(signed_in):
    response = await signed_in.post("/admin/api/settings",
                                    {"changes": {"HOSTING_NAME": "Hijacked"}}, csrf=None)
    assert response.status == 403
    assert "csrf" in (await signed_in.json_of(response))["error"].lower()
    assert signed_in.config.branding.name == "TestCloud", "nothing was changed"


async def test_a_stolen_or_guessed_csrf_token_is_refused(signed_in):
    for token in ("0" * 32, signed_in.csrf.upper(), signed_in.csrf[:-1] + "x"):
        response = await signed_in.post("/admin/api/settings",
                                        {"changes": {"HOSTING_NAME": "Nope"}}, csrf=token)
        assert response.status == 403, token
    assert signed_in.config.branding.name == "TestCloud"


async def test_a_csrf_token_is_bound_to_the_session(signed_in):
    """The token is derived from the cookie, so another session's token is useless."""
    other = signed_in.admin.csrf_token("v1.9999999999." + "a" * 64)
    response = await signed_in.post("/admin/api/settings",
                                    {"changes": {"HOSTING_NAME": "Nope"}}, csrf=other)
    assert response.status == 403


# ══════════════════════════════════════════════════════════════════════════════
# Settings through HTTP
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_settings_payload_is_the_whole_catalogue(signed_in):
    payload = await signed_in.json_of(await signed_in.get("/admin/api/settings"))
    assert payload["ok"] is True
    assert len(payload["groups"]) == 11
    assert payload["csrf"], "a signed-in page gets a fresh token"
    assert [node["name"] for node in payload["nodes"]] == ["node1", "node2"]
    assert set(payload["plans"]) == {"free", "invite", "paid"}


async def test_writing_a_setting_over_http_changes_the_running_config(signed_in):
    response = await signed_in.post("/admin/api/settings", {"changes": {
        "HOSTING_NAME": "RenamedOverHttp", "FREE_RAM": "8GB"}})
    assert response.status == 200
    payload = await signed_in.json_of(response)
    assert payload["ok"] is True
    assert signed_in.config.branding.name == "RenamedOverHttp"
    assert signed_in.config.limits.ram_mb == 8192


async def test_an_invalid_value_is_a_clean_400_with_the_reason(signed_in):
    response = await signed_in.post("/admin/api/settings",
                                    {"changes": {"DASHBOARD_REFRESH": "99999"}})
    assert response.status == 400
    payload = await signed_in.json_of(response)
    assert payload["ok"] is False
    assert "600" in payload["error"]
    assert signed_in.config.dashboard_refresh == 20, "the refusal changed nothing"


async def test_a_typoed_key_is_refused_rather_than_silently_stored(signed_in):
    """A form can only post catalogue keys, so anything else is a mistake."""
    response = await signed_in.post("/admin/api/settings",
                                    {"changes": {"FRE_RAM": "8GB"}})
    assert response.status == 400
    assert "FREE_RAM" in (await signed_in.json_of(response))["error"]


async def test_resetting_a_setting_over_http_falls_back_to_the_file(signed_in):
    await signed_in.post("/admin/api/settings", {"changes": {"HOSTING_NAME": "Temp"}})
    assert signed_in.config.branding.name == "Temp"
    response = await signed_in.post("/admin/api/settings/reset", {"key": "HOSTING_NAME"})
    assert response.status == 200
    assert signed_in.config.branding.name == "TestCloud"


async def test_a_whole_group_can_be_reset(signed_in):
    await signed_in.post("/admin/api/settings", {"changes": {
        "HOSTING_NAME": "Temp", "HOSTING_TAGLINE": "Temp tagline."}})
    response = await signed_in.post("/admin/api/settings/reset", {"group": "branding"})
    assert response.status == 200
    assert signed_in.config.branding.name == "TestCloud"


async def test_a_write_is_audited_against_the_client_address(signed_in):
    await signed_in.post("/admin/api/settings", {"changes": {"FREE_VCPU": "8"}})
    rows = signed_in.services.repo.audit_log(limit=10)
    entry = next(row for row in rows if row["action"] == "settings.set")
    assert entry["actor"].startswith("web:"), "the log names the address, not 'unknown'"
    assert "FREE_VCPU" in entry["target"]


# ══════════════════════════════════════════════════════════════════════════════
# Nodes through HTTP
# ══════════════════════════════════════════════════════════════════════════════


async def test_adding_a_node_over_http_reaches_the_cluster(signed_in):
    response = await signed_in.post("/admin/api/nodes", {
        "name": "node3", "host": "node3.tailnet.ts.net", "port": "22",
        "driver": "mock", "group": "default", "types": "lxc+kvm",
        "max_servers": "20", "region": "eu-west"})
    assert response.status == 200
    names = [node["name"] for node in (await signed_in.json_of(response))["nodes"]]
    assert "node3" in names
    assert signed_in.services.cluster.get("node3") is not None


async def test_a_node_without_a_host_is_refused(signed_in):
    response = await signed_in.post("/admin/api/nodes", {"name": "lonely"})
    assert response.status == 400
    assert "host" in (await signed_in.json_of(response))["error"].lower()


async def test_a_duplicate_node_name_is_refused(signed_in):
    response = await signed_in.post("/admin/api/nodes",
                                    {"name": "node1", "host": "100.64.0.77",
                                     "driver": "mock"})
    assert response.status == 400
    assert "already exists" in (await signed_in.json_of(response))["error"].lower()


async def test_updating_a_node_parks_it_for_placement(signed_in):
    response = await signed_in.post("/admin/api/nodes/node1", {"tags": ["maintenance"]})
    assert response.status == 200
    node = signed_in.services.cluster.get("node1")
    assert node.in_maintenance and not node.usable


async def test_a_short_agent_key_is_refused(signed_in):
    response = await signed_in.post("/admin/api/nodes/node1/key", {"api_key": "short"})
    assert response.status == 400
    assert "16" in (await signed_in.json_of(response))["error"]


async def test_deleting_a_node_over_http(signed_in):
    response = await signed_in.post("/admin/api/nodes/node2/delete")
    assert response.status == 200
    names = [node["name"] for node in (await signed_in.json_of(response))["nodes"]]
    assert names == ["node1"]


async def test_checking_nodes_reports_their_state(signed_in):
    response = await signed_in.post("/admin/api/nodes/node1/check")
    assert response.status == 200
    payload = await signed_in.json_of(response)
    assert "node1" in payload["checked"]
    assert payload["totals"]["nodes"] == 2


# ══════════════════════════════════════════════════════════════════════════════
# Plans and mode through HTTP
# ══════════════════════════════════════════════════════════════════════════════


async def test_plans_are_listed_for_the_mode_asked_for(signed_in):
    payload = await signed_in.json_of(await signed_in.get("/admin/api/plans?mode=invite"))
    assert [row["name"] for row in payload["plans"]] == [
        "Bronze", "Silver", "Gold", "Platinum", "Diamond", "Obsidian"]
    assert len(payload["fields"]) == 13, "the editor is rendered from the field list"


async def test_saving_a_plan_over_http_appends_it(signed_in):
    response = await signed_in.post("/admin/api/plans", {
        "mode": "invite", "name": "Titanium", "cost": "45", "max_servers": "6",
        "ram_mb": "24576", "vcpu": "8", "disk_gb": "300", "ports": "15",
        "lifetime_days": "75", "allow_ssh": "22", "extras": ["web_console"],
        "node_group": "default", "allowed_types": ["lxc"]})
    assert response.status == 200
    names = [row["name"] for row in (await signed_in.json_of(response))["plans"]]
    assert names[-1] == "Titanium"


async def test_a_plan_size_may_be_typed_with_its_unit(signed_in):
    """``.env.example`` documents sizes with units, so the form accepts them too."""
    response = await signed_in.post("/admin/api/plans", {
        "mode": "invite", "name": "Readable", "cost": "10", "max_servers": "1",
        "ram_mb": "4GB", "vcpu": "2", "disk_gb": "50GB", "ports": "2",
        "lifetime_days": "30 days", "allow_ssh": "22", "extras": [],
        "node_group": "default", "allowed_types": []})
    assert response.status == 200, await response.text()
    row = next(r for r in (await signed_in.json_of(response))["plans"]
               if r["name"] == "Readable")
    assert row["ram_mb"] == 4096
    assert row["disk_gb"] == 50


async def test_moving_a_plan_over_http_reorders_it(signed_in):
    response = await signed_in.post("/admin/api/plans/move",
                                    {"mode": "invite", "key": "gold", "direction": "up"})
    assert response.status == 200
    names = [row["name"] for row in (await signed_in.json_of(response))["plans"]]
    assert names[1] == "Gold"


async def test_deleting_a_plan_over_http_removes_it_for_good(signed_in):
    """A removed plan must not come back from ``.env`` on the next reload."""
    response = await signed_in.post("/admin/api/plans/delete",
                                    {"mode": "invite", "key": "silver"})
    assert response.status == 200
    names = [row["name"] for row in (await signed_in.json_of(response))["plans"]]
    assert names == ["Bronze", "Gold", "Platinum", "Diamond", "Obsidian"]

    signed_in.services.settings.load(seed=False)
    after = [row["name"] for row in signed_in.services.settings.plan_rows("invite")]
    assert after == names, "the removal survived a reload"


async def test_deleting_a_plan_that_is_not_there_is_a_400(signed_in):
    response = await signed_in.post("/admin/api/plans/delete",
                                    {"mode": "invite", "key": "nosuchplan"})
    assert response.status == 400


async def test_switching_mode_over_http_seeds_its_plans(signed_in):
    response = await signed_in.post("/admin/api/mode", {"mode": "paid"})
    assert response.status == 200
    payload = await signed_in.json_of(response)
    assert payload["mode"] == "paid"
    assert [row["name"] for row in payload["plans"]] == [
        "Starter", "Basic", "Pro", "Business", "Enterprise"]
    assert signed_in.config.mode.value == "paid"


async def test_an_invalid_mode_is_a_400(signed_in):
    response = await signed_in.post("/admin/api/mode", {"mode": "turbo"})
    assert response.status == 400
    assert signed_in.config.mode.value == "free"


# ══════════════════════════════════════════════════════════════════════════════
# Read-only panels
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_overview_carries_the_cluster_and_the_recent_audit(signed_in):
    payload = await signed_in.json_of(await signed_in.get("/admin/api/overview"))
    assert payload["summary"]["nodes"] == 2
    assert payload["node_totals"]["nodes"] == 2
    assert set(payload["load"]) == {"cpu", "ram", "disk"}
    assert isinstance(payload["recent_audit"], list)
    assert payload["admin"]["enabled"] is True


async def test_the_audit_panel_can_be_filtered(signed_in):
    await signed_in.post("/admin/api/settings", {"changes": {"FREE_PORTS": "9"}})
    payload = await signed_in.json_of(
        await signed_in.get("/admin/api/audit?action=settings.set"))
    assert payload["entries"], "the write should be in the log"
    assert all(row["action"] == "settings.set" for row in payload["entries"])


async def test_the_people_and_servers_panels_answer(signed_in):
    await deployed(signed_in.services, user=FakeUser(MEMBER_ID))
    users = await signed_in.json_of(await signed_in.get("/admin/api/users"))
    servers = await signed_in.json_of(await signed_in.get("/admin/api/servers"))
    assert users["users"], "a deployed member is a known user"
    assert users["count"] == len(users["users"])
    assert servers["count"] == 1


async def test_reload_re_reads_the_stored_settings(signed_in):
    await signed_in.post("/admin/api/settings", {"changes": {"HOSTING_NAME": "Reloaded"}})
    payload = await signed_in.json_of(await signed_in.post("/admin/api/reload"))
    assert payload["ok"] is True
    assert payload["values"] >= 1
    assert signed_in.config.branding.name == "Reloaded"


async def test_the_export_is_only_available_to_a_signed_in_admin(site):
    """It contains node agent keys, so it is a credential download."""
    assert (await site.get("/admin/api/export")).status == 401
    await site.login()
    response = await site.get("/admin/api/export")
    assert response.status == 200
    text = await response.text()
    assert "NODES=" in text
    assert "OPERATING_MODE=" in text


async def test_the_export_can_be_downloaded_as_a_file(signed_in):
    response = await signed_in.get("/admin/api/export?download=1")
    assert response.status == 200
    assert "attachment" in response.headers.get("Content-Disposition", "")


# ══════════════════════════════════════════════════════════════════════════════
# Neighbouring routes are untouched
# ══════════════════════════════════════════════════════════════════════════════


async def test_the_members_dashboard_needs_no_admin_session(site):
    """Mounting the dashboard must not put the members' pages behind a login."""
    assert (await site.get("/dashboard")).status == 200
    assert (await site.get("/api/cluster")).status == 200
    assert (await site.get("/healthz")).status == 200
    payload = json.loads(await (await site.get("/api/cluster")).text())
    assert "nodes" in payload


async def test_an_unknown_admin_path_is_a_404_not_a_500(site):
    assert (await site.get("/admin/api/nothing")).status == 404
