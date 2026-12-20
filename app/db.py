"""
Persistence
===========

A single SQLite database holds everything the hosting needs to remember:
servers, entitlements, invites, port forwards, audit entries and usage history.

Design choices
--------------
* **WAL + one writer.**  ``journal_mode=WAL`` lets readers run concurrently
  while :func:`write` serialises mutations through a single connection guarded
  by a lock.  SQLite is perfectly adequate for a few hundred servers and it
  removes an entire class of "the database was down" failure modes.
* **Rows are dicts.**  ``sqlite3.Row`` is converted to a plain ``dict`` at the
  boundary so callers never deal with cursor objects, and JSON columns are
  decoded automatically.
* **Schema versioning.**  ``PRAGMA user_version`` drives :func:`migrate`, so an
  upgrade adds columns without throwing away data.
* **No secrets in the clear.**  Passwords are stored as :class:`~app.util.SecretBox`
  blobs; the database file itself is chmod'd ``0600``.

Everything here is synchronous; call it through :func:`app.util.run_blocking`
from async code.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from . import util
from .config import Config, HostingMode, NodeStatus, Virtualisation

LOGGER = logging.getLogger("db")

SCHEMA_VERSION = 4

#: Columns that hold JSON and are decoded on read.
JSON_COLUMNS = frozenset({
    "specs", "tags", "network", "labels", "history", "extras", "meta",
    "shared_with", "suspension_history", "allowed_types",
})

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id        TEXT PRIMARY KEY,
    username       TEXT NOT NULL DEFAULT '',
    plan_key       TEXT NOT NULL DEFAULT '',
    mode           TEXT NOT NULL DEFAULT 'free',
    invites_total  INTEGER NOT NULL DEFAULT 0,
    invites_left   INTEGER NOT NULL DEFAULT 0,
    invites_bonus  INTEGER NOT NULL DEFAULT 0,
    port_slots     INTEGER NOT NULL DEFAULT 0,
    max_servers    INTEGER NOT NULL DEFAULT 0,
    staff          INTEGER NOT NULL DEFAULT 0,
    banned         INTEGER NOT NULL DEFAULT 0,
    joined_at      TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    meta           TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_users_plan ON users(plan_key);

CREATE TABLE IF NOT EXISTS invites (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    inviter_id   TEXT NOT NULL,
    invitee_id   TEXT NOT NULL,
    guild_id     TEXT NOT NULL DEFAULT '',
    code         TEXT NOT NULL DEFAULT '',
    left         INTEGER NOT NULL DEFAULT 0,
    bonus_awarded INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    UNIQUE(inviter_id, invitee_id)
);
CREATE INDEX IF NOT EXISTS idx_invites_inviter ON invites(inviter_id);
CREATE INDEX IF NOT EXISTS idx_invites_invitee ON invites(invitee_id);

CREATE TABLE IF NOT EXISTS servers (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL UNIQUE,
    user_id        TEXT NOT NULL,
    node           TEXT NOT NULL,
    type           TEXT NOT NULL DEFAULT 'lxc',
    os             TEXT NOT NULL DEFAULT '',
    ram_mb         INTEGER NOT NULL DEFAULT 1024,
    vcpu           INTEGER NOT NULL DEFAULT 1,
    disk_gb        INTEGER NOT NULL DEFAULT 10,
    ipv4           TEXT NOT NULL DEFAULT '',
    ipv6           TEXT NOT NULL DEFAULT '',
    ssh_port       INTEGER NOT NULL DEFAULT 0,
    ssh_user       TEXT NOT NULL DEFAULT 'root',
    password       TEXT NOT NULL DEFAULT '',
    state          TEXT NOT NULL DEFAULT 'building',
    suspended      INTEGER NOT NULL DEFAULT 0,
    plan_key       TEXT NOT NULL DEFAULT '',
    expires_at     TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    last_boot      TEXT,
    shared_with    TEXT NOT NULL DEFAULT '[]',
    suspension_history TEXT NOT NULL DEFAULT '[]',
    network        TEXT NOT NULL DEFAULT '{}',
    labels         TEXT NOT NULL DEFAULT '{}',
    meta           TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_servers_user ON servers(user_id);
CREATE INDEX IF NOT EXISTS idx_servers_node ON servers(node);
CREATE INDEX IF NOT EXISTS idx_servers_state ON servers(state);

CREATE TABLE IF NOT EXISTS forwards (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    server      TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    guest_port  INTEGER NOT NULL,
    host_port   INTEGER NOT NULL,
    protocol    TEXT NOT NULL DEFAULT 'both',
    node        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    UNIQUE(server, guest_port, protocol)
);
CREATE INDEX IF NOT EXISTS idx_forwards_server ON forwards(server);
CREATE INDEX IF NOT EXISTS idx_forwards_user ON forwards(user_id);

CREATE TABLE IF NOT EXISTS node_health (
    name        TEXT PRIMARY KEY,
    status      TEXT NOT NULL DEFAULT 'unknown',
    failures    INTEGER NOT NULL DEFAULT 0,
    latency_ms  REAL NOT NULL DEFAULT 0,
    load        TEXT NOT NULL DEFAULT '{}',
    checked_at  TEXT,
    since       TEXT,
    note        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    action     TEXT NOT NULL,
    actor      TEXT NOT NULL DEFAULT '',
    target     TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    guild      TEXT NOT NULL DEFAULT '',
    success    INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_log(actor);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action);

CREATE TABLE IF NOT EXISTS snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    scope      TEXT NOT NULL,          -- 'server:<name>' or 'node:<name>' or 'cluster'
    cpu        REAL NOT NULL DEFAULT 0,
    ram        REAL NOT NULL DEFAULT 0,
    disk       REAL NOT NULL DEFAULT 0,
    net_in     REAL NOT NULL DEFAULT 0,
    net_out    REAL NOT NULL DEFAULT 0,
    servers    INTEGER NOT NULL DEFAULT 0,
    extra      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_snapshots_scope ON snapshots(scope, ts);

CREATE TABLE IF NOT EXISTS cooldowns (
    key        TEXT PRIMARY KEY,
    until      REAL NOT NULL,
    reason     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS console_tokens (
    token      TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    server     TEXT NOT NULL DEFAULT '',
    host       TEXT NOT NULL DEFAULT '',
    port       INTEGER NOT NULL DEFAULT 22,
    username   TEXT NOT NULL DEFAULT 'root',
    password   TEXT NOT NULL DEFAULT '',
    pin_hash   TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    uses       INTEGER NOT NULL DEFAULT 0,
    max_uses   INTEGER NOT NULL DEFAULT 3,
    unlock_keys TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_console_user ON console_tokens(user_id);

CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,
    plan_key    TEXT NOT NULL,
    mode        TEXT NOT NULL DEFAULT 'paid',
    amount      REAL NOT NULL DEFAULT 0,
    currency    TEXT NOT NULL DEFAULT 'USD',
    period_days INTEGER NOT NULL DEFAULT 30,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending|paid|expired|refunded
    reference   TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    paid_at     TEXT,
    expires_at  TEXT,
    meta        TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, status);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
);
"""

