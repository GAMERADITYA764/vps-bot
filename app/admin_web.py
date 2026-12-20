"""The admin dashboard's HTTP layer.

``/admin`` is where an administrator manages everything that used to live in
``.env``: the operating mode, the plans, the nodes, the limits, the branding.
It is mounted on the same aiohttp application as ``/dashboard`` and the web
console, so one port serves members and staff.

Security model
--------------
``ADMIN_SECRET`` is a *credential*, so it stays in ``.env`` next to the token
rather than in the database an administrator can edit.  Login exchanges it for a
signed session cookie:

    v1.<expires-unix>.<hmac-sha256(secret_key + admin_secret, "admin:<expires>")>

The signature is stateless — nothing is stored, so a restart does not log anybody
out — but it is bound to ``SECRET_KEY``, so rotating either one invalidates every
session.  Because the credential travels in a cookie, every mutating request must
also carry ``X-CSRF``, a token derived from the same signature; without it a page
the administrator visits elsewhere could POST to ``/admin`` on their behalf.

If ``ADMIN_SECRET`` is empty the routes are registered but every one of them
answers 404: an unauthenticated configuration console is worse than none, and the
setup wizard generates the secret so this should never happen in practice.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import util
from .config import Config, HostingMode
from .settings import SettingsError, SettingsService

LOGGER = logging.getLogger("admin")

WEB_ROOT = Path(__file__).resolve().parent.parent / "web"
ADMIN_FILE = WEB_ROOT / "admin.html"

COOKIE_NAME = "admin_session"
CSRF_HEADER = "X-CSRF"
#: How long a failed-login lockout lasts, and the window failures are counted in.
LOCKOUT_SECONDS = 900
ATTEMPT_WINDOW = 900

__all__ = ["AdminWeb", "SettingsError"]


def _json(data: Any = None, *, status: int = 200) -> Any:
    """``web.json_response`` that never 500s on a ``datetime`` or ``Path``."""
    from aiohttp import web

    return web.Response(text=util.json_dumps(data if data is not None else {}),
                        content_type="application/json", status=status)


def _fail(message: str, *, status: int = 400, **extra: Any) -> Any:
    payload: Dict[str, Any] = {"ok": False, "error": message}
    payload.update(extra)
    return _json(payload, status=status)


class AdminWeb:
    """Route handlers for ``/admin`` plus the session bookkeeping behind them."""

    def __init__(self, services: Any, config: Config) -> None:
        self.services = services
        self.config = config
        #: ``ip → (failures, first_failure, locked_until)``
        self._attempts: Dict[str, Tuple[int, float, float]] = {}
        self._mounted = False
        #: Set by :class:`~app.webconsole.WebConsole` so ``/admin/api/overview``
        #: can serve the same snapshot the Discord dashboard renders.
        self.dashboard: Any = None

    # ── state ────────────────────────────────────────────────────────────────
    @property
    def settings(self) -> SettingsService:
        return self.services.settings

    @property
    def enabled(self) -> bool:
        """Served only when the web server is up *and* a secret is configured."""
        return bool(self.config.admin_web_enabled and self.config.admin_secret)

    @property
    def url(self) -> str:
        base = self.config.web_console_public_base.rstrip("/")
        if not base:
            base = f"http://{self.config.web_console_host}:{self.config.web_console_port}"
        return f"{base}/admin"

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "configured": bool(self.config.admin_secret),
            "url": self.url if self.enabled else "",
            "session_hours": self.config.admin_session_hours,
            "dashboard_owned": len(self.settings.overlay()),
        }

    # ── mounting ─────────────────────────────────────────────────────────────
    def mount(self, app: Any) -> None:
        """Register every ``/admin`` route on an aiohttp application."""
        if self._mounted:
            return
        routes: List[Tuple[str, str, Callable[..., Any]]] = [
            ("GET", "/admin", self.handle_page),
            ("GET", "/admin/api/state", self.handle_state),
            ("POST", "/admin/api/login", self.handle_login),
            ("POST", "/admin/api/logout", self.handle_logout),
            ("GET", "/admin/api/settings", self.handle_settings_get),
            ("POST", "/admin/api/settings", self.handle_settings_set),
            ("POST", "/admin/api/settings/reset", self.handle_settings_reset),
            ("GET", "/admin/api/nodes", self.handle_nodes_get),
            ("POST", "/admin/api/nodes", self.handle_nodes_add),
            ("POST", "/admin/api/nodes/{name}", self.handle_nodes_update),
            ("POST", "/admin/api/nodes/{name}/delete", self.handle_nodes_delete),
            ("POST", "/admin/api/nodes/{name}/key", self.handle_nodes_key),
            ("POST", "/admin/api/nodes/{name}/check", self.handle_nodes_check),
            ("GET", "/admin/api/plans", self.handle_plans_get),
            ("POST", "/admin/api/plans", self.handle_plans_save),
            ("POST", "/admin/api/plans/delete", self.handle_plans_delete),
            ("POST", "/admin/api/plans/move", self.handle_plans_move),
            ("POST", "/admin/api/plans/seed", self.handle_plans_seed),
            ("POST", "/admin/api/mode", self.handle_mode),
            ("GET", "/admin/api/overview", self.handle_overview),
            ("GET", "/admin/api/audit", self.handle_audit),
            ("GET", "/admin/api/users", self.handle_users),
            ("GET", "/admin/api/servers", self.handle_servers),
            ("GET", "/admin/api/export", self.handle_export),
            ("POST", "/admin/api/reload", self.handle_reload),
        ]
        for method, path, handler in routes:
            if method == "GET":
                app.router.add_get(path, handler)
            else:
                app.router.add_post(path, handler)
        self._mounted = True
        LOGGER.info("admin dashboard mounted at /admin (%s)",
                    "ready" if self.enabled else "no ADMIN_SECRET — disabled")

    # ── sessions ─────────────────────────────────────────────────────────────
    def _signing_key(self) -> bytes:
        material = f"{self.config.secret_key}|{self.config.admin_secret}"
        return hashlib.sha256(material.encode("utf-8")).digest()

    def _sign(self, message: str) -> str:
        return hmac.new(self._signing_key(), message.encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def make_session(self) -> Tuple[str, int]:
        """Mint ``cookie, expires_unix``."""
        expires = int(time.time()) + max(1, self.config.admin_session_hours) * 3600
        return f"v1.{expires}.{self._sign(f'admin:{expires}')}", expires

    def session_valid(self, cookie: str) -> bool:
        parts = str(cookie or "").split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return False
        try:
            expires = int(parts[1])
        except (TypeError, ValueError):
            return False
        if expires < int(time.time()):
            return False
        expected = self._sign(f"admin:{expires}")
        return hmac.compare_digest(expected, parts[2])

    def csrf_token(self, cookie: str) -> str:
        """Derived from the session, so it needs no storage and dies with it."""
        if not self.session_valid(cookie):
            return ""
        return self._sign(f"csrf:{cookie}")[:32]

    def _cookie_of(self, request: Any) -> str:
        return str(request.cookies.get(COOKIE_NAME, "") or "")

    def authenticated(self, request: Any) -> bool:
        return self.enabled and self.session_valid(self._cookie_of(request))

    # ── login throttling ─────────────────────────────────────────────────────
    @staticmethod
    def _client_ip(request: Any) -> str:
        forwarded = str(request.headers.get("X-Forwarded-For", "") or "")
        if forwarded:
            return forwarded.split(",")[0].strip()[:64]
        peer = getattr(request, "remote", None) or ""
        return str(peer)[:64]

    def _locked(self, ip: str) -> int:
        """Seconds of lockout left for ``ip`` (0 = free to try)."""
        entry = self._attempts.get(ip)
        if not entry:
            return 0
        failures, first, locked_until = entry
        now = time.time()
        if locked_until > now:
            return int(locked_until - now)
        if now - first > ATTEMPT_WINDOW:
            self._attempts.pop(ip, None)
        elif failures < self.config.admin_max_attempts:
            return 0
        return 0

    def _record_failure(self, ip: str) -> int:
        now = time.time()
        failures, first, _ = self._attempts.get(ip, (0, now, 0.0))
        if now - first > ATTEMPT_WINDOW:
            failures, first = 0, now
        failures += 1
        locked_until = now + LOCKOUT_SECONDS if failures >= self.config.admin_max_attempts else 0.0
        self._attempts[ip] = (failures, first, locked_until)
        left = max(0, self.config.admin_max_attempts - failures)
        if locked_until:
            LOGGER.warning("admin login locked out %s for %ds after %d attempts",
                           ip or "-", LOCKOUT_SECONDS, failures)
        return left

    def _clear_attempts(self, ip: str) -> None:
        self._attempts.pop(ip, None)

    # ── request helpers ──────────────────────────────────────────────────────
    async def _body(self, request: Any) -> Dict[str, Any]:
        """Accept JSON or a form post; never raise on a malformed body."""
        try:
            data = await request.json()
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        try:
            posted = await request.post()
            return {key: posted.get(key) for key in posted.keys()}
        except Exception:
            return {}

    def _guard(self, request: Any, *, csrf: bool = True) -> Optional[Any]:
        """Return an error response when the request is not allowed, else None."""
        if not self.enabled:
            return _fail("The admin dashboard is not available. Set ADMIN_SECRET in .env "
                         "(the setup wizard generates one).", status=404)
        if not self.authenticated(request):
            return _fail("Not signed in.", status=401)
        if csrf:
            cookie = self._cookie_of(request)
            supplied = str(request.headers.get(CSRF_HEADER, "") or "")
            expected = self.csrf_token(cookie)
            if not supplied or not hmac.compare_digest(expected, supplied):
                return _fail("Missing or stale CSRF token — reload the page and try again.",
                             status=403)
        return None

    def _actor(self, request: Any) -> str:
        """Who to blame in the audit log: the client address, labelled."""
        return f"web:{self._client_ip(request) or 'local'}"

    def _apply(self, request: Any, work: Callable[..., Dict[str, Any]]) -> Any:
        """Run a settings mutation, turning a refusal into a clean 400."""
        try:
            result = work(actor=self._actor(request))
        except SettingsError as exc:
            return _fail(str(exc), status=400)
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("admin action failed")
            return _fail(f"{type(exc).__name__}: {exc}", status=500)
        result = dict(result or {})
        result["ok"] = True
        return _json(result)

    # ── page ─────────────────────────────────────────────────────────────────
    async def handle_page(self, request: Any) -> Any:
        from aiohttp import web

        if not self.enabled:
            raise web.HTTPNotFound(reason="admin dashboard disabled (set ADMIN_SECRET)")
        if not ADMIN_FILE.exists():  # pragma: no cover - packaging problem
            return web.Response(text="<h1>web/admin.html is missing</h1>",
                                content_type="text/html", status=500)
        html = ADMIN_FILE.read_text(encoding="utf-8")
        branding = self.config.branding
        cookie = self._cookie_of(request)
        html = (html
                .replace("__BRAND__", util.escape_html(branding.name)[:64])
                .replace("__TAGLINE__", util.escape_html(branding.tagline)[:120])
                .replace("__CREDIT__", util.escape_html(branding.credit)[:64])
                .replace("__VERSION__", util.escape_html(branding.version)[:24])
                .replace("__PREFIX__", util.escape_html(self.config.prefix)[:8])
                .replace("__ACCENT__", f"#{branding.colour:06X}")
                .replace("__ACCENT2__", f"#{branding.accent:06X}")
                .replace("__BG__", f"#{branding.dark:06X}")
                .replace("__PLUM__", f"#{branding.plum:06X}")
                .replace("__SUCCESS__", f"#{branding.success:06X}")
                .replace("__DANGER__", f"#{branding.danger:06X}")
                .replace("__WARNING__", f"#{branding.warning:06X}")
                .replace("__CSRF__", self.csrf_token(cookie)))
        response = web.Response(text=html, content_type="text/html")
        # The console and dashboard are same-origin neighbours; keep the admin
        # page out of frames and off search engines.
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Robots"] = "noindex, nofollow"
        return response

    async def handle_state(self, request: Any) -> Any:
        """Everything the page needs to decide whether to show the login form.

        Fails closed like every other route here: when the dashboard is disabled
        there is no page to bootstrap, and answering anyway would hand a prober
        the hosting name, the mode and the command prefix for free.
        """
        if not self.enabled:
            return _fail("The admin dashboard is not available. Set ADMIN_SECRET in .env "
                         "(the setup wizard generates one).", status=404)
        signed_in = self.authenticated(request)
        cookie = self._cookie_of(request)
        payload: Dict[str, Any] = {
            "ok": True,
            "enabled": self.enabled,
            "signed_in": signed_in,
            "csrf": self.csrf_token(cookie) if signed_in else "",
            "branding": {
                "name": self.config.branding.name,
                "tagline": self.config.branding.tagline,
                "credit": self.config.branding.credit,
                "version": self.config.branding.version,
                "colour": f"#{self.config.branding.colour:06X}",
                "accent": f"#{self.config.branding.accent:06X}",
            },
            "mode": self.config.mode.value,
            "prefix": self.config.prefix,
            "dashboard_url": f"{self.config.web_console_public_base.rstrip('/')}/dashboard"
                             if self.config.web_console_public_base else "/dashboard",
        }
        if signed_in:
            payload["summary"] = self.settings.summary()
        return _json(payload)

    async def handle_login(self, request: Any) -> Any:
        from aiohttp import web

        if not self.enabled:
            return _fail("The admin dashboard is not available. Set ADMIN_SECRET in .env.",
                         status=404)
        ip = self._client_ip(request)
        locked = self._locked(ip)
        if locked:
            return _fail(f"Too many failed attempts — try again in {locked // 60 + 1} minute(s).",
                         status=429, retry_after=locked)
        body = await self._body(request)
        supplied = str(body.get("secret", "") or "")
        expected = self.config.admin_secret
        if not supplied or not hmac.compare_digest(supplied.strip(), expected):
            left = self._record_failure(ip)
            self.services.audit.record("admin.login", None, target=ip,
                                       detail=f"failed ({left} attempt(s) left)",
                                       success=False)
            message = "That secret is not correct."
            if left <= 0:
                message = (f"Too many failed attempts — locked out for "
                           f"{LOCKOUT_SECONDS // 60} minutes.")
            elif left <= 3:
                message += f" {left} attempt(s) left before a lockout."
            return _fail(message, status=401, attempts_left=max(0, left))

        self._clear_attempts(ip)
        cookie, expires = self.make_session()
        self.services.audit.record("admin.login", None, target=ip,
                                   detail=f"session until {util.relative(expires)}")
        payload = _json({"ok": True, "csrf": self.csrf_token(cookie),
                         "expires": expires, "summary": self.settings.summary()})
        payload.set_cookie(COOKIE_NAME, cookie, max_age=expires - int(time.time()),
                           httponly=True, samesite="Strict",
                           secure=request.scheme == "https", path="/admin")
        LOGGER.info("admin signed in from %s", ip or "-")
        return payload

    async def handle_logout(self, request: Any) -> Any:
        ip = self._client_ip(request)
        self.services.audit.record("admin.logout", None, target=ip, detail="session cleared")
        payload = _json({"ok": True})
        payload.del_cookie(COOKIE_NAME, path="/admin")
        return payload

    # ── settings ─────────────────────────────────────────────────────────────
    async def handle_settings_get(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        payload = self.settings.describe()
        payload["ok"] = True
        payload["csrf"] = self.csrf_token(self._cookie_of(request))
        return _json(payload)

    async def handle_settings_set(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        changes = body.get("changes")
        if not isinstance(changes, dict):
            # A flat {KEY: value} post is accepted too — handier for curl.
            changes = {k: v for k, v in body.items() if k not in ("csrf", "actor")}
        if not changes:
            return _fail("No settings to change.")
        return self._apply(request, lambda actor: self.settings.set_many(changes, actor=actor))

    async def handle_settings_reset(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        group = str(body.get("group", "") or "").strip()
        key = str(body.get("key", "") or "").strip()
        if group:
            return self._apply(request, lambda actor: self.settings.reset_group(group,
                                                                               actor=actor))
        if key:
            return self._apply(request, lambda actor: self.settings.reset(key, actor=actor))
        return _fail("Give either a key or a group to reset.")

    # ── nodes ────────────────────────────────────────────────────────────────
    async def handle_nodes_get(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        return _json({"ok": True, "nodes": self.settings.node_rows(),
                      "fields": [f.as_dict() for f in _node_fields()],
                      "totals": self._node_totals()})

    async def handle_nodes_add(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        fields = body.get("fields") if isinstance(body.get("fields"), dict) else body
        return self._apply(request, lambda actor: self.settings.add_node(fields, actor=actor))

    async def handle_nodes_update(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        name = str(request.match_info.get("name", ""))
        body = await self._body(request)
        fields = body.get("fields") if isinstance(body.get("fields"), dict) else body
        return self._apply(request, lambda actor: self.settings.update_node(name, fields,
                                                                           actor=actor))

    async def handle_nodes_delete(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        name = str(request.match_info.get("name", ""))
        return self._apply(request, lambda actor: self.settings.remove_node(name, actor=actor))

    async def handle_nodes_key(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        name = str(request.match_info.get("name", ""))
        body = await self._body(request)
        key = str(body.get("api_key", "") or "")
        return self._apply(request, lambda actor: self.settings.set_node_api_key(name, key,
                                                                                actor=actor))

    async def handle_nodes_check(self, request: Any) -> Any:
        """Re-probe one node (or all of them) and answer with the fresh state."""
        denied = self._guard(request)
        if denied is not None:
            return denied
        name = str(request.match_info.get("name", ""))
        try:
            result = await self.services.nodes.check(name)
        except Exception as exc:
            return _fail(f"Health check failed: {exc}", status=502)
        return _json({"ok": True, "checked": {k: str(v) for k, v in (result or {}).items()},
                      "nodes": self.settings.node_rows(), "totals": self._node_totals()})

    def _node_totals(self) -> Dict[str, Any]:
        nodes = self.settings.node_rows()
        return {
            "nodes": len(nodes),
            "online": sum(1 for n in nodes if n["status"] == "online"),
            "maintenance": sum(1 for n in nodes if n["maintenance"]),
            "tailscale": sum(1 for n in nodes if n["tailscale"]),
            "servers": sum(int(n.get("servers") or 0) for n in nodes),
        }

    # ── plans ────────────────────────────────────────────────────────────────
    async def handle_plans_get(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        mode = str(request.query.get("mode", "") or "") or self.config.mode.value
        try:
            resolved = HostingMode(mode)
        except ValueError:
            return _fail(f"{mode!r} is not a mode — choose free, invite or paid.")
        return _json({
            "ok": True,
            "mode": resolved.value,
            "active_mode": self.config.mode.value,
            "plans": self.settings.plan_rows(resolved),
            "fields": [f.as_dict() for f in _plan_fields()],
        })

    async def handle_plans_save(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        fields = body.get("fields") if isinstance(body.get("fields"), dict) else body
        mode = body.get("mode") or self.config.mode.value
        index = int(body.get("index") or 0)
        return self._apply(request, lambda actor: self.settings.save_plan(
            fields, mode=mode, index=index, actor=actor))

    async def handle_plans_delete(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        key = str(body.get("key", "") or "")
        mode = body.get("mode") or self.config.mode.value
        return self._apply(request, lambda actor: self.settings.remove_plan(key, mode=mode,
                                                                           actor=actor))

    async def handle_plans_move(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        key = str(body.get("key", "") or "")
        direction = str(body.get("direction", "up") or "up")
        mode = body.get("mode") or self.config.mode.value
        return self._apply(request, lambda actor: self.settings.move_plan(
            key, direction, mode=mode, actor=actor))

    async def handle_plans_seed(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        mode = body.get("mode") or "invite"
        return self._apply(request, lambda actor: self.settings.seed_plans(mode, actor=actor))

    async def handle_mode(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        mode = str(body.get("mode", "") or "")
        seed = body.get("seed", True)
        return self._apply(request, lambda actor: self.settings.set_mode(
            mode, actor=actor, seed=bool(seed)))

    # ── read-only views ──────────────────────────────────────────────────────
    async def handle_overview(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        repo = self.services.repo
        snapshot: Dict[str, Any] = {}
        dashboard = self.dashboard
        if dashboard is not None:
            try:
                snapshot = await dashboard.snapshot()
            except Exception as exc:  # pragma: no cover - best effort
                LOGGER.debug("overview snapshot failed: %s", exc)
        return _json({
            "ok": True,
            "summary": self.settings.summary(),
            "nodes": self.settings.node_rows(),
            "node_totals": self._node_totals(),
            "counts": repo.counts(),
            "cluster": snapshot.get("totals", {}) if snapshot else {},
            "load": snapshot.get("load", {}) if snapshot else {},
            "history": (snapshot.get("history") or [])[-24:] if snapshot else [],
            "recent_audit": self._audit_rows(limit=12),
            "admin": self.status(),
        })

    def _audit_rows(self, *, limit: int = 50, action: str = "") -> List[Dict[str, Any]]:
        try:
            entries = self.services.audit.entries(limit=max(1, min(int(limit), 500)),
                                                  action=action or None)
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.debug("audit read failed: %s", exc)
            return []
        return [dict(entry) for entry in (entries or [])]

    async def handle_audit(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        limit = int(request.query.get("limit", 50) or 50)
        action = str(request.query.get("action", "") or "")
        return _json({"ok": True, "entries": self._audit_rows(limit=limit, action=action)})

    async def handle_users(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        limit = max(1, min(int(request.query.get("limit", 100) or 100), 500))
        rows = self.services.repo.list_users(limit=limit)
        return _json({"ok": True, "users": rows, "count": len(rows)})

    async def handle_servers(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        node = str(request.query.get("node", "") or "")
        rows = self.services.repo.all_servers(node=node or None)
        return _json({"ok": True, "servers": rows, "count": len(rows)})

    async def handle_export(self, request: Any) -> Any:
        """Download the whole effective configuration as a ``.env`` file."""
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        from aiohttp import web

        text = self.settings.export_env_text()
        self.services.audit.record("admin.export", None, target=self._actor(request),
                                   detail=f"{len(text.splitlines())} line(s)")
        name = f"{self.config.branding.name.lower().replace(' ', '-')}-config.env"
        return web.Response(text=text, content_type="text/plain",
                            headers={"Content-Disposition": f'attachment; filename="{name}"',
                                     "Cache-Control": "no-store"})

    async def handle_reload(self, request: Any) -> Any:
        """Re-read the stored settings and ``.env`` from scratch."""
        denied = self._guard(request)
        if denied is not None:
            return denied
        try:
            values = self.settings.load()
        except Exception as exc:
            return _fail(f"Reload failed: {exc}", status=500)
        self.services.audit.record("admin.reload", None, target=self._actor(request),
                                   detail=f"{len(values)} stored value(s)")
        return _json({"ok": True, "values": len(values), "summary": self.settings.summary()})


def _node_fields() -> Tuple[Any, ...]:
    from .settings import NODE_FIELDS

    return NODE_FIELDS


def _plan_fields() -> Tuple[Any, ...]:
    from .settings import PLAN_FIELDS

    return PLAN_FIELDS
