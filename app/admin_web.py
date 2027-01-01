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
import secrets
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
        self._join_tokens: Dict[str, float] = {}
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
            ("POST", "/admin/api/nodes/join-token", self.handle_nodes_join_token),
            ("POST", "/admin/api/nodes/register", self.handle_nodes_register),
            ("GET", "/admin/node-install.sh", self.handle_node_install_script),
            ("GET", "/admin/node-agent.py", self.handle_node_agent_download),
            ("POST", "/admin/api/nodes/{name}", self.handle_nodes_update),
            ("POST", "/admin/api/nodes/{name}/delete", self.handle_nodes_delete),
            ("POST", "/admin/api/nodes/{name}/key", self.handle_nodes_key),
            ("POST", "/admin/api/nodes/{name}/check", self.handle_nodes_check),
            ("GET", "/admin/api/plans", self.handle_plans_get),
            ("POST", "/admin/api/plans", self.handle_plans_save),
            ("POST", "/admin/api/plans/delete", self.handle_plans_delete),
            ("POST", "/admin/api/plans/move", self.handle_plans_move),
            ("POST", "/admin/api/plans/seed", self.handle_plans_seed),
            ("POST", "/admin/api/plans/publish", self.handle_plans_publish),
            ("POST", "/admin/api/mode", self.handle_mode),
            ("GET", "/admin/api/overview", self.handle_overview),
            ("GET", "/admin/api/audit", self.handle_audit),
            ("GET", "/admin/api/users", self.handle_users),
            ("GET", "/admin/api/admins", self.handle_admins_get),
            ("POST", "/admin/api/admins/add", self.handle_admins_add),
            ("POST", "/admin/api/admins/remove", self.handle_admins_remove),
            ("GET", "/admin/api/servers", self.handle_servers),
            ("GET", "/admin/api/embeds", self.handle_embeds_get),
            ("POST", "/admin/api/embeds", self.handle_embeds_save),
            ("POST", "/admin/api/logo", self.handle_logo_upload),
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
                .replace("__ICON__", util.escape_html(branding.icon_url or "")[:300])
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
                "icon_url": self.config.branding.icon_url,
                "footer_logo_url": self.config.branding.footer_logo_url,
                "colour": f"#{self.config.branding.colour:06X}",
                "accent": f"#{self.config.branding.accent:06X}",
            },
            "mode": self.config.mode.value,
            "prefix": self.config.prefix,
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
        supplied_user = body.get("username")
        supplied_pass = str(
            body.get("password") if body.get("password") is not None
            else (body.get("secret") or "")
        )
        expected_user = (getattr(self.config, "admin_username", "") or "admin").strip()
        expected_pass = (getattr(self.config, "admin_password", "") or self.config.admin_secret).strip()
        user_ok = True if supplied_user is None else hmac.compare_digest(str(supplied_user).strip(), expected_user)
        pass_ok = bool(supplied_pass) and bool(expected_pass) and hmac.compare_digest(supplied_pass.strip(), expected_pass)
        if not (user_ok and pass_ok):
            left = self._record_failure(ip)
            self.services.audit.record("admin.login", None, target=ip,
                                       detail=f"failed ({left} attempt(s) left)",
                                       success=False)
            message = "Invalid username or password." if supplied_user is not None else "That secret is not correct."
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
        proto = str(request.headers.get("X-Forwarded-Proto", "") or "").split(",")[0].strip().lower()
        is_https = (request.scheme == "https" or proto == "https"
                    or str(self.config.web_console_public_base or "").startswith("https://"))
        payload.set_cookie(COOKIE_NAME, cookie, max_age=expires - int(time.time()),
                           httponly=True, samesite="Lax",
                           secure=is_https, path="/")
        LOGGER.info("admin signed in from %s", ip or "-")
        return payload

    async def handle_logout(self, request: Any) -> Any:
        ip = self._client_ip(request)
        self.services.audit.record("admin.logout", None, target=ip, detail="session cleared")
        payload = _json({"ok": True})
        payload.del_cookie(COOKIE_NAME, path="/")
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
        resp = self._apply(request, lambda actor: self.settings.add_node(fields, actor=actor))
        if resp.status == 200 and fields.get("name"):
            try:
                await self.services.nodes.check(str(fields["name"]).strip().lower())
            except Exception:
                pass
        return resp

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

    def _prune_join_tokens(self) -> None:
        now = time.time()
        for tok in [k for k, exp in self._join_tokens.items() if exp <= now]:
            self._join_tokens.pop(tok, None)

    def _valid_join_token(self, token: str, *, consume: bool = False) -> bool:
        self._prune_join_tokens()
        tok = str(token or "").strip()
        if not tok or tok not in self._join_tokens:
            return False
        if consume:
            self._join_tokens.pop(tok, None)
        return True

    async def handle_nodes_join_token(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        self._prune_join_tokens()
        token = secrets.token_urlsafe(24)
        self._join_tokens[token] = time.time() + 900.0
        base = self.config.web_console_public_base.rstrip("/")
        if not base:
            scheme = getattr(request, "scheme", "http") or "http"
            host = getattr(request, "host", "") or f"{self.config.web_console_host}:{self.config.web_console_port}"
            base = f"{scheme}://{host}"
        cmd = f"curl -fsSL '{base}/admin/node-install.sh?token={token}' | sudo bash"
        return _json({"ok": True, "token": token, "expires_in": 900, "command": cmd, "base": base})

    async def handle_node_agent_download(self, request: Any) -> Any:
        from aiohttp import web

        token = str(request.query.get("token", "") or "")
        if not self._valid_join_token(token, consume=False):
            return web.Response(text="invalid or expired join token\n", status=403)
        agent_path = Path(__file__).resolve().parent.parent / "agent" / "node_agent.py"
        if not agent_path.exists():
            return web.Response(text="agent/node_agent.py missing\n", status=404)
        return web.Response(text=agent_path.read_text(encoding="utf-8"),
                            content_type="text/x-python")

    async def handle_node_install_script(self, request: Any) -> Any:
        from aiohttp import web

        token = str(request.query.get("token", "") or "")
        if not self._valid_join_token(token, consume=False):
            return web.Response(text="echo 'Invalid or expired join token'; exit 1\n", status=403)
        base = self.config.web_console_public_base.rstrip("/")
        if not base:
            scheme = getattr(request, "scheme", "http") or "http"
            host = getattr(request, "host", "") or f"{self.config.web_console_host}:{self.config.web_console_port}"
            base = f"{scheme}://{host}"
        script = f"""#!/usr/bin/env bash
set -euo pipefail
BASE="{base}"
TOKEN="{token}"
PORT="${{NODE_AGENT_PORT:-8443}}"
NAME="$(hostname -s | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9-')"
[ -n "$NAME" ] || NAME="node-$(date +%s)"

if ! command -v python3 >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then apt-get update -y && apt-get install -y python3 curl;
  elif command -v dnf >/dev/null 2>&1; then dnf install -y python3 curl;
  elif command -v apk >/dev/null 2>&1; then apk add --no-cache python3 curl; fi
fi

mkdir -p /opt/vps-node-agent
curl -fsSL "$BASE/admin/node-agent.py?token=$TOKEN" -o /opt/vps-node-agent/node_agent.py
chmod 700 /opt/vps-node-agent/node_agent.py

KEY="$(python3 /opt/vps-node-agent/node_agent.py --print-key)"
HOST_IP=""
if command -v tailscale >/dev/null 2>&1; then
  HOST_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
fi
if [ -z "$HOST_IP" ]; then
  HOST_IP="$(hostname -I 2>/dev/null | awk '{{print $1}}' || true)"
fi
[ -n "$HOST_IP" ] || HOST_IP="127.0.0.1"

cat >/etc/systemd/system/vps-node-agent.service <<EOF
[Unit]
Description=Hosting node agent ($NAME)
After=network-online.target tailscale.service
Wants=network-online.target

[Service]
Type=simple
Environment=NODE_AGENT_KEY=$KEY
Environment=NODE_AGENT_STRICT_HMAC=true
ExecStart=/usr/bin/python3 /opt/vps-node-agent/node_agent.py --host $HOST_IP --port $PORT --name $NAME --strict-hmac
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now vps-node-agent

PAYLOAD="$(python3 -c "import json,sys; print(json.dumps({{'token':sys.argv[1],'name':sys.argv[2],'host':sys.argv[3],'port':int(sys.argv[4]),'api_key':sys.argv[5]}}))" "$TOKEN" "$NAME" "$HOST_IP" "$PORT" "$KEY")"
curl -fsSL -X POST "$BASE/admin/api/nodes/register" -H "Content-Type: application/json" -d "$PAYLOAD"
echo ""
echo "✅ Node '$NAME' ($HOST_IP:$PORT) connected with strict HMAC-SHA256!"
"""
        return web.Response(text=script, content_type="text/x-shellscript")

    async def handle_nodes_register(self, request: Any) -> Any:
        body = await self._body(request)
        token = str(body.get("token", "") or "")
        if not self._valid_join_token(token, consume=True):
            return _fail("Invalid or expired join token.", status=403)
        name = str(body.get("name", "") or "").strip().lower()
        host = str(body.get("host", "") or "").strip()
        port = int(body.get("port") or 8443)
        api_key = str(body.get("api_key", "") or "").strip()
        if not name or not host or len(api_key) < 16:
            return _fail("name, host and a >=16 char api_key are required.")
        resp = self._apply(request, lambda actor="node-join": self.settings.add_node({
            "name": name,
            "host": host,
            "port": port,
            "driver": "agent",
            "group": str(body.get("group") or "default"),
            "types": str(body.get("types") or "lxc+kvm"),
            "max_servers": int(body.get("max_servers") or 0),
            "region": str(body.get("region") or ""),
            "api_key": api_key,
        }, actor=actor or "node-join"))
        if resp.status == 200:
            try:
                await self.services.nodes.check(name)
            except Exception:
                pass
        return resp

    def _node_totals(self) -> Dict[str, Any]:
        nodes = self.settings.node_rows()
        online_nodes = [n for n in nodes if n["status"] != "offline"]
        n_online = len(online_nodes) or 1
        return {
            "nodes": len(nodes),
            "online": sum(1 for n in nodes if n["status"] == "online"),
            "degraded": sum(1 for n in nodes if n["status"] == "degraded"),
            "offline": sum(1 for n in nodes if n["status"] == "offline"),
            "maintenance": sum(1 for n in nodes if n["maintenance"]),
            "tailscale": sum(1 for n in nodes if n["tailscale"]),
            "servers": sum(int(n.get("servers") or 0) for n in nodes),
            "avg_cpu": round(sum(float(n.get("cpu") or 0) for n in online_nodes) / n_online, 1) if nodes else 0.0,
            "avg_ram": round(sum(float(n.get("ram") or 0) for n in online_nodes) / n_online, 1) if nodes else 0.0,
            "avg_disk": round(sum(float(n.get("disk") or 0) for n in online_nodes) / n_online, 1) if nodes else 0.0,
            "net_in": sum(float(n.get("net_in") or 0) for n in nodes),
            "net_out": sum(float(n.get("net_out") or 0) for n in nodes),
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
            "enabled_tiers": {
                "free": bool(self.config.free_tier_enabled),
                "invite": bool(self.config.invite_plans_enabled),
                "paid": bool(self.config.paid_plans_enabled),
            },
            "plan_channel_id": str(self.config.plan_channel_id or ""),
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

    async def handle_plans_publish(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        raw_cid = str(body.get("channel_id") or self.config.plan_channel_id or "").strip()
        if not raw_cid.isdigit() or int(raw_cid) <= 0:
            return _fail("Set a valid Discord Channel ID to publish plans.")
        cid = int(raw_cid)
        bot = getattr(self.dashboard, "bot", None) if self.dashboard is not None else None
        if bot is None:
            return _fail("Discord bot is not connected right now.", status=503)
        channel = bot.get_channel(cid)
        if channel is None:
            try:
                channel = await bot.fetch_channel(cid)
            except Exception as exc:
                return _fail(f"Could not access channel {cid}: {exc}", status=400)
        mode_name = str(body.get("mode") or self.config.mode.value).lower()
        plan_key = str(body.get("plan_key") or "").strip().lower()
        from . import theme as _theme
        t = _theme.Theme(self.config)
        if mode_name == "free":
            lim = self.config.limits
            card = _theme.embed(
                f"{t.emoji('vps')} Free VPS Tier",
                f"Deploy a free server anytime using `{self.config.prefix}deploy`.",
                "brand", theme=t,
            )
            _theme.add_field(card, "Resources",
                             f"RAM `{lim.ram_mb} MB` • vCPU `{lim.vcpu}` • Disk `{lim.disk_gb} GB` • Ports `{lim.ports}`",
                             False)
        else:
            plans = [p for p in self.settings.plan_rows(HostingMode(mode_name))
                     if not plan_key or p["key"].lower() == plan_key]
            if not plans:
                return _fail("No matching plans found to publish.")
            title = f"{t.emoji('vps')} {plans[0]['name']} Plan" if plan_key else f"{t.emoji('vps')} {mode_name.title()} VPS Plans"
            card = _theme.embed(title, f"Use `{self.config.prefix}deploy` in Discord to get started.", "brand", theme=t)
            for p in plans[:10]:
                cost_txt = f"{p['price']:.2f} {p.get('currency', 'USD')}/{p.get('period_days', 30)}d" if mode_name == "paid" else f"{p['cost']} invite(s)"
                _theme.add_field(
                    card,
                    f"{p['name']} — {cost_txt}",
                    f"RAM `{p['ram_gb']} GB` • vCPU `{p['vcpu']}` • Disk `{p['disk_gb']} GB` • Ports `{p['ports']}` • Servers `{p['max_servers']}`",
                    False,
                )
        try:
            await channel.send(embed=card)
        except Exception as exc:
            return _fail(f"Failed to send to channel {cid}: {exc}", status=400)
        self.services.audit.record("plan.publish", self._actor(request), target=str(cid),
                                   detail=f"{mode_name} {plan_key or 'all'}")
        return _json({"ok": True, "channel_id": str(cid)})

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

    async def handle_admins_get(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        return _json({
            "ok": True,
            "owner_id": str(self.config.owner_id or ""),
            "staff_role_id": str(self.config.staff_role_id or ""),
            "admins": [str(i) for i in self.config.admin_ids if int(i) != int(self.config.owner_id or 0)],
        })

    async def handle_admins_add(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        uid = str(body.get("user_id", "") or "").strip()
        if not uid.isdigit():
            return _fail("Enter a valid numeric Discord User ID.")
        current = [str(i) for i in self.config.admin_ids if int(i) != int(self.config.owner_id or 0)]
        if uid not in current:
            current.append(uid)
        return self._apply(request, lambda actor: self.settings.set_many(
            {"ADMIN_IDS": ",".join(current)}, actor=actor))

    async def handle_admins_remove(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        uid = str(body.get("user_id", "") or "").strip()
        current = [str(i) for i in self.config.admin_ids
                   if int(i) != int(self.config.owner_id or 0) and str(i) != uid]
        return self._apply(request, lambda actor: self.settings.set_many(
            {"ADMIN_IDS": ",".join(current)}, actor=actor))

    async def handle_embeds_get(self, request: Any) -> Any:
        denied = self._guard(request, csrf=False)
        if denied is not None:
            return denied
        from . import theme as _theme
        return _json({"ok": True, "theme": _theme.Theme(self.config).preview_data()})

    async def handle_embeds_save(self, request: Any) -> Any:
        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        changes = body.get("changes") if isinstance(body.get("changes"), dict) else {}
        allowed = {
            "HOSTING_NAME", "HOSTING_TAGLINE", "ICON_URL", "BANNER_URL",
            "BRAND_COLOR", "ACCENT_COLOR", "SUCCESS_COLOR", "DANGER_COLOR",
            "WARNING_COLOR", "INFO_COLOR", "DASHBOARD_COLOR",
            "EMOJI_SUCCESS", "EMOJI_ERROR", "EMOJI_WARNING", "EMOJI_INFO",
            "EMOJI_LOADING", "EMOJI_ONLINE", "EMOJI_OFFLINE", "EMOJI_NODE",
            "EMOJI_VPS", "EMOJI_NETWORK",
        }
        filtered = {str(k).upper(): str(v) for k, v in changes.items() if str(k).upper() in allowed}
        return self._apply(request, lambda actor: self.settings.set_many(filtered, actor=actor))

    async def handle_logo_upload(self, request: Any) -> Any:
        import base64
        import re as _re

        denied = self._guard(request)
        if denied is not None:
            return denied
        body = await self._body(request)
        data_url = str(body.get("data_url") or "").strip()
        m = _re.match(r"^data:image/(png|jpeg|jpg|webp|gif|svg\+xml);base64,([A-Za-z0-9+/=]+)$", data_url)
        if not m:
            return _fail("Upload a valid PNG, JPG, WEBP, GIF, or SVG image.")
        kind, b64 = m.group(1), m.group(2)
        ext = {"jpeg": ".jpg", "jpg": ".jpg", "png": ".png", "webp": ".webp", "gif": ".gif", "svg+xml": ".svg"}[kind]
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception:
            return _fail("Invalid base64 image payload.")
        if not raw or len(raw) > 1024 * 1024:
            return _fail("Logo image must be under 1 MB.")
        data_dir = Path(self.config.data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        for old in data_dir.glob("brand_logo.*"):
            with contextlib.suppress(OSError):
                old.unlink()
        (data_dir / f"brand_logo{ext}").write_bytes(raw)
        logo_url = "/assets/logo"
        return self._apply(
            request,
            lambda actor: self.settings.set_many(
                {"ICON_URL": logo_url, "FOOTER_LOGO_URL": logo_url},
                actor=actor,
            ),
        )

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
