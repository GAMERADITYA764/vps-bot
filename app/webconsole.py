"""
Web console
===========

An optional, self-contained browser terminal for people who do not have an SSH
client.  It is **off by default**; ``WEB_CONSOLE_ENABLED=true`` in ``.env`` turns
it on.

How it works
------------
1. ``WebConsole.issue(server_row)`` mints a single-use token for one server and
   stores it in ``console_tokens`` with an expiry, a use counter and (optionally)
   a hashed PIN.  The Discord button/``!webssh`` command shows the link.
2. The browser loads ``web/console.html`` from this module's HTTP server, types
   the PIN if one was issued, and opens a WebSocket at ``/ws/<token>``.
3. Each line the user sends is executed **inside their own server** through the
   node driver (LXC via ``lxc/incus exec``, KVM via the QEMU guest agent, over
   the Tailscale address of the node).  Output comes back as JSON frames and the
   page renders it with xterm.js.

So the browser never talks to a node directly and never sees a credential: the
token is the only secret, it is short lived, use counted, and bound to a single
server.  Nothing here opens a port on a node.

If :mod:`paramiko` is installed the console upgrades itself to a real
interactive PTY (raw keystrokes, ``top``, ``vim``…).  Without it the console runs
in *line mode*: every command is executed and its output printed, which covers
administration but not full-screen programs.  That fallback is deliberate — the
bot must not require a C-extension to run.

Security
--------
* Token: 32 URL-safe characters, stored hashed-adjacent (the raw value is the
  primary key because the page needs it in the URL, but it is never logged).
* PIN: 6 digits, stored as a :func:`app.util.fingerprint` hash, never returned.
* Password: stored encrypted in the servers table; decrypted only inside the
  request that needs it and never sent to the browser.
* Bind address: ``127.0.0.1`` by default.  Expose it with a reverse proxy and set
  ``WEB_CONSOLE_PUBLIC_URL`` so the link the bot posts is the public one.
* Every console command is written to the audit log.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import theme, util
from .config import Config, Virtualisation
from .models import NodeResult, ServerBlueprint

LOGGER = logging.getLogger("webconsole")

WEB_ROOT = Path(__file__).resolve().parent.parent / "web"
CONSOLE_FILE = WEB_ROOT / "console.html"

#: aiohttp wants typed keys, and ``AppKey`` instances compare by identity, so
#: there has to be exactly one.  It is built on first use because importing
#: aiohttp at module scope would make an optional dependency a hard one.
_APP_KEY: Any = None


def _app_key() -> Any:
    global _APP_KEY
    if _APP_KEY is None:
        from aiohttp import web

        _APP_KEY = web.AppKey("web_console", object)
    return _APP_KEY

TOKEN_MINUTES = 30
MAX_USES = 3
MAX_OUTPUT = 12_000
WS_LIMIT = 64 * 1024


class WebConsole:
    """Token minting plus the aiohttp application that serves the terminal."""

    def __init__(self, services: Any, config: Config) -> None:
        self.services = services
        self.config = config
        self.repo = services.repo
        self._app: Any = None
        self._runner: Any = None
        self._site: Any = None
        self._sessions: Dict[str, "ConsoleSession"] = {}
        self._pin_failures: Dict[str, List[float]] = {}
        self._started = False
        #: The ``/admin`` half of this server, created by :meth:`build_app`.
        self.admin: Any = None
        #: Set by :class:`~app.bot.HostingBot` so ``/api/cluster`` can serve the
        #: exact same snapshot the Discord dashboard renders.
        self.dashboard: Any = None

    # ── state ────────────────────────────────────────────────────────────────
    @property
    def enabled(self) -> bool:
        """On when the console is enabled, or when only the web dashboard is.

        The two share one HTTP server: the dashboard page is read-only and
        harmless, while console links still need a per-server token.
        """
        return bool(self.config.web_console_enabled or self.config.dashboard_web)

    @property
    def base_url(self) -> str:
        if self.config.web_console_public_base:
            return self.config.web_console_public_base.rstrip("/")
        host = self.config.web_console_host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
            try:
                import socket
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.settimeout(0.2)
                    s.connect(("8.8.8.8", 80))
                    detected = s.getsockname()[0]
                    if detected and not detected.startswith("127."):
                        host = detected
            except OSError:
                pass
        return f"http://{host}:{self.config.web_console_port}"

    @property
    def interactive(self) -> bool:
        """True when a real PTY backend is available."""
        try:
            import paramiko  # noqa: F401

            return True
        except Exception:
            return False

    def stats(self) -> Dict[str, Any]:
        admin = self.admin.status() if self.admin is not None else {
            "enabled": bool(self.config.admin_web_enabled and self.config.admin_secret),
            "configured": bool(self.config.admin_secret), "url": "",
        }
        return {
            "enabled": self.enabled,
            "running": self._started,
            "sessions": len(self._sessions),
            "interactive": self.interactive,
            "base_url": self.base_url,
            "admin": admin,
        }

    # ── tokens ───────────────────────────────────────────────────────────────
    async def issue(self, server_row: Dict[str, Any], *,
                    user_id: Optional[int] = None,
                    minutes: int = TOKEN_MINUTES,
                    max_uses: int = MAX_USES) -> Optional[Dict[str, Any]]:
        """Create a console link for one server.  Returns ``None`` when disabled."""
        if not self.enabled:
            return None
        blueprint = ServerBlueprint.from_row(server_row)
        node = self.services.cluster.get(blueprint.node)
        raw = util.generate_token(32)
        pin = util.generate_pin(6) if self.config.web_console_pin else ""
        now = util.utcnow()
        expires = now + timedelta(minutes=max(1, int(minutes)))
        record = {
            "token": raw,
            "user_id": str(user_id or blueprint.owner_id),
            "server": blueprint.name,
            "host": node.host if node else blueprint.node,
            "port": int(blueprint.ssh_port or 22),
            "username": blueprint.ssh_user or "root",
            "password": "",  # never stored in the token table
            "pin_hash": util.fingerprint(pin, length=64) if pin else "",
            "created_at": now,
            "expires_at": expires,
            "uses": 0,
            "max_uses": max(1, int(max_uses)),
            "unlock_keys": [],
        }
        await util.run_blocking(self.repo.save_console_token, record)
        self.services.audit.record("console.token", None, target=blueprint.name,
                                   detail=f"user={record['user_id']} minutes={minutes}")
        return {
            "url": f"{self.base_url}/console/{raw}",
            "token": raw,
            "pin": pin,
            "server": blueprint.name,
            "expires_in": max(1, int(minutes)),
            "max_uses": record["max_uses"],
            "interactive": self.interactive,
        }

    async def revoke(self, token: str) -> bool:
        if token in self._sessions:
            await self._sessions[token].close("revoked")
        await util.run_blocking(self.repo.delete_console_token, token)
        return True

    async def purge(self) -> int:
        """Drop expired tokens (called by the janitor loop)."""
        removed = await util.run_blocking(self.repo.purge_console_tokens)
        now = time_monotonic()
        for token, session in list(self._sessions.items()):
            if session.expires_at < now:
                await session.close("expired")
        return int(removed or 0)

    async def _lookup(self, token: str) -> Optional[Dict[str, Any]]:
        row = await util.run_blocking(self.repo.console_token, token)
        if not row:
            return None
        expires = util.parse_iso(row.get("expires_at"))
        if expires is not None and expires <= util.utcnow():
            await util.run_blocking(self.repo.delete_console_token, token)
            return None
        if int(row.get("uses", 0) or 0) >= int(row.get("max_uses", MAX_USES) or MAX_USES):
            return None
        return row

    async def _consume(self, token: str) -> None:
        await util.run_blocking(
            self.repo.db.write,
            "UPDATE console_tokens SET uses = uses + 1 WHERE token = ?", (token,),
        )

    # ── server row for a token ───────────────────────────────────────────────
    async def _server(self, name: str) -> Optional[Dict[str, Any]]:
        row = await util.run_blocking(self.repo.server, name)
        if row is None:
            return None
        return dict(row)

    def _is_https(self, request: Any) -> bool:
        proto = str(request.headers.get("X-Forwarded-Proto", "") or "").split(",")[0].strip().lower()
        return (
            getattr(request, "scheme", "http") == "https"
            or proto == "https"
            or str(self.config.web_console_public_base or "").startswith("https://")
        )

    def _same_origin(self, request: Any) -> bool:
        origin = str(request.headers.get("Origin", "") or "").strip()
        if not origin:
            return True
        from urllib.parse import urlparse
        parsed = urlparse(origin)
        host = str(getattr(request, "host", "") or "").strip().lower()
        pub = urlparse(str(self.config.web_console_public_base or "")).netloc.lower()
        return bool(parsed.netloc and parsed.netloc.lower() in (host, pub))

    # ── HTTP application ─────────────────────────────────────────────────────
    def build_app(self) -> Any:
        """Create the aiohttp application (imported lazily so aiohttp is optional)."""
        from aiohttp import web

        @web.middleware
        async def _security_headers(request: Any, handler: Any) -> Any:
            is_api = request.path.startswith(("/api/", "/admin/api/"))
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                if is_api and exc.status >= 400 and "application/json" not in (exc.content_type or ""):
                    response = _json({"ok": False, "error": exc.reason or f"HTTP {exc.status}"}, status=exc.status)
                else:
                    raise
            except Exception as exc:
                if is_api:
                    LOGGER.exception("Unhandled API error on %s", request.path)
                    response = _json({"ok": False, "error": "Internal server error"}, status=500)
                else:
                    raise
            if not getattr(response, "prepared", False):
                response.headers.setdefault("X-Content-Type-Options", "nosniff")
                response.headers.setdefault("X-Frame-Options", "DENY")
                response.headers.setdefault("Referrer-Policy", "no-referrer")
                response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
                if request.path.startswith(("/api/", "/auth/", "/admin/api/")):
                    response.headers.setdefault("Cache-Control", "no-store")
            return response

        app = web.Application(client_max_size=2 * 1024 * 1024, middlewares=[_security_headers])
        app[_app_key()] = self
        # The admin dashboard rides on the same server: one port, one TLS story,
        # and the operator only has to open one firewall rule.
        from .admin_web import AdminWeb

        self.admin = AdminWeb(self.services, self.config)
        self.admin.dashboard = self.dashboard
        self.admin.mount(app)
        app.router.add_get("/", self._handle_portal_page)
        app.router.add_get("/panel", self._handle_portal_page)
        app.router.add_get("/assets/logo", self._handle_logo_asset)
        app.router.add_get("/auth/discord", self._handle_discord_login)
        app.router.add_get("/auth/discord/callback", self._handle_discord_callback)
        app.router.add_post("/auth/logout", self._handle_member_logout)
        app.router.add_get("/api/me", self._handle_me_api)
        app.router.add_post("/api/me/servers/{name}/{action}", self._handle_me_server_action)
        app.router.add_get("/healthz", self._handle_health)
        app.router.add_get("/api/cluster", self._handle_cluster_api)
        app.router.add_get("/api/cluster/stream", self._handle_cluster_stream)
        app.router.add_get("/api/cluster/nodes/{name}", self._handle_cluster_node_api)
        app.router.add_get("/console/{token}", self._handle_console)
        app.router.add_get("/api/session/{token}", self._handle_session)
        app.router.add_post("/api/unlock/{token}", self._handle_unlock)
        app.router.add_post("/api/exec/{token}", self._handle_exec)
        app.router.add_get("/ws/{token}", self._handle_ws)
        app.on_shutdown.append(self._on_shutdown)
        return app

    async def start(self) -> bool:
        if not self.enabled or self._started:
            return False
        try:
            from aiohttp import web
        except ImportError:
            LOGGER.warning("aiohttp is not installed — the web console stays disabled")
            return False
        self._app = self.build_app()
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.config.web_console_host,
                                 self.config.web_console_port)
        try:
            await self._site.start()
        except OSError as exc:
            LOGGER.error("web console could not bind %s:%s — %s",
                         self.config.web_console_host, self.config.web_console_port, exc)
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None
            self._site = None
            return False
        self._started = True
        LOGGER.info("web console listening on %s:%s (%s)", self.config.web_console_host,
                    self.config.web_console_port,
                    "interactive PTY" if self.interactive else "line mode")
        return True

    async def stop(self) -> None:
        for session in list(self._sessions.values()):
            await session.close("shutdown")
        self._sessions.clear()
        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
        self._runner = None
        self._site = None
        self._app = None
        self._started = False

    async def _on_shutdown(self, app: Any) -> None:
        for session in list(self._sessions.values()):
            await session.close("shutdown")

    # ── handlers ─────────────────────────────────────────────────────────────
    def _member_signing_key(self) -> bytes:
        raw = self.config.secret_key or self.config.admin_secret or "member-portal-fallback"
        return raw.encode("utf-8")

    def _sign_member(self, user_id: str, username: str, exp: int) -> str:
        import hmac as _hmac
        payload = f"{user_id}:{username}:{exp}"
        sig = _hmac.new(self._member_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{user_id}|{username}|{exp}|{sig}"

    def _read_member(self, request: Any) -> Optional[Dict[str, str]]:
        import hmac as _hmac
        raw = str(request.cookies.get("member_session", "") or "")
        parts = raw.split("|")
        if len(parts) != 4:
            return None
        uid, uname, exp_s, sig = parts
        try:
            exp = int(exp_s)
        except ValueError:
            return None
        if exp <= int(time.time()):
            return None
        expected = _hmac.new(
            self._member_signing_key(), f"{uid}:{uname}:{exp}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not _hmac.compare_digest(sig, expected):
            return None
        return {"id": uid, "username": uname}

    async def _handle_portal_page(self, request: Any) -> Any:
        from aiohttp import web

        page = WEB_ROOT / "portal.html"
        if not page.exists():
            return web.Response(text="<h1>web/portal.html is missing</h1>",
                                content_type="text/html", status=500)
        branding = self.config.branding
        html = (page.read_text(encoding="utf-8")
                .replace("__BRAND__", util.escape_html(branding.name)[:64])
                .replace("__TAGLINE__", util.escape_html(branding.tagline)[:120])
                .replace("__CREDIT__", util.escape_html(branding.credit)[:64])
                .replace("__ICON__", util.escape_html(branding.icon_url or "")[:300])
                .replace("__FOOTER_LOGO__", util.escape_html(branding.footer_logo_url or branding.icon_url or "")[:300])
                .replace("__PREFIX__", util.escape_html(self.config.prefix)[:8])
                .replace("__ACCENT__", f"#{branding.colour:06X}")
                .replace("__ACCENT2__", f"#{branding.accent:06X}"))
        return web.Response(text=html, content_type="text/html")

    async def _handle_logo_asset(self, request: Any) -> Any:
        from aiohttp import web

        data_dir = Path(self.config.data_dir)
        mime_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
        }
        for ext, ctype in mime_map.items():
            candidate = data_dir / f"brand_logo{ext}"
            if candidate.is_file():
                resp = web.Response(body=candidate.read_bytes(), content_type=ctype)
                resp.headers["Cache-Control"] = "public, max-age=300"
                return resp
        raise web.HTTPNotFound(text="no logo uploaded")

    def _oauth_base(self, request: Any) -> str:
        base = self.config.web_console_public_base.rstrip("/")
        if base:
            return base
        scheme = getattr(request, "scheme", "http") or "http"
        host = getattr(request, "host", "") or f"{self.config.web_console_host}:{self.config.web_console_port}"
        return f"{scheme}://{host}"

    async def _handle_discord_login(self, request: Any) -> Any:
        from aiohttp import web
        import urllib.parse

        cid = self.config.discord_client_id.strip()
        csec = self.config.discord_client_secret.strip()
        if not cid or not csec:
            raise web.HTTPFound("/?error=oauth_not_configured")
        state = secrets.token_urlsafe(16)
        redirect_uri = f"{self._oauth_base(request)}/auth/discord/callback"
        params = urllib.parse.urlencode({
            "client_id": cid,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "identify",
            "state": state,
        })
        resp = web.HTTPFound(f"https://discord.com/oauth2/authorize?{params}")
        resp.set_cookie("oauth_state", state, max_age=300, httponly=True,
                        samesite="Lax", secure=self._is_https(request), path="/")
        raise resp

    async def _handle_discord_callback(self, request: Any) -> Any:
        from aiohttp import web
        import aiohttp

        code = str(request.query.get("code", "") or "")
        state = str(request.query.get("state", "") or "")
        expected_state = str(request.cookies.get("oauth_state", "") or "")
        if not code or not state or not expected_state or not hmac.compare_digest(state, expected_state):
            return web.Response(text="Invalid OAuth2 state", status=400)
        cid = self.config.discord_client_id.strip()
        csec = self.config.discord_client_secret.strip()
        redirect_uri = f"{self._oauth_base(request)}/auth/discord/callback"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
            tok_res = await http.post("https://discord.com/api/oauth2/token", data={
                "client_id": cid,
                "client_secret": csec,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
            })
            if tok_res.status != 200:
                err_body = (await tok_res.text())[:400]
                LOGGER.warning("Discord OAuth2 token exchange failed: HTTP %s %s", tok_res.status, err_body)
                return web.Response(text="Discord token exchange failed", status=400)
            tok_data = await tok_res.json()
            access = tok_data.get("access_token", "")
            me_res = await http.get("https://discord.com/api/users/@me",
                                    headers={"Authorization": f"Bearer {access}"})
            if me_res.status != 200:
                err_body = (await me_res.text())[:400]
                LOGGER.warning("Discord OAuth2 /users/@me failed: HTTP %s %s", me_res.status, err_body)
                return web.Response(text="Could not fetch Discord profile", status=400)
            me = await me_res.json()
        uid = str(me.get("id") or "")
        uname = str(me.get("global_name") or me.get("username") or uid).replace("|", "")
        exp = int(time.time()) + 86400 * 7
        resp = web.HTTPFound("/")
        resp.del_cookie("oauth_state", path="/")
        resp.set_cookie("member_session", self._sign_member(uid, uname, exp),
                        max_age=86400 * 7, httponly=True, samesite="Lax",
                        secure=self._is_https(request), path="/")
        raise resp

    async def _handle_member_logout(self, request: Any) -> Any:
        if not self._same_origin(request):
            return _json({"ok": False, "error": "Cross-origin request blocked"}, status=403)
        resp = _json({"ok": True})
        resp.del_cookie("member_session", path="/")
        return resp

    async def _handle_me_api(self, request: Any) -> Any:
        oauth_ready = bool(self.config.discord_client_id.strip() and self.config.discord_client_secret.strip())
        member = self._read_member(request)
        if member is None:
            return _json({"ok": True, "authenticated": False, "oauth_configured": oauth_ready})
        uid = member["id"]
        ent = await util.run_blocking(self.services.entitlements.for_user, uid)
        rows = await util.run_blocking(self.services.repo.servers_of, uid)
        servers = [
            {
                "name": r.get("name"),
                "kind": r.get("kind"),
                "status": r.get("status"),
                "os": r.get("os"),
                "ram_mb": r.get("ram_mb"),
                "vcpu": r.get("vcpu"),
                "disk_gb": r.get("disk_gb"),
            }
            for r in rows
        ]
        return _json({
            "ok": True,
            "authenticated": True,
            "oauth_configured": oauth_ready,
            "user": member,
            "entitlement": {
                "plan": ent.plan.name,
                "max_servers": ent.max_servers,
                "ram_mb": ent.ram_mb,
                "vcpu": ent.vcpu,
                "disk_gb": ent.disk_gb,
                "ports": ent.ports,
            },
            "servers": servers,
        })

    async def _handle_me_server_action(self, request: Any) -> Any:
        if not self._same_origin(request):
            return _json({"ok": False, "error": "Cross-origin request blocked"}, status=403)
        member = self._read_member(request)
        if member is None:
            return _json({"ok": False, "error": "Not signed in"}, status=401)
        name = str(request.match_info.get("name", "")).strip()
        action = str(request.match_info.get("action", "")).strip().lower()
        if action not in ("start", "stop", "restart"):
            return _json({"ok": False, "error": "Unsupported action"}, status=400)
        srv = await util.run_blocking(self.services.repo.server, name)
        if not srv or str(srv.get("user_id")) != str(member["id"]):
            return _json({"ok": False, "error": "Server not found"}, status=404)
        result = await self.services.servers.power(srv, action, actor=member["id"])
        return _json({"ok": bool(result.ok), "message": result.message, "error": "" if result.ok else result.detail})

    async def _handle_index(self, request: Any) -> Any:
        from aiohttp import web

        card = theme.embed(
            f"🌐 {self.config.branding.name} • web console",
            "Open a console link from Discord — the button **Web SSH** on your server panel, "
            f"or `{self.config.prefix}webssh`.\n\n"
            "-# Links are single server, short lived and use counted.",
            "vault", theme=theme.Theme(self.config), thumbnail=False,
        )
        body = _json_card(card)
        return web.Response(text=body, content_type="application/json")

    async def _handle_index_html(self, request: Any) -> Any:  # pragma: no cover
        from aiohttp import web

        return web.Response(text="see /dashboard", content_type="text/plain")

    async def _handle_health(self, request: Any) -> Any:
        from aiohttp import web

        return _json({
            "ok": True,
            "service": self.config.branding.name,
            "console": self.stats(),
            "cluster": {
                "nodes": len(self.services.cluster),
                "online": self.services.cluster.online_count,
            },
        })

    async def _cluster_payload(self) -> Dict[str, Any]:
        if self.dashboard is not None:
            with contextlib.suppress(Exception):
                return await self.dashboard.snapshot()
        cluster = self.services.cluster
        overview = await util.run_blocking(self.services.nodes.overview)
        all_servers = await util.run_blocking(self.services.repo.all_servers)
        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for srv in all_servers:
            nkey = str(srv.get("node") or "")
            by_node.setdefault(nkey, []).append({
                "name": str(srv.get("name") or ""),
                "kind": str(srv.get("kind") or "lxc"),
                "status": str(srv.get("status") or "unknown"),
                "os": str(srv.get("os") or ""),
                "ram_mb": int(srv.get("ram_mb") or 0),
                "vcpu": int(srv.get("vcpu") or 0),
                "disk_gb": int(srv.get("disk_gb") or 0),
            })
        return {
            "branding": {
                "name": self.config.branding.name,
                "tagline": self.config.branding.tagline,
                "version": self.config.branding.version,
                "credit": self.config.branding.credit,
                "colours": {key: f"#{value:06X}"
                            for key, value in theme.Theme(self.config).colours.items()},
            },
            "mode": {"value": self.config.mode.value, "label": self.config.mode.label,
                     "emoji": self.config.mode.emoji},
            "maintenance_mode": bool(self.config.maintenance_mode),
            "maintenance_reason": self.config.maintenance_reason,
            "nodes": [{
                "name": node.name, "host": node.host, "status": node.status.value,
                "online": node.online, "usable": node.usable,
                "latency_ms": round(node.latency_ms, 1), "driver": node.driver,
                "region": node.region, "group": node.group,
                "types": [t.value for t in node.types], "tailscale": node.is_tailscale,
                "servers": node.servers, "lxc": node.lxc_servers, "kvm": node.kvm_servers,
                "max_servers": node.max_servers,
                "capacity_left": node.capacity_left if node.max_servers else None,
                "maintenance": self.services.nodes.is_maintenance(node.name),
                "cpu": round(float(node.load.cpu or 0), 1),
                "ram": round(float(node.load.ram or 0), 1),
                "ram_used_mb": int(node.load.ram_used_mb or 0),
                "ram_total_mb": int(node.load.ram_total_mb or 0),
                "disk": round(float(node.load.disk or 0), 1),
                "disk_used_gb": round(float(node.load.disk_used_gb or 0), 1),
                "disk_total_gb": round(float(node.load.disk_total_gb or 0), 1),
                "net_in": round(float(node.load.net_in or 0), 1),
                "net_out": round(float(node.load.net_out or 0), 1),
                "uptime": util.format_duration(node.load.uptime_seconds),
                "checked_at": node.checked_at.isoformat() if node.checked_at else None,
                "note": node.note,
                "active_servers": by_node.get(node.name, []),
            } for node in cluster.nodes],
            "totals": {
                "online": int(overview.get("online", 0)),
                "nodes": int(overview.get("total_nodes", 0)),
                "servers": int(overview.get("servers", 0)),
                "running": int(overview.get("running", 0)),
                "suspended": int(overview.get("suspended", 0)),
                "users": int(overview.get("users", 0)),
                "forwards": int(overview.get("forwards", 0)),
                "capacity": cluster.total_capacity,
            },
            "load": {"cpu": float(overview.get("average_cpu", 0) or 0),
                     "ram": float(overview.get("average_ram", 0) or 0),
                     "disk": float(overview.get("average_disk", 0) or 0)},
            "tailscale_coverage": float(overview.get("tailscale_coverage", 0) or 0),
            "simulated": bool(overview.get("simulated")),
            "checks_run": int(overview.get("checks_run", 0) or 0),
            "last_check": overview.get("last_check"),
            "health_line": overview.get("health_line") or cluster.health_line(),
            "bot": {"uptime_seconds": (util.utcnow() - self.services.started_at).total_seconds(),
                    "gateway_ms": 0.0, "guilds": 0, "users": 0, "commands": 0},
            "history": [],
            "dashboard": {"posts": 0, "repairs": 0, "refresh": self.config.dashboard_refresh,
                          "channel_id": 0, "message_id": 0},
            "generated_at": util.utcnow().isoformat(timespec="seconds"),
        }

    def _require_admin_api(self, request: Any) -> Optional[Any]:
        from aiohttp import web

        if self.admin is None or not self.admin.enabled:
            return web.json_response({"ok": False, "error": "Admin dashboard is not configured."},
                                     status=403)
        if not self.admin.authenticated(request):
            return web.json_response({"ok": False, "error": "Admin sign-in required."},
                                     status=401)
        return None

    async def _handle_cluster_api(self, request: Any) -> Any:
        """The live cluster as JSON — private to signed-in admins."""
        from aiohttp import web

        if not self.config.dashboard_web:
            raise web.HTTPForbidden(text="the web dashboard is disabled")
        denied = self._require_admin_api(request)
        if denied is not None:
            return denied
        return _json(await self._cluster_payload())

    async def _handle_cluster_stream(self, request: Any) -> Any:
        """Real-time Server-Sent Events (SSE) stream of cluster snapshots (admin only)."""
        from aiohttp import web

        if not self.config.dashboard_web:
            raise web.HTTPForbidden(text="the web dashboard is disabled")
        denied = self._require_admin_api(request)
        if denied is not None:
            return denied
        response = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        try:
            while True:
                payload = await self._cluster_payload()
                data = f"data: {json.dumps(payload, default=str)}\n\n".encode("utf-8")
                await response.write(data)
                await asyncio.sleep(2.5)
        except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
            pass
        return response

    async def _handle_cluster_node_api(self, request: Any) -> Any:
        """Detailed live metrics and active VPS list for a single node."""
        from aiohttp import web

        if not self.config.dashboard_web:
            raise web.HTTPForbidden(text="the web dashboard is disabled")
        denied = self._require_admin_api(request)
        if denied is not None:
            return denied
        name = str(request.match_info.get("name", "")).strip().lower()
        payload = await self._cluster_payload()
        for node in payload.get("nodes", []):
            if str(node.get("name", "")).lower() == name:
                return _json({"ok": True, "node": node, "generated_at": payload.get("generated_at")})
        return web.json_response({"ok": False, "error": f"Unknown node {name!r}"}, status=404)

    async def _handle_dashboard_page(self, request: Any) -> Any:
        from aiohttp import web

        if not self.config.dashboard_web:
            raise web.HTTPForbidden(text="the web dashboard is disabled "
                                          "(DASHBOARD_WEB=false)")
        if self.admin is None or not self.admin.enabled or not self.admin.authenticated(request):
            raise web.HTTPFound("/admin")
        page = WEB_ROOT / "dashboard.html"
        if not page.exists():
            return web.Response(text="<h1>web/dashboard.html is missing</h1>",
                                content_type="text/html", status=500)
        html = page.read_text(encoding="utf-8")
        branding = self.config.branding
        html = (html
                .replace("__BRAND__", util.escape_html(branding.name)[:64])
                .replace("__TAGLINE__", util.escape_html(branding.tagline)[:120])
                .replace("__CREDIT__", util.escape_html(branding.credit)[:64])
                .replace("__ICON__", util.escape_html(branding.icon_url or "")[:300])
                .replace("__VERSION__", util.escape_html(branding.version)[:24])
                .replace("__PREFIX__", util.escape_html(self.config.prefix)[:8])
                .replace("__ACCENT__", f"#{branding.colour:06X}")
                .replace("__ACCENT2__", f"#{branding.accent:06X}")
                .replace("__BG__", f"#{branding.dark:06X}"))
        return web.Response(text=html, content_type="text/html")

    async def _handle_console(self, request: Any) -> Any:
        from aiohttp import web

        token = str(request.match_info.get("token", ""))
        row = await self._lookup(token)
        if row is None:
            return web.Response(text=_expired_page(self.config), content_type="text/html",
                                status=410)
        if not CONSOLE_FILE.exists():
            return web.Response(text="<h1>console.html is missing from web/</h1>",
                                content_type="text/html", status=500)
        html = CONSOLE_FILE.read_text(encoding="utf-8")
        html = (html
                .replace("__TOKEN__", token)
                .replace("__SERVER__", util.escape_html(str(row.get("server", "")))[:64])
                .replace("__BRAND__", util.escape_html(self.config.branding.name)[:64])
                .replace("__CREDIT__", util.escape_html(self.config.branding.credit)[:64])
                .replace("__PIN__", "true" if row.get("pin_hash") else "false")
                .replace("__MODE__", "interactive" if self.interactive else "line")
                .replace("__ACCENT__", f"#{self.config.branding.colour:06X}"))
        return web.Response(text=html, content_type="text/html")

    async def _handle_session(self, request: Any) -> Any:
        from aiohttp import web

        token = str(request.match_info.get("token", ""))
        row = await self._lookup(token)
        if row is None:
            return _json({"ok": False, "error": "expired"}, status=410)
        unlocked = token in self._sessions and self._sessions[token].unlocked
        return _json({
            "ok": True,
            "server": str(row.get("server", "")),
            "node": str(row.get("host", "")),
            "needs_pin": bool(row.get("pin_hash")) and not unlocked,
            "uses_left": max(0, int(row.get("max_uses", MAX_USES)) - int(row.get("uses", 0))),
            "expires_in": _seconds_left(row.get("expires_at")),
            "interactive": self.interactive,
        })

    async def _handle_unlock(self, request: Any) -> Any:
        from aiohttp import web

        token = str(request.match_info.get("token", ""))
        row = await self._lookup(token)
        if row is None:
            return _json({"ok": False, "error": "expired"}, status=410)
        if not row.get("pin_hash"):
            return _json({"ok": True, "unlocked": True})
        now = time.monotonic()
        ip = str(getattr(request, "remote", "") or "-")
        bucket_key = f"{util.fingerprint(token)}:{ip}"
        recent = [t for t in self._pin_failures.get(bucket_key, []) if now - t < 300]
        if len(recent) >= 5:
            return _json({"ok": False, "error": "too many failed PIN attempts — try again later"}, status=429)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        supplied = str((payload or {}).get("pin", "")).strip()
        if not supplied:
            return _json({"ok": False, "error": "pin required"}, status=400)
        expected = str(row["pin_hash"])
        if not hmac.compare_digest(util.fingerprint(supplied, length=64), expected):
            recent.append(now)
            self._pin_failures[bucket_key] = recent
            self.services.audit.record("console.pin_fail", None, target=str(row.get("server")),
                                       detail=f"token={util.fingerprint(token)}")
            return _json({"ok": False, "error": "wrong pin"}, status=403)
        self._pin_failures.pop(bucket_key, None)
        session = self._sessions.get(token) or ConsoleSession(self, token, row)
        session.unlocked = True
        self._sessions[token] = session
        return _json({"ok": True, "unlocked": True})

    async def _handle_exec(self, request: Any) -> Any:
        """One-shot REST execution (used when WebSockets are unavailable)."""
        from aiohttp import web

        token = str(request.match_info.get("token", ""))
        row = await self._lookup(token)
        if row is None:
            return _json({"ok": False, "error": "expired"}, status=410)
        if row.get("pin_hash") and not (token in self._sessions
                                        and self._sessions[token].unlocked):
            return _json({"ok": False, "error": "locked"}, status=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        command = str((payload or {}).get("command", "")).strip()
        if not command:
            return _json({"ok": False, "error": "command required"}, status=400)
        if len(command) > 4000:
            return _json({"ok": False, "error": "command too long"}, status=413)
        session = self._sessions.setdefault(token, ConsoleSession(self, token, row))
        result = await session.run(command)
        await self._consume(token)
        return _json({
            "ok": result.ok,
            "output": util.truncate(result.stdout or result.stderr or result.detail,
                                    MAX_OUTPUT),
            "code": result.code,
            "seconds": round(result.seconds, 2),
            "uses_left": max(0, int(row.get("max_uses", MAX_USES)) - int(row.get("uses", 0)) - 1),
        })

    async def _handle_ws(self, request: Any) -> Any:
        from aiohttp import web

        if not self._same_origin(request):
            raise web.HTTPForbidden(text="cross-origin websocket blocked")
        token = str(request.match_info.get("token", ""))
        row = await self._lookup(token)
        if row is None:
            raise web.HTTPGone(text="console link expired")
        socket = web.WebSocketResponse(max_msg_size=WS_LIMIT, heartbeat=25.0,
                                       autoping=True)
        await socket.prepare(request)
        session = self._sessions.setdefault(token, ConsoleSession(self, token, row))
        session.attach(socket)
        await session.hello()
        try:
            async for message in socket:
                if message.type == web.WSMsgType.TEXT:
                    await session.handle_text(message.data)
                elif message.type == web.WSMsgType.BINARY and self.interactive:
                    await session.handle_binary(message.data)
                elif message.type in (web.WSMsgType.ERROR, web.WSMsgType.CLOSE):
                    break
        finally:
            session.detach(socket)
        return socket


class ConsoleSession:
    """One open browser terminal bound to one token."""

    def __init__(self, console: WebConsole, token: str, row: Dict[str, Any]) -> None:
        self.console = console
        self.token = token
        self.row = row
        self.server = str(row.get("server", ""))
        self.host = str(row.get("host", ""))
        self.port = int(row.get("port", 22) or 22)
        self.username = str(row.get("username") or "root")
        self.unlocked = not bool(row.get("pin_hash"))
        self.expires_at = time_monotonic() + max(60, _seconds_left(row.get("expires_at")))
        self.sockets: List[Any] = []
        self._pty: Any = None
        self._cwd = "~"
        self._history: List[str] = []
        self._lock = asyncio.Lock()

    # ── plumbing ─────────────────────────────────────────────────────────────
    def attach(self, socket: Any) -> None:
        if socket not in self.sockets:
            self.sockets.append(socket)

    def detach(self, socket: Any) -> None:
        with contextlib.suppress(ValueError):
            self.sockets.remove(socket)
        if not self.sockets and self._pty is not None:
            asyncio.ensure_future(self.close("idle"))

    async def close(self, reason: str = "") -> None:
        for socket in list(self.sockets):
            with contextlib.suppress(Exception):
                await socket.send_json({"type": "closed", "reason": reason})
            with contextlib.suppress(Exception):
                await socket.close()
        self.sockets.clear()
        if self._pty is not None:
            with contextlib.suppress(Exception):
                self._pty.close()
            self._pty = None
        self.console._sessions.pop(self.token, None)

    async def send(self, payload: Dict[str, Any]) -> None:
        payload.setdefault("type", "output")
        for socket in list(self.sockets):
            with contextlib.suppress(Exception):
                await socket.send_json(payload)

    async def hello(self) -> None:
        config = self.console.config
        await self.send({
            "type": "hello",
            "server": self.server,
            "node": self.host,
            "unlocked": self.unlocked,
            "interactive": self.console.interactive,
            "brand": config.branding.name,
            "credit": config.branding.credit,
            "version": config.branding.version,
            "seconds_left": int(max(0, self.expires_at - time_monotonic())),
            "banner": (f"{config.branding.name} web console • {self.server} on {self.host}\n"
                       f"{'interactive PTY' if self.console.interactive else 'line mode'} — "
                       f"type a command and press Enter.\n"
                       f"{config.branding.credit}\n"),
        })
        if not self.unlocked:
            await self.send({"type": "locked", "prompt": "Enter the PIN from Discord:"})

    # ── execution ────────────────────────────────────────────────────────────
    async def run(self, command: str) -> Any:
        """Execute ``command`` inside the server through its node driver."""
        services = self.console.services
        row = await self.console._server(self.server)
        if row is None:
            return NodeResult.failure(f"{self.server} no longer exists")
        node = services.cluster.get(row.get("node") or "")
        if node is None:
            return NodeResult.failure(f"node {row.get('node')} is not configured")
        driver = services.cluster.driver_for(node)
        kind = Virtualisation(str(row.get("type") or "lxc"))
        if str(row.get("state") or "").lower() != "running":
            # `detail` is a read-only property derived from the message, so a
            # failure is built with NodeResult.failure() — passing detail= here
            # raised a TypeError and showed the member a blank console.
            return NodeResult.failure(
                f"{self.server} is {row.get('state')} — start it from Discord first."
            )
        async with self._lock:
            result = await driver.execute(row["name"], command, kind, timeout=60)
        services.audit.record("console.exec", None, target=row["name"],
                              detail=f"{util.truncate(command, 120)} -> {result.code}")
        return result

    async def handle_text(self, data: str) -> None:
        try:
            payload = json.loads(data)
        except (ValueError, TypeError):
            payload = {"type": "input", "data": data}
        kind = str(payload.get("type", "input"))
        if kind in ("ping", "heartbeat"):
            await self.send({"type": "pong"})
            return
        if kind == "exit":
            await self.close("user")
            return
        if kind == "resize":
            with contextlib.suppress(Exception):
                self._pty_resize(int(payload.get("cols", 80)), int(payload.get("rows", 24)))
            return
        if kind == "unlock":
            pin = str(payload.get("pin", "")).strip()
            expected = str(self.row.get("pin_hash", ""))
            if not expected or hmac.compare_digest(util.fingerprint(pin, length=64), expected):
                self.unlocked = True
                await self.send({"type": "unlocked", "data": f"\r\n{self._prompt()}"})
            else:
                await self.send({"type": "error", "data": "Wrong PIN. Ask for a new link."})
            return
        if kind != "input":
            return
        if not self.unlocked:
            await self.send({"type": "locked", "prompt": "Enter the PIN from Discord:"})
            return
        command = str(payload.get("data", "")).strip()
        if not command:
            await self.send({"type": "prompt", "data": self._prompt()})
            return
        if len(command) > 4000:
            await self.send({"type": "error", "data": "Command too long (4000 characters max)."})
            return
        self._history.append(command)
        self._history = self._history[-50:]
        builtins = await self._builtin(command)
        if builtins is not None:
            await self.send({"type": "output", "data": builtins})
            await self.send({"type": "prompt", "data": self._prompt()})
            return
        await self.send({"type": "busy", "data": f"\r\n{util.truncate(command, 200)}\r\n"})
        result = await self.run(command)
        body = result.stdout or ""
        if result.stderr:
            body += ("\n" if body else "") + result.stderr
        if not result.ok and not body.strip():
            body = result.detail or f"exit {result.code}"
        if result.code not in (0, None) and result.ok:
            body += f"\n(exit {result.code})"
        await self.console._consume(self.token)
        await self.send({"type": "output",
                         "data": util.truncate(body, MAX_OUTPUT).replace("\n", "\r\n")})
        await self.send({"type": "prompt", "data": self._prompt()})

    async def handle_binary(self, data: bytes) -> None:
        """Raw keystrokes — only meaningful with a PTY backend."""
        if self._pty is None or not self.unlocked:
            return
        with contextlib.suppress(Exception):
            self._pty.send(data)

    async def _builtin(self, command: str) -> Optional[str]:
        """A few conveniences handled without touching the server."""
        parts = command.split()
        head = parts[0].lower()
        if head in ("help", "?"):
            config = self.console.config
            return (
                "\r\nConsole commands handled here:\r\n"
                "  help        this list\r\n"
                "  clear       clear the screen\r\n"
                "  server      which server and node this is\r\n"
                "  time        remaining link lifetime\r\n"
                "  exit        close the console\r\n"
                "\r\nEverything else runs inside your server.\r\n"
                f"{config.branding.credit}\r\n"
            )
        if head == "clear":
            return "\x1b[2J\x1b[H"
        if head == "server":
            return (f"\r\nserver : {self.server}\r\nnode   : {self.host}:{self.port}\r\n"
                    f"user   : {self.username}\r\nmode   : "
                    f"{'interactive PTY' if self.console.interactive else 'line'}\r\n")
        if head == "time":
            left = int(max(0, self.expires_at - time_monotonic()))
            return f"\r\nThis link is valid for another {util.format_duration(left)}.\r\n"
        return None

    def _prompt(self) -> str:
        return f"{self.username}@{self.server}:{self._cwd}$ "

    def _pty_resize(self, cols: int, rows: int) -> None:
        with contextlib.suppress(Exception):
            self._pty.resize(cols, rows)


# ── helpers ──────────────────────────────────────────────────────────────────
def _json(data: Any = None, **kwargs: Any) -> Any:
    """``web.json_response`` with :func:`json_dumps` as its encoder.

    Every JSON answer in this module goes through here, so a ``datetime`` from
    the cluster or a ``Path`` from the config can never turn a 200 into a 500.
    """
    from aiohttp import web

    return web.json_response(data, dumps=json_dumps, **kwargs)


def json_dumps(payload: Any) -> str:
    """``json.dumps`` that tolerates the odd ``datetime`` / ``Path`` / enum.

    The cluster hands back real ``datetime`` objects for ``last_check`` and the
    history rows, which the stock encoder refuses.  Serialising them as strings
    is exactly what the dashboard's JavaScript expects.
    """
    return json.dumps(payload, default=str, ensure_ascii=False)


def time_monotonic() -> float:
    import time

    return time.monotonic()


def _seconds_left(expires_at: Any) -> int:
    when = util.parse_iso(expires_at)
    if when is None:
        return 0
    return int((when - util.utcnow()).total_seconds())


def _json_card(card: Any) -> str:
    fields = [{"name": field.name, "value": field.value} for field in card.fields]
    return json.dumps({
        "ok": True,
        "title": card.title or "",
        "description": card.description or "",
        "fields": fields,
        "footer": card.footer.text if card.footer else "",
    }, indent=2, ensure_ascii=False)


def _expired_page(config: Config) -> str:
    colour = f"#{config.branding.colour:06X}"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Console link expired</title>
<style>
 body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#1e1f22;
      color:#dbdee1;font:15px/1.6 ui-sans-serif,system-ui,"Segoe UI",Roboto,sans-serif}}
 .card{{max-width:34rem;padding:2rem;border:1px solid #2b2d31;border-radius:14px;
        background:#2b2d31;box-shadow:0 12px 40px rgba(0,0,0,.45);border-top:3px solid {colour}}}
 h1{{margin:0 0 .4rem;font-size:1.25rem}}
 code{{background:#1e1f22;padding:.15rem .4rem;border-radius:5px}}
 .foot{{margin-top:1.4rem;color:#949ba4;font-size:.8rem}}
</style></head><body><div class="card">
<h1>🔒 This console link is finished</h1>
<p>Console links are single server, short lived and use counted, so this one has
expired, been used up, or been revoked.</p>
<p>Open a fresh one from Discord: the <strong>Web SSH</strong> button on your server
panel, or <code>{config.prefix}webssh</code>.</p>
<div class="foot">{config.branding.name} v{config.branding.version} • {config.branding.credit}</div>
</div></body></html>"""