_MIGRATIONS: Dict[int, Sequence[str]] = {
    2: (
        "ALTER TABLE servers ADD COLUMN plan_key TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE users ADD COLUMN invites_bonus INTEGER NOT NULL DEFAULT 0",
    ),
    3: (
        "ALTER TABLE servers ADD COLUMN last_boot TEXT",
        "CREATE TABLE IF NOT EXISTS orders ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, plan_key TEXT NOT NULL,"
        "mode TEXT NOT NULL DEFAULT 'paid', amount REAL NOT NULL DEFAULT 0,"
        "currency TEXT NOT NULL DEFAULT 'USD', period_days INTEGER NOT NULL DEFAULT 30,"
        "status TEXT NOT NULL DEFAULT 'pending', reference TEXT NOT NULL DEFAULT '',"
        "created_at TEXT NOT NULL, paid_at TEXT, expires_at TEXT, meta TEXT NOT NULL DEFAULT '{}')",
    ),
    4: (
        # Dashboard-owned configuration: .env now carries only the bot and the
        # web console, everything else an admin edits is stored here.
        "CREATE TABLE IF NOT EXISTS settings ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '',"
        "updated_at TEXT NOT NULL, updated_by TEXT NOT NULL DEFAULT '')",
    ),
}


class DatabaseError(RuntimeError):
    """Raised when the database cannot be opened or a statement fails hard."""


class Database:
    """Thread-safe SQLite facade.

    Usage::

        db = Database(config)
        db.init()
        row = db.one("SELECT * FROM users WHERE user_id = ?", (user_id,))
        db.write("INSERT INTO users (...) VALUES (...)", (...))
    """

    def __init__(self, config: Optional[Config] = None, *, path: Optional[Path] = None) -> None:
        self.config = config
        self.path = Path(path) if path else (
            config.database_path if config else Path("data/hosting.db")
        )
        self._lock = threading.RLock()
        self._writer: Optional[sqlite3.Connection] = None
        self._local = threading.local()
        self._initialised = False
        self._write_count = 0

    # ── connections ──────────────────────────────────────────────────────────
    def _connect(self, *, write: bool = False) -> sqlite3.Connection:
        util.ensure_dir(self.path.parent, mode=0o700)
        conn = sqlite3.connect(
            str(self.path),
            timeout=30.0,
            isolation_level=None,          # autocommit; explicit transactions below
            check_same_thread=False,
            detect_types=0,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        if write:
            conn.execute("PRAGMA wal_autocheckpoint=1000")
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)
        return conn

    @contextmanager
    def cursor(self, *, write: bool = False) -> Iterator[sqlite3.Cursor]:
        """Borrow a cursor. Writers share one serialised connection."""
        if write:
            with self._lock:
                if self._writer is None:
                    self._writer = self._connect(write=True)
                try:
                    yield self._writer.cursor()
                except sqlite3.Error:
                    with contextlib.suppress(sqlite3.Error):
                        self._writer.rollback()
                    raise
        else:
            conn = getattr(self._local, "reader", None)
            if conn is None:
                conn = self._connect()
                self._local.reader = conn
            yield conn.cursor()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Cursor]:
        """An explicit write transaction (``BEGIN IMMEDIATE`` … ``COMMIT``)."""
        with self._lock:
            if self._writer is None:
                self._writer = self._connect(write=True)
            self._writer.execute("BEGIN IMMEDIATE")
            try:
                yield self._writer.cursor()
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    self._writer.execute("ROLLBACK")
                raise
            else:
                self._writer.execute("COMMIT")

    # ── lifecycle ────────────────────────────────────────────────────────────
    def init(self) -> None:
        """Create the schema and run pending migrations. Idempotent."""
        with self._lock:
            if self._initialised:
                return
            if not self.path.parent.exists():
                util.ensure_dir(self.path.parent, mode=0o700)
            conn = self._connect(write=True)
            self._writer = conn
            try:
                conn.executescript(SCHEMA)
                version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
                if version == 0:
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                else:
                    self._migrate(conn, version)
                self._initialised = True
                LOGGER.info("Database ready at %s (schema v%s)", self.path,
                            conn.execute("PRAGMA user_version").fetchone()[0])
            finally:
                pass

    def _migrate(self, conn: sqlite3.Connection, version: int) -> None:
        existing = {row[1] for row in conn.execute("PRAGMA table_info(servers)")}
        for target in range(version + 1, SCHEMA_VERSION + 1):
            for statement in _MIGRATIONS.get(target, ()):
                try:
                    conn.execute(statement)
                except sqlite3.OperationalError as exc:
                    # "duplicate column name" means the migration already ran.
                    if "duplicate column" not in str(exc).lower():
                        LOGGER.warning("Migration v%s statement failed: %s", target, exc)
            conn.execute(f"PRAGMA user_version = {target}")
            LOGGER.info("Migrated database to schema v%s", target)
        del existing

    def close(self) -> None:
        with self._lock:
            for conn in (self._writer, getattr(self._local, "reader", None)):
                if conn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        conn.close()
            self._writer = None
            self._local.reader = None
            self._initialised = False

    def backup(self, destination: Optional[Path] = None) -> Optional[Path]:
        """Copy the database using the SQLite online-backup API."""
        if not self._initialised:
            self.init()
        target = destination or self.path.with_suffix(f".backup-{int(time.time())}.db")
        util.ensure_dir(Path(target).parent, mode=0o700)
        with self._lock:
            try:
                source = self._writer or self._connect(write=True)
                dest = sqlite3.connect(str(target))
                with dest:
                    source.backup(dest)
                dest.close()
                util.restrict_file(target)
                LOGGER.info("Database backed up to %s", target)
                return Path(target)
            except sqlite3.Error as exc:
                LOGGER.error("Backup failed: %s", exc)
                return None

    def prune_backups(self, keep: int = 5) -> int:
        """Delete all but the newest ``keep`` backups; returns how many went."""
        backups = sorted(self.path.parent.glob("hosting.backup-*.db"),
                         key=lambda p: p.stat().st_mtime, reverse=True)
        removed = 0
        for stale in backups[max(0, keep):]:
            for suffix in ("", "-wal", "-shm"):
                with contextlib.suppress(OSError):
                    Path(str(stale) + suffix).unlink()
                    removed += 1
        return removed

    # ── query helpers ────────────────────────────────────────────────────────
    def all(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute(sql, tuple(params))
            return [_decode(row) for row in cur.fetchall()]

    def one(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
            return _decode(row) if row else None

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        with self.cursor() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
            return row[0] if row and row[0] is not None else default

    def write(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Execute one statement and return ``lastrowid`` (or rowcount)."""
        if not self._initialised:
            self.init()
        with self.cursor(write=True) as cur:
            cur.execute(sql, tuple(params))
            self._write_count += 1
            return int(cur.lastrowid or cur.rowcount or 0)

    def write_many(self, sql: str, rows: Iterable[Sequence[Any]]) -> int:
        if not self._initialised:
            self.init()
        with self.cursor(write=True) as cur:
            cur.executemany(sql, [tuple(row) for row in rows])
            self._write_count += cur.rowcount or 0
            return cur.rowcount or 0

    def execute_script(self, script: str) -> None:
        if not self._initialised:
            self.init()
        with self.cursor(write=True) as cur:
            cur.executescript(script)

    # ── settings ─────────────────────────────────────────────────────────────
    def get_setting(self, key: str, default: Any = None) -> Any:
        value = self.scalar("SELECT value FROM meta WHERE key = ?", (key,))
        if value is None:
            return default
        with contextlib.suppress(ValueError, TypeError):
            return json.loads(value)
        return value

    def set_setting(self, key: str, value: Any) -> None:
        payload = value if isinstance(value, str) else json.dumps(value, default=str)
        self.write(
            """INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                              updated_at = excluded.updated_at""",
            (key, payload, _now()),
        )

    def settings(self) -> Dict[str, Any]:
        return {row["key"]: row["value"] for row in self.all("SELECT key, value FROM meta")}

    # ── dashboard-owned configuration ────────────────────────────────────────
    # ``meta`` holds runtime bookkeeping (dashboard message ids, brand
    # sequences).  The ``settings`` table holds *configuration* an administrator
    # changed through the web or Discord dashboard: plans, nodes, limits,
    # branding.  Keeping them apart means a settings wipe never loses a
    # deployment record, and every row can say who changed it and when.
    def config_values(self) -> Dict[str, str]:
        return {row["key"]: row["value"] for row in self.all("SELECT key, value FROM settings")}

    def config_rows(self) -> List[Dict[str, Any]]:
        return self.all("SELECT key, value, updated_at, updated_by FROM settings ORDER BY key")

    def config_value(self, key: str, default: str = "") -> str:
        value = self.scalar("SELECT value FROM settings WHERE key = ?", (key,))
        return default if value is None else str(value)

    def config_write(self, key: str, value: Any, *, actor: str = "") -> None:
        self.write(
            """INSERT INTO settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                              updated_at = excluded.updated_at,
                                              updated_by = excluded.updated_by""",
            (str(key), "" if value is None else str(value), _now(), str(actor)),
        )

    def config_delete(self, key: str) -> bool:
        return bool(self.write("DELETE FROM settings WHERE key = ?", (str(key),)))

    # ── stats ────────────────────────────────────────────────────────────────
    def counts(self) -> Dict[str, int]:
        """Headline numbers for the status embed."""
        out = {
            "servers": int(self.scalar("SELECT COUNT(*) FROM servers", default=0) or 0),
            "running": int(self.scalar(
                "SELECT COUNT(*) FROM servers WHERE state = 'running'", default=0) or 0),
            "suspended": int(self.scalar(
                "SELECT COUNT(*) FROM servers WHERE suspended = 1", default=0) or 0),
            "users": int(self.scalar("SELECT COUNT(*) FROM users", default=0) or 0),
            "forwards": int(self.scalar("SELECT COUNT(*) FROM forwards", default=0) or 0),
        }
        for row in self.all("SELECT node, COUNT(*) AS n FROM servers GROUP BY node"):
            out[f"node:{row['node']}"] = int(row["n"])
        for row in self.all("SELECT type, COUNT(*) AS n FROM servers GROUP BY type"):
            out[f"type:{row['type']}"] = int(row["n"])
        return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decode(row: sqlite3.Row) -> Dict[str, Any]:
    """``sqlite3.Row`` -> ``dict`` with JSON columns expanded."""
    data = {key: row[key] for key in row.keys()}
    for key in JSON_COLUMNS & data.keys():
        value = data[key]
        if isinstance(value, str) and value[:1] in ("{", "["):
            with contextlib.suppress(ValueError):
                data[key] = json.loads(value)
    return data


def _dumps(value: Any) -> str:
    if isinstance(value, str):
        return value
    return util.json_dumps(value if value is not None else {})


# ═════════════════════════════════════════════════════════════════════════════
# Repository: the typed API the rest of the bot uses
# ═════════════════════════════════════════════════════════════════════════════


class Repository:
    """Typed data access on top of :class:`Database`.

    Every method is synchronous and safe to call from
    :func:`~app.util.run_blocking`.  Rows come back as plain dicts with the
    same keys as the tables, plus a few derived conveniences.
    """

    def __init__(self, db: Database, config: Optional[Config] = None) -> None:
        self.db = db
        self.config = config
        self.db.init()

    # ── passthroughs ─────────────────────────────────────────────────────────
    def counts(self) -> Dict[str, int]:
        """Headline numbers for the status embed (see :meth:`Database.counts`)."""
        return self.db.counts()

    def settings(self) -> Dict[str, Any]:
        return self.db.settings()

    # ── dashboard-owned configuration (see ``Database.config_*``) ────────────
    def config_values(self) -> Dict[str, str]:
        return self.db.config_values()

    def config_rows(self) -> List[Dict[str, Any]]:
        return self.db.config_rows()

    def config_write(self, key: str, value: Any, *, actor: str = "") -> None:
        self.db.config_write(key, value, actor=actor)

    def config_delete(self, key: str) -> bool:
        return self.db.config_delete(key)

    def set_setting(self, key: str, value: Any) -> None:
        """Store one operator/runtime setting (dashboard message id, …)."""
        self.db.set_setting(key, value)

    def setting(self, key: str, default: Any = None) -> Any:
        """Read one setting back, decoding JSON when it was stored that way."""
        raw = self.db.settings().get(key)
        if raw is None:
            return default
        return util.json_loads(raw, default) if isinstance(raw, str) and raw[:1] in "[{" \
            else raw

    # ── users & entitlements ─────────────────────────────────────────────────
    def user(self, user_id: Any) -> Dict[str, Any]:
        row = self.db.one("SELECT * FROM users WHERE user_id = ?", (str(user_id),))
        if row:
            return row
        now = _now()
        self.db.write(
            """INSERT OR IGNORE INTO users
               (user_id, username, plan_key, mode, invites_left, port_slots, max_servers,
                staff, joined_at, created_at, updated_at, meta)
               VALUES (?, '', ?, ?, ?, ?, ?, 0, ?, ?, ?, '{}')""",
            (
                str(user_id),
                self.config.fallback_plan.key if self.config else "free",
                self.config.mode.value if self.config else HostingMode.FREE.value,
                self.config.starting_invites if self.config else 0,
                self.config.limits.ports if self.config else 0,
                self.config.limits.max_servers_per_user if self.config else 1,
                now, now, now,
            ),
        )
        return self.db.one("SELECT * FROM users WHERE user_id = ?", (str(user_id),)) or {}

    def touch_user(self, user_id: Any, *, username: str = "") -> None:
        fields = ["updated_at = ?"]
        params: List[Any] = [_now()]
        if username:
            fields.append("username = ?")
            params.append(username[:64])
        params.append(str(user_id))
        self.db.write(f"UPDATE users SET {', '.join(fields)} WHERE user_id = ?", tuple(params))

    def update_user(self, user_id: Any, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "username", "plan_key", "mode", "invites_total", "invites_left",
            "invites_bonus", "port_slots", "max_servers", "staff", "banned", "meta",
        }
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = ?")
            params.append(_dumps(value) if key == "meta" else value)
        if not sets:
            return
        sets.append("updated_at = ?")
        params.append(_now())
        params.append(str(user_id))
        self.db.write(f"UPDATE users SET {', '.join(sets)} WHERE user_id = ?", tuple(params))

    def set_plan(self, user_id: Any, plan_key: str, *, mode: Optional[str] = None) -> None:
        self.db.write(
            "UPDATE users SET plan_key = ?, mode = COALESCE(?, mode), updated_at = ? WHERE user_id = ?",
            (plan_key, mode, _now(), str(user_id)),
        )

    def list_users(self, *, limit: int = 100) -> List[Dict[str, Any]]:
        return self.db.all("SELECT * FROM users ORDER BY created_at DESC LIMIT ?", (limit,))

    # ── invites ──────────────────────────────────────────────────────────────
    def add_invite(self, inviter: Any, invitee: Any, guild: Any = "", code: str = "") -> bool:
        now = _now()
        try:
            with self.db.transaction() as cur:
                cur.execute(
                    """INSERT OR IGNORE INTO invites
                       (inviter_id, invitee_id, guild_id, code, left, created_at)
                       VALUES (?, ?, ?, ?, 0, ?)""",
                    (str(inviter), str(invitee), str(guild or ""), code, now),
                )
                if cur.rowcount == 0:
                    return False
                # The inviter may never have spoken to the bot — they invited
                # somebody from another client, or the row was lost in a restore.
                # An UPDATE against a missing row matches nothing, so the invite
                # would be recorded in `invites` and silently missing from the
                # balance.  Create the row with the same defaults `user()` uses.
                cur.execute(
                    """INSERT OR IGNORE INTO users
                       (user_id, username, plan_key, mode, invites_left, port_slots,
                        max_servers, staff, joined_at, created_at, updated_at, meta)
                       VALUES (?, '', ?, ?, ?, ?, ?, 0, ?, ?, ?, '{}')""",
                    (
                        str(inviter),
                        self.config.fallback_plan.key if self.config else "free",
                        self.config.mode.value if self.config else HostingMode.FREE.value,
                        self.config.starting_invites if self.config else 0,
                        self.config.limits.ports if self.config else 0,
                        self.config.limits.max_servers_per_user if self.config else 1,
                        now, now, now,
                    ),
                )
                cur.execute(
                    """UPDATE users SET invites_total = invites_total + 1,
                                        invites_left = invites_left + 1,
                                        updated_at = ?
                       WHERE user_id = ?""",
                    (now, str(inviter)),
                )
            return True
        except sqlite3.Error as exc:
            LOGGER.error("add_invite failed: %s", exc)
            return False

    def inviter_of(self, invitee: Any) -> str:
        """Who invited this member (``""`` when the pair is not recorded)."""
        row = self.db.one(
            "SELECT inviter_id FROM invites WHERE invitee_id = ? LIMIT 1", (str(invitee),))
        return str(row["inviter_id"]) if row else ""

    def remove_invite(self, inviter: Any, invitee: Any) -> bool:
        """A member left: take one invite back (never below zero)."""
        now = _now()
        with self.db.transaction() as cur:
            cur.execute(
                "DELETE FROM invites WHERE inviter_id = ? AND invitee_id = ?",
                (str(inviter), str(invitee)),
            )
            if cur.rowcount == 0:
                return False
            cur.execute(
                """UPDATE users
                   SET invites_total = MAX(0, invites_total - 1),
                       invites_left  = MAX(0, invites_left - 1),
                       updated_at = ?
                   WHERE user_id = ?""",
                (now, str(inviter)),
            )
        return True

    def invites_by(self, inviter: Any) -> List[Dict[str, Any]]:
        return self.db.all(
            "SELECT * FROM invites WHERE inviter_id = ? ORDER BY created_at DESC",
            (str(inviter),),
        )

    def invite_leaders(self, *, limit: int = 10) -> List[Dict[str, Any]]:
        return self.db.all(
            """SELECT user_id, username, invites_total, invites_left, invites_bonus
               FROM users ORDER BY invites_total DESC, invites_left DESC LIMIT ?""",
            (limit,),
        )

    def spend_invites(self, user_id: Any, amount: int) -> bool:
        """Deduct ``amount`` invites atomically; ``False`` when the balance is short."""
        if amount <= 0:
            return True
        with self.db.transaction() as cur:
            cur.execute(
                "SELECT invites_left FROM users WHERE user_id = ?", (str(user_id),)
            )
            row = cur.fetchone()
            if row is None or int(row[0] or 0) < amount:
                return False
            cur.execute(
                """UPDATE users SET invites_left = invites_left - ?, updated_at = ?
                   WHERE user_id = ?""",
                (amount, _now(), str(user_id)),
            )
        return True

    def refund_invites(self, user_id: Any, amount: int) -> None:
        if amount <= 0:
            return
        self.db.write(
            """UPDATE users SET invites_left = invites_left + ?,
                                invites_total = invites_total + ?,
                                updated_at = ? WHERE user_id = ?""",
            (amount, amount, _now(), str(user_id)),
        )

    # ── servers ──────────────────────────────────────────────────────────────
    def create_server(self, server: Dict[str, Any]) -> int:
        now = _now()
        return int(self.db.write(
            """INSERT INTO servers
               (name, user_id, node, type, os, ram_mb, vcpu, disk_gb, ipv4, ipv6,
                ssh_port, ssh_user, password, state, suspended, plan_key, expires_at,
                created_at, updated_at, shared_with, suspension_history, network, labels, meta)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                server["name"], str(server["user_id"]), server.get("node", ""),
                str(server.get("type", Virtualisation.LXC.value)),
                server.get("os", ""), int(server.get("ram_mb", 1024)),
                int(server.get("vcpu", 1)), int(server.get("disk_gb", 10)),
                server.get("ipv4", ""), server.get("ipv6", ""),
                int(server.get("ssh_port", 0) or 0), server.get("ssh_user", "root"),
                server.get("password", ""), server.get("state", "building"),
                1 if server.get("suspended") else 0, server.get("plan_key", ""),
                util.to_iso(server.get("expires_at")), now, now,
                _dumps(server.get("shared_with") or []),
                _dumps(server.get("suspension_history") or []),
                _dumps(server.get("network") or {}),
                _dumps(server.get("labels") or {}),
                _dumps(server.get("meta") or {}),
            ),
        ))

    def server(self, name: Any) -> Optional[Dict[str, Any]]:
        return self.db.one("SELECT * FROM servers WHERE name = ?", (str(name),))

    def server_by_id(self, server_id: Any) -> Optional[Dict[str, Any]]:
        return self.db.one("SELECT * FROM servers WHERE id = ?", (int(server_id),))

    def servers_of(self, user_id: Any, *, include_shared: bool = True) -> List[Dict[str, Any]]:
        rows = self.db.all(
            "SELECT * FROM servers WHERE user_id = ? ORDER BY created_at", (str(user_id),)
        )
        if include_shared:
            shared = self.db.all("SELECT * FROM servers WHERE user_id != ? ORDER BY created_at",
                                 (str(user_id),))
            rows.extend(row for row in shared if str(user_id) in (row.get("shared_with") or []))
        return rows

    def all_servers(self, *, node: Optional[str] = None,
                    limit: int = 500) -> List[Dict[str, Any]]:
        if node:
            return self.db.all(
                "SELECT * FROM servers WHERE node = ? ORDER BY created_at DESC LIMIT ?",
                (node, limit),
            )
        return self.db.all("SELECT * FROM servers ORDER BY created_at DESC LIMIT ?", (limit,))

    def patch_server(self, name: Any, **fields: Any) -> bool:
        if not fields:
            return False
        sets: List[str] = []
        params: List[Any] = []
        for key, value in fields.items():
            if key in ("shared_with", "suspension_history", "network", "labels", "meta"):
                sets.append(f"{key} = ?")
                params.append(_dumps(value))
            elif key == "suspended":
                sets.append("suspended = ?")
                params.append(1 if value else 0)
            elif key == "expires_at":
                sets.append("expires_at = ?")
                params.append(util.to_iso(value))
            elif key in ("name", "user_id", "node", "type", "os", "ram_mb", "vcpu",
                         "disk_gb", "ipv4", "ipv6", "ssh_port", "ssh_user",
                         "password", "state", "plan_key", "last_boot"):
                sets.append(f"{key} = ?")
                params.append(value)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.append(_now())
        params.append(str(name))
        return self.db.write(
            f"UPDATE servers SET {', '.join(sets)} WHERE name = ?", tuple(params)
        ) >= 0

    def delete_server(self, name: Any) -> bool:
        with self.db.transaction() as cur:
            cur.execute("DELETE FROM forwards WHERE server = ?", (str(name),))
            cur.execute("DELETE FROM servers WHERE name = ?", (str(name),))
            return cur.rowcount > 0

    def count_servers(self, user_id: Any) -> int:
        return int(self.db.scalar(
            "SELECT COUNT(*) FROM servers WHERE user_id = ?", (str(user_id),), default=0) or 0)

    def count_all_servers(self) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM servers", default=0) or 0)

    def count_on_node(self, node: str) -> int:
        return int(self.db.scalar(
            "SELECT COUNT(*) FROM servers WHERE node = ?", (node,), default=0) or 0)

    def count_by_type(self, kind: Virtualisation) -> int:
        return int(self.db.scalar(
            "SELECT COUNT(*) FROM servers WHERE type = ?", (kind.value,), default=0) or 0)

    def server_names(self) -> List[str]:
        return [str(row["name"]) for row in self.db.all("SELECT name FROM servers")]

    def expiring_servers(self, within_seconds: int) -> List[Dict[str, Any]]:
        deadline = util.utcnow().timestamp() + within_seconds
        rows = self.db.all(
            "SELECT * FROM servers WHERE expires_at IS NOT NULL AND suspended = 0"
        )
        due = []
        for row in rows:
            moment = util.parse_iso(row.get("expires_at"))
            if moment is not None and moment.timestamp() <= deadline:
                due.append(row)
        return due

    def share_server(self, name: Any, user_id: Any, *, revoke: bool = False) -> List[str]:
        row = self.server(name)
        if not row:
            return []
        shared = [str(item) for item in (row.get("shared_with") or [])]
        target = str(user_id)
        if revoke:
            shared = [item for item in shared if item != target]
        elif target not in shared:
            shared.append(target)
        self.patch_server(name, shared_with=shared)
        return shared

    # ── port forwards ────────────────────────────────────────────────────────
    def add_forward(self, *, server: str, user_id: Any, guest_port: int, host_port: int,
                    protocol: str = "both", node: str = "") -> int:
        return int(self.db.write(
            """INSERT OR REPLACE INTO forwards
               (server, user_id, guest_port, host_port, protocol, node, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (server, str(user_id), int(guest_port), int(host_port), protocol, node, _now()),
        ))

    def forwards_for(self, server: str) -> List[Dict[str, Any]]:
        return self.db.all(
            "SELECT * FROM forwards WHERE server = ? ORDER BY guest_port", (server,)
        )

    def forwards_of(self, user_id: Any) -> List[Dict[str, Any]]:
        return self.db.all(
            "SELECT * FROM forwards WHERE user_id = ? ORDER BY created_at DESC", (str(user_id),)
        )

    def forward(self, forward_id: Any) -> Optional[Dict[str, Any]]:
        return self.db.one("SELECT * FROM forwards WHERE id = ?", (int(forward_id),))

    def delete_forward(self, forward_id: Any) -> bool:
        return self.db.write("DELETE FROM forwards WHERE id = ?", (int(forward_id),)) > 0

    def delete_forwards_of(self, server: str) -> int:
        return int(self.db.write("DELETE FROM forwards WHERE server = ?", (server,)))

    def used_host_ports(self) -> List[int]:
        return [int(row["host_port"]) for row in
                self.db.all("SELECT DISTINCT host_port FROM forwards")]

    def count_forwards(self, user_id: Any) -> int:
        return int(self.db.scalar(
            "SELECT COUNT(*) FROM forwards WHERE user_id = ?", (str(user_id),), default=0) or 0)

    # ── node health ──────────────────────────────────────────────────────────
    def save_health(self, name: str, *, status: NodeStatus, failures: int = 0,
                    latency_ms: float = 0.0, load: Optional[Dict[str, Any]] = None,
                    note: str = "") -> None:
        now = _now()
        previous = self.db.one("SELECT status, since FROM node_health WHERE name = ?", (name,))
        since = now
        if previous and previous.get("status") == status.value and previous.get("since"):
            since = str(previous["since"])
        self.db.write(
            """INSERT INTO node_health (name, status, failures, latency_ms, load, checked_at, since, note)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                   status = excluded.status, failures = excluded.failures,
                   latency_ms = excluded.latency_ms, load = excluded.load,
                   checked_at = excluded.checked_at, since = excluded.since,
                   note = excluded.note""",
            (name, status.value, int(failures), float(latency_ms or 0.0),
             _dumps(load or {}), now, since, note[:200]),
        )

    def health(self, name: str) -> Optional[Dict[str, Any]]:
        return self.db.one("SELECT * FROM node_health WHERE name = ?", (name,))

    def all_health(self) -> Dict[str, Dict[str, Any]]:
        return {row["name"]: row for row in self.db.all("SELECT * FROM node_health")}

    # ── audit ────────────────────────────────────────────────────────────────
    def audit(self, action: str, actor: Any = None, *, target: str = "",
              detail: str = "", guild: Any = None, success: bool = True) -> None:
        with contextlib.suppress(sqlite3.Error):
            self.db.write(
                """INSERT INTO audit_log (ts, action, actor, target, detail, guild, success)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    _now(), str(action)[:64], "" if actor is None else str(actor)[:32],
                    str(target)[:128], util.strip_control(detail)[:1000],
                    "" if guild is None else str(guild)[:32], 1 if success else 0,
                ),
            )

    def audit_log(self, *, limit: int = 25, action: Optional[str] = None,
                  actor: Optional[Any] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM audit_log"
        clauses: List[str] = []
        params: List[Any] = []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if actor:
            clauses.append("actor = ?")
            params.append(str(actor))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        return self.db.all(sql, tuple(params))

    # ── snapshots (usage history & graphs) ───────────────────────────────────
    def snapshot(self, scope: str, *, cpu: float = 0.0, ram: float = 0.0,
                 disk: float = 0.0, net_in: float = 0.0, net_out: float = 0.0,
                 servers: int = 0, extra: Optional[Dict[str, Any]] = None) -> None:
        self.db.write(
            """INSERT INTO snapshots (ts, scope, cpu, ram, disk, net_in, net_out, servers, extra)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (_now(), scope, float(cpu or 0), float(ram or 0), float(disk or 0),
             float(net_in or 0), float(net_out or 0), int(servers or 0),
             _dumps(extra or {})),
        )

    def history(self, scope: str, *, limit: int = 48) -> List[Dict[str, Any]]:
        rows = self.db.all(
            "SELECT * FROM snapshots WHERE scope = ? ORDER BY id DESC LIMIT ?",
            (scope, int(limit)),
        )
        rows.reverse()
        return rows

    def prune_snapshots(self, keep: int = 2000) -> int:
        return int(self.db.write(
            """DELETE FROM snapshots WHERE id NOT IN
               (SELECT id FROM snapshots ORDER BY id DESC LIMIT ?)""",
            (int(keep),),
        ))

    # ── cooldowns ────────────────────────────────────────────────────────────
    def set_cooldown(self, key: str, seconds: float, reason: str = "") -> None:
        self.db.write(
            """INSERT INTO cooldowns (key, until, reason) VALUES (?,?,?)
               ON CONFLICT(key) DO UPDATE SET until = excluded.until,
                                              reason = excluded.reason""",
            (key, time.time() + max(0.0, float(seconds)), reason[:200]),
        )

    def cooldown(self, key: str) -> Tuple[bool, float, str]:
        row = self.db.one("SELECT until, reason FROM cooldowns WHERE key = ?", (key,))
        if not row:
            return False, 0.0, ""
        remaining = float(row["until"] or 0) - time.time()
        if remaining <= 0:
            self.db.write("DELETE FROM cooldowns WHERE key = ?", (key,))
            return False, 0.0, ""
        return True, remaining, str(row.get("reason") or "")

    def clear_cooldown(self, key: str) -> None:
        self.db.write("DELETE FROM cooldowns WHERE key = ?", (key,))

    # ── console tokens ───────────────────────────────────────────────────────
    def save_console_token(self, token: Dict[str, Any]) -> None:
        self.db.write(
            """INSERT OR REPLACE INTO console_tokens
               (token, user_id, server, host, port, username, password, pin_hash,
                created_at, expires_at, uses, max_uses, unlock_keys)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                token["token"], str(token["user_id"]), token.get("server", ""),
                token.get("host", ""), int(token.get("port", 22) or 22),
                token.get("username", "root"), token.get("password", ""),
                token.get("pin_hash", ""),
                util.to_iso(token.get("created_at")) or _now(),
                util.to_iso(token.get("expires_at")) or _now(),
                int(token.get("uses", 0) or 0), int(token.get("max_uses", 3) or 3),
                _dumps(token.get("unlock_keys") or []),
            ),
        )

    def console_token(self, token: str) -> Optional[Dict[str, Any]]:
        return self.db.one("SELECT * FROM console_tokens WHERE token = ?", (token,))

    def all_console_tokens(self) -> List[Dict[str, Any]]:
        return self.db.all("SELECT * FROM console_tokens")

    def delete_console_token(self, token: str) -> None:
        self.db.write("DELETE FROM console_tokens WHERE token = ?", (token,))

    def purge_console_tokens(self) -> int:
        return int(self.db.write(
            "DELETE FROM console_tokens WHERE expires_at < ?", (_now(),)
        ))

    # ── orders (paid mode bookkeeping) ───────────────────────────────────────
    def create_order(self, order: Dict[str, Any]) -> int:
        return int(self.db.write(
            """INSERT INTO orders (user_id, plan_key, mode, amount, currency, period_days,
                                   status, reference, created_at, paid_at, expires_at, meta)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(order["user_id"]), order.get("plan_key", ""),
                order.get("mode", "paid"), float(order.get("amount", 0) or 0),
                order.get("currency", "USD"), int(order.get("period_days", 30) or 30),
                order.get("status", "pending"), order.get("reference", ""),
                _now(), util.to_iso(order.get("paid_at")), util.to_iso(order.get("expires_at")),
                _dumps(order.get("meta") or {}),
            ),
        ))

    def orders_of(self, user_id: Any, *, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if status:
            return self.db.all(
                "SELECT * FROM orders WHERE user_id = ? AND status = ? ORDER BY id DESC",
                (str(user_id), status),
            )
        return self.db.all(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (str(user_id),)
        )

    def update_order(self, order_id: Any, **fields: Any) -> None:
        allowed = {"status", "paid_at", "expires_at", "reference", "meta"}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = ?")
            params.append(_dumps(value) if key == "meta" else (
                util.to_iso(value) if key.endswith("_at") else value))
        if not sets:
            return
        params.append(int(order_id))
        self.db.write(f"UPDATE orders SET {', '.join(sets)} WHERE id = ?", tuple(params))


def open_repository(config: Config, *, path: Optional[Path] = None) -> Repository:
    """Convenience constructor used by the bot and the tests."""
    db = Database(config, path=path)
    db.init()
    return Repository(db, config)


__all__ = [
    "Database", "DatabaseError", "Repository", "SCHEMA_VERSION", "open_repository",
]
