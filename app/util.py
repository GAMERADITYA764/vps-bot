"""
Utilities
=========

Small, dependency-free helpers shared by every layer: text formatting,
validation, secret handling, timing and async glue.

Two rules shaped this module:

* **Nothing raises unexpectedly.**  Formatting a meter for a ``None`` value,
  hashing an empty password or encrypting with a missing key must degrade
  gracefully — a crashed embed is worse than an ugly one.
* **Nothing blocks the event loop.**  Every CPU-bound or I/O-bound helper that
  could take more than a few milliseconds has an ``async`` counterpart built on
  :func:`run_blocking`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import string
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

LOGGER = logging.getLogger("util")

ZERO_WIDTH = "\u200b"

# ── character sets ───────────────────────────────────────────────────────────
# Deliberately excludes characters that are awkward on a command line or in an
# SSH ``authorized_keys`` context (`` `"`'\\$ `` and friends).
PASSWORD_ALPHABET = string.ascii_letters + string.digits + "-_=+/.:"
USERNAME_ALPHABET = string.ascii_lowercase + string.digits + "-_."
SLUG_SAFE = re.compile(r"[^a-z0-9-]+")
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
MENTION_GUARD = re.compile(r"@(everyone|here|&\d+)", re.I)


# ═════════════════════════════════════════════════════════════════════════════
# 1. Text
# ═════════════════════════════════════════════════════════════════════════════


def truncate(text: Any, limit: int = 1024, *, suffix: str = "…") -> str:
    """Shorten ``text`` to ``limit`` characters, keeping whole words if it can."""
    body = str(text if text is not None else "")
    if len(body) <= limit:
        return body
    if limit <= len(suffix):
        return body[:limit]
    cut = body[: limit - len(suffix)]
    # Prefer breaking on whitespace so the ellipsis does not split a word.
    if " " in cut and len(cut) - cut.rfind(" ") < 24:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip() + suffix


def non_empty(text: Any, limit: int = 1024) -> str:
    """A field value that is never empty — Discord rejects empty field values."""
    body = truncate(text, limit)
    return body if body.strip() else ZERO_WIDTH


def escape_backticks(text: Any) -> str:
    """Neutralise backticks so pasted output cannot break out of a code fence."""
    return str(text if text is not None else "").replace("`", f"{ZERO_WIDTH}`")


_HTML_ESCAPES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;"),
                 ("'", "&#39;"))


def escape_html(text: Any) -> str:
    """Escape HTML so user text can be interpolated into a served page safely."""
    body = str(text if text is not None else "")
    for needle, replacement in _HTML_ESCAPES:
        body = body.replace(needle, replacement)
    return body


def code_block(text: Any, *, language: str = "", limit: int = 900) -> str:
    """A fenced code block that survives hostile content.

    The fence is widened if the body somehow still contains the closing
    sequence, which is the only reliable way to keep a 4-backtick paste from
    shredding an embed.
    """
    body = escape_backticks(truncate(text, limit))
    fence = "```"
    while fence in body:
        fence += "`"
    return f"{fence}{language}\n{body}\n{fence}"


def inline(text: Any, limit: int = 300) -> str:
    """Inline code span, safe against backticks and newlines."""
    body = str(text if text is not None else "").replace("\n", " ").replace("`", "'")
    return f"`{truncate(body, limit)}`"


def strip_control(text: Any) -> str:
    """Remove control characters and defuse mass mentions in free-form input."""
    body = CONTROL_CHARS.sub("", str(text if text is not None else ""))
    return MENTION_GUARD.sub(lambda m: m.group(0).replace("@", f"@{ZERO_WIDTH}"), body)


def chunk_lines(lines: Sequence[str], *, char_limit: int = 1000,
                max_lines: int = 12) -> List[str]:
    """Pack ``lines`` into Discord-sized chunks for embed fields."""
    chunks: List[str] = []
    current: List[str] = []
    size = 0
    for line in lines:
        line = str(line)
        if not line:
            continue
        if len(line) > char_limit:
            line = truncate(line, char_limit)
        if current and (size + len(line) + 1 > char_limit or len(current) >= max_lines):
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks or [""]


def human_list(items: Sequence[Any], *, conjunction: str = "and", limit: int = 8) -> str:
    """``a, b and c`` — with an overflow suffix when the list is longer."""
    values = [str(item) for item in items]
    if not values:
        return "none"
    overflow = ""
    if len(values) > limit:
        overflow = f" and {len(values) - limit} more"
        values = values[:limit]
    if len(values) == 1:
        return values[0] + overflow
    return f"{', '.join(values[:-1])} {conjunction} {values[-1]}{overflow}"


def bullet_list(items: Sequence[Any], *, prefix: str = "• ") -> str:
    return "\n".join(f"{prefix}{item}" for item in items)


def numbered_list(items: Sequence[Any], *, width: int = 0) -> str:
    width = width or max(1, len(str(len(items))))
    return "\n".join(f"`{str(i).rjust(width)}.` {item}" for i, item in enumerate(items, start=1))


def progress_bar(done: int, total: int, width: int = 12, *,
                 filled: str = "▰", empty: str = "▱") -> str:
    """A text meter: ``▰▰▰▱▱▱▱▱▱▱▱▱ 25%``."""
    total = max(1, int(total))
    done = max(0, min(int(done), total))
    blocks = round(width * done / total)
    return filled * blocks + empty * max(0, width - blocks)


def percent(done: float, total: float) -> float:
    try:
        total = float(total)
        if total <= 0:
            return 0.0
        return max(0.0, min(100.0, float(done) / total * 100.0))
    except (TypeError, ValueError):
        return 0.0


def heat_bar(ratio: float, width: int = 10) -> str:
    """🟩🟨🟧🟥 heat meter on a ⬛ background — used for CPU/RAM/disk."""
    value = max(0.0, min(1.0, float(ratio or 0.0)))
    lit = round(width * value)
    if value >= 0.9:
        glyph = "🟥"
    elif value >= 0.75:
        glyph = "🟧"
    elif value >= 0.5:
        glyph = "🟨"
    else:
        glyph = "🟩"
    return glyph * lit + "⬛" * max(0, width - lit)


SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def sparkline(values: Sequence[float], width: int = 24) -> str:
    """A compact trend line for usage history."""
    numbers = [float(v) for v in values if v is not None][-width:]
    if not numbers:
        return "—"
    if len(numbers) == 1:
        numbers = numbers * 2
    low, high = min(numbers), max(numbers)
    span = (high - low) or 1.0
    return "".join(SPARK_BLOCKS[min(7, int((v - low) / span * 7.999))] for v in numbers)


def ascii_chart(values: Sequence[float], *, width: int = 46, height: int = 8,
                label: str = "%") -> str:
    """A tiny line chart rendered with block characters, for code blocks."""
    numbers = [float(v) for v in values if v is not None][-width:]
    if not numbers:
        return "no data"
    low, high = min(numbers), max(numbers)
    span = (high - low) or 1.0
    grid = [[" "] * len(numbers) for _ in range(height)]
    for column, value in enumerate(numbers):
        row = int((value - low) / span * (height - 1))
        grid[height - 1 - row][column] = "█"
    lines = []
    for index, row in enumerate(grid):
        marker = f"{high:6.1f}{label}" if index == 0 else (f"{low:6.1f}{label}" if index == height - 1 else " " * 7)
        lines.append(marker + " │" + "".join(row))
    lines.append(" " * 7 + " └" + "─" * len(numbers))
    return "\n".join(lines)


def format_bytes(value: Any, *, unit: int = 1024) -> str:
    """Bytes -> ``1.5 GB`` (or ``1.5 GB`` in decimal with ``unit=1000``)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number <= 0:
        return "0 B"
    for suffix in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(number) < unit or suffix == "PB":
            return f"{number:.0f} {suffix}" if suffix == "B" else f"{number:.1f} {suffix}"
        number /= unit
    return f"{number:.1f} PB"


def mb_to_text(mb: Any) -> str:
    """``512`` -> ``512 MB``, ``4096`` -> ``4 GB``."""
    try:
        value = float(mb)
    except (TypeError, ValueError):
        return "—"
    if value >= 1024:
        gb = value / 1024
        return f"{gb:g} GB"
    return f"{int(value)} MB"


def format_duration(seconds: Any, *, precision: int = 2, short: bool = False) -> str:
    """``90`` -> ``1m 30s``; ``0`` -> ``0s``."""
    try:
        total = float(seconds)
    except (TypeError, ValueError):
        return "—"
    if total < 0:
        total = 0
    days, rest = divmod(int(total), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts: List[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts[:precision]) if not short else "".join(parts[:1])


def format_delta(delta: Optional[timedelta]) -> str:
    return format_duration(delta.total_seconds()) if delta else "—"


def utcnow() -> datetime:
    """Timezone-aware UTC now — the only clock the bot uses."""
    return datetime.now(timezone.utc)


def parse_iso(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp, tolerating the ``Z`` suffix and naive values."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def to_iso(value: Any) -> Optional[str]:
    parsed = parse_iso(value)
    return parsed.isoformat(timespec="seconds") if parsed else None


def discord_timestamp(moment: Any, style: str = "R") -> str:
    """``<t:1700000000:R>`` — Discord renders it in the viewer's own timezone."""
    parsed = parse_iso(moment)
    if parsed is None:
        return "unknown"
    return f"<t:{int(parsed.timestamp())}:{style}>"


def relative(moment: Any) -> str:
    """Human phrasing such as ``in 3 days`` / ``2 hours ago``."""
    parsed = parse_iso(moment)
    if parsed is None:
        return "never"
    delta = parsed - utcnow()
    future = delta.total_seconds() >= 0
    text = format_duration(abs(delta.total_seconds()))
    return f"in {text}" if future else f"{text} ago"


def short_date(moment: Any) -> str:
    parsed = parse_iso(moment)
    return parsed.strftime("%Y-%m-%d") if parsed else "—"


# ═════════════════════════════════════════════════════════════════════════════
# 2. Naming & validation
# ═════════════════════════════════════════════════════════════════════════════

#: LXC/KVM hostnames: start and end alphanumeric, lowercase, dashes allowed.
NAME_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
MAX_NAME_LENGTH = 63
#: Reserved names that would collide with system accounts or tooling.
RESERVED_NAMES = frozenset({
    "root", "admin", "administrator", "system", "systemd", "localhost", "node",
    "host", "null", "true", "false", "test", "www", "ftp", "mail", "ssh",
    "lxc", "kvm", "qemu", "docker", "incus", "bot", "discord", "default",
    "noreply", "support", "api", "panel", "console", "gateway", "broadcasthost",
})


@dataclass(frozen=True)
class Verdict:
    """Result of a validation: ``ok`` plus a message that is safe to display."""

    ok: bool
    message: str = ""

    def __bool__(self) -> bool:
        return self.ok


def ok(message: str = "OK") -> Verdict:
    return Verdict(True, message)


def bad(message: str) -> Verdict:
    return Verdict(False, message)


def clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def slugify(text: Any, *, max_length: int = 20) -> str:
    """Discord display name -> a hostname-safe slug.

    ``Gamer Aditya#764`` becomes ``gamer-aditya``.  Leading digits are dropped
    because many tools dislike hostnames that start with a number, and an empty
    result falls back to ``user``.
    """
    body = SLUG_SAFE.sub("-", str(text or "").lower()).strip("-")
    body = re.sub(r"-{2,}", "-", body)
    body = body.lstrip("0123456789-")
    return body[:max_length].strip("-") or "user"


def validate_name(name: Any, *, kind: str = "server name") -> Verdict:
    """Validate an LXC container / KVM domain name."""
    body = str(name or "").strip()
    if not body:
        return bad(f"{kind.title()} cannot be empty")
    if len(body) > MAX_NAME_LENGTH:
        return bad(f"{kind.title()} is too long (max {MAX_NAME_LENGTH} characters)")
    if body.isdigit():
        return bad(f"{kind.title()} cannot be only digits")
    if not NAME_PATTERN.match(body):
        return bad(
            f"{kind.title()} may only use lowercase letters, digits and dashes, "
            f"and must start and end with a letter or digit"
        )
    if body.lower() in RESERVED_NAMES:
        return bad(f"{kind.title()} `{body}` is reserved — pick another one")
    return ok()


def validate_password(password: Any, *, minimum: int = 10) -> Verdict:
    """Passwords land in ``chpasswd`` and SSH, so the rules are practical."""
    body = str(password or "")
    if not body:
        return bad("Password cannot be empty")
    if len(body) < minimum:
        return bad(f"Password must be at least {minimum} characters")
    if len(body) > 128:
        return bad("Password must be at most 128 characters")
    if "\n" in body or "\r" in body or "\x00" in body:
        return bad("Password cannot contain line breaks")
    classes = sum((
        any(c.islower() for c in body),
        any(c.isupper() for c in body),
        any(c.isdigit() for c in body),
        any(c in PASSWORD_ALPHABET[62:] for c in body),
    ))
    if classes < 2:
        return bad("Password must mix at least two of: lowercase, uppercase, digits, symbols")
    if any(c in body for c in "\"'`\\$"):
        return bad("Password cannot contain \" ' ` \\ or $ (they break shell quoting)")
    return ok()


def validate_port(port: Any, *, low: int = 1, high: int = 65535) -> Verdict:
    try:
        number = int(port)
    except (TypeError, ValueError):
        return bad("Port must be a whole number")
    if not low <= number <= high:
        return bad(f"Port must be between {low} and {high}")
    return ok()


def validate_spec(ram_mb: Any, vcpu: Any, disk_gb: Any, *,
                  max_ram_mb: int = 262144, max_vcpu: int = 256,
                  max_disk_gb: int = 100000) -> Verdict:
    """Sanity-check a spec triple before it reaches a node."""
    try:
        ram = int(ram_mb)
        cpu = int(vcpu)
        disk = int(disk_gb)
    except (TypeError, ValueError):
        return bad("Specs must be whole numbers (RAM in MB, vCPU count, disk in GB)")
    if not 64 <= ram <= max_ram_mb:
        return bad(f"RAM must be between 64 MB and {mb_to_text(max_ram_mb)}")
    if not 1 <= cpu <= max_vcpu:
        return bad(f"vCPU must be between 1 and {max_vcpu}")
    if not 1 <= disk <= max_disk_gb:
        return bad(f"Disk must be between 1 GB and {max_disk_gb} GB")
    return ok()


def shell_quote(value: Any) -> str:
    """Quote for a POSIX shell. Always use this when building node commands."""
    return shlex.quote("" if value is None else str(value))


def shell_command(*parts: Any) -> str:
    """Join argv parts into a safely quoted command line."""
    return " ".join(shell_quote(part) for part in parts)


# ═════════════════════════════════════════════════════════════════════════════
# 3. Secrets
# ═════════════════════════════════════════════════════════════════════════════

_PBKDF2_ROUNDS = 260_000
_ENCRYPTION_PREFIX = "enc:v1:"
_HASH_PREFIX = "pbkdf2:"


def generate_password(length: int = 18) -> str:
    """A strong password that is safe to paste into any shell or SSH client."""
    length = clamp(length, 12, 64, 18)
    while True:
        candidate = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))
        if validate_password(candidate, minimum=10).ok:
            return candidate


def generate_pin(digits: int = 6) -> str:
    """Numeric PIN for the browser console."""
    digits = clamp(digits, 4, 8, 6)
    return "".join(secrets.choice(string.digits) for _ in range(digits))


def generate_token(length: int = 32) -> str:
    return secrets.token_urlsafe(length)


def generate_api_key(prefix: str = "nb") -> str:
    """Node/agent API key: ``nb_<43 url-safe chars>``."""
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def derive_key(secret: str, salt: bytes) -> bytes:
    """PBKDF2-SHA256 key derivation for both hashing and stream encryption."""
    material = (secret or "").encode("utf-8") or b"hosting-bot-insecure-default"
    return hashlib.pbkdf2_hmac("sha256", material, salt, _PBKDF2_ROUNDS)


def hash_secret(value: str, *, salt: Optional[bytes] = None) -> str:
    """Salted PBKDF2 hash for values that only need to be compared."""
    salt = salt or secrets.token_bytes(16)
    digest = derive_key(value, salt)
    return f"{_HASH_PREFIX}{base64.urlsafe_b64encode(salt).decode()}${base64.urlsafe_b64encode(digest).decode()}"


def verify_secret(value: str, stored: Optional[str]) -> bool:
    """Constant-time verification against :func:`hash_secret` output."""
    if not stored or not stored.startswith(_HASH_PREFIX):
        return False
    try:
        salt_b64, digest_b64 = stored[len(_HASH_PREFIX):].split("$", 1)
        salt = base64.urlsafe_b64decode(salt_b64.encode())
        expected = base64.urlsafe_b64decode(digest_b64.encode())
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derive_key(value or "", salt), expected)


def looks_hashed(value: Optional[str]) -> bool:
    return bool(value) and str(value).startswith((_HASH_PREFIX, _ENCRYPTION_PREFIX))


class SecretBox:
    """Reversible encryption for values the bot must use again later.

    Server root passwords and node API keys have to be *recoverable* (the bot
    hands them to SSH and to the web console), so hashing is not enough.  This
    is an AES-256-CTR style construction built on :mod:`cryptography` when it
    is installed, with an HMAC-SHA256 keystream fallback so the bot still runs
    on a bare interpreter.

    The master key comes from ``SECRET_KEY`` in ``.env``.  The blob format is::

        enc:v1:<base64(nonce|ciphertext|tag)>
    """

    def __init__(self, master: str = "") -> None:
        self._master = master or ""
        self._backend = "fallback"
        self._fernet = None
        if self._master:
            try:
                from cryptography.fernet import Fernet, InvalidToken  # noqa: F401

                key = base64.urlsafe_b64encode(
                    hashlib.sha256(self._master.encode("utf-8")).digest()
                )
                self._fernet = Fernet(key)
                self._backend = "fernet"
            except Exception as exc:  # pragma: no cover - depends on the install
                LOGGER.warning("cryptography unavailable (%s); using HMAC keystream fallback", exc)

    @property
    def backend(self) -> str:
        return self._backend if self._master else "none"

    def encrypt(self, plaintext: Any) -> str:
        body = "" if plaintext is None else str(plaintext)
        if not body:
            return ""
        if not self._master:
            # No key configured: obfuscate only, and say so in the logs once.
            return _ENCRYPTION_PREFIX + "plain:" + base64.urlsafe_b64encode(body.encode()).decode()
        if self._fernet is not None:
            return _ENCRYPTION_PREFIX + self._fernet.encrypt(body.encode("utf-8")).decode()
        nonce = secrets.token_bytes(16)
        stream = self._keystream(nonce, len(body))
        cipher = bytes(a ^ b for a, b in zip(body.encode("utf-8"), stream))
        tag = hmac.new(self._master.encode("utf-8"), nonce + cipher, hashlib.sha256).digest()[:16]
        return _ENCRYPTION_PREFIX + base64.urlsafe_b64encode(nonce + cipher + tag).decode()

    def decrypt(self, blob: Any) -> str:
        text = "" if blob is None else str(blob)
        if not text:
            return ""
        if not text.startswith(_ENCRYPTION_PREFIX):
            return text  # stored in the clear by an older version
        payload = text[len(_ENCRYPTION_PREFIX):]
        if payload.startswith("plain:"):
            with contextlib.suppress(Exception):
                return base64.urlsafe_b64decode(payload[6:].encode()).decode("utf-8")
            return ""
        if self._fernet is not None:
            try:
                return self._fernet.decrypt(payload.encode()).decode("utf-8")
            except Exception:
                LOGGER.error("Could not decrypt a secret — is SECRET_KEY unchanged?")
                return ""
        try:
            raw = base64.urlsafe_b64decode(payload.encode())
            nonce, cipher, tag = raw[:16], raw[16:-16], raw[-16:]
            expected = hmac.new(self._master.encode("utf-8"), nonce + cipher, hashlib.sha256).digest()[:16]
            if not hmac.compare_digest(tag, expected):
                LOGGER.error("Secret failed its integrity check — wrong SECRET_KEY?")
                return ""
            stream = self._keystream(nonce, len(cipher))
            return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
        except Exception as exc:
            LOGGER.error("Secret decryption failed: %s", exc)
            return ""

    def _keystream(self, nonce: bytes, length: int) -> bytes:
        """HMAC-SHA256 counter mode keystream."""
        out = bytearray()
        counter = 0
        while len(out) < length:
            block = hmac.new(
                self._master.encode("utf-8"),
                nonce + counter.to_bytes(8, "big"),
                hashlib.sha256,
            ).digest()
            out.extend(block)
            counter += 1
        return bytes(out[:length])


#: Redaction support — anything registered here is scrubbed from log lines.
_REDACTED: List[str] = []


def register_secret(value: Any) -> None:
    """Remember a secret so the logging filter can mask it if it ever leaks."""
    text = str(value or "").strip()
    if len(text) >= 8 and text not in _REDACTED:
        _REDACTED.append(text)
        if len(_REDACTED) > 512:
            del _REDACTED[:256]


def mask_secrets(text: Any) -> str:
    """Replace every known secret in ``text`` with ``[REDACTED]``."""
    body = str(text if text is not None else "")
    for secret in _REDACTED:
        if secret and secret in body:
            body = body.replace(secret, "[REDACTED]")
    return body


def fingerprint(value: Any, *, length: int = 8) -> str:
    """Short stable identifier for an IP/device, without storing the value."""
    digest = hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()
    return digest[:length]


# ═════════════════════════════════════════════════════════════════════════════
# 4. Async / timing
# ═════════════════════════════════════════════════════════════════════════════


async def run_blocking(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a blocking callable in the default executor without freezing Discord."""
    loop = asyncio.get_running_loop()
    if kwargs:
        from functools import partial

        return await loop.run_in_executor(None, partial(func, *args, **kwargs))
    return await loop.run_in_executor(None, func, *args)


async def gather_results(coros: Iterable[Awaitable[Any]], *, return_exceptions: bool = True) -> List[Any]:
    """``asyncio.gather`` with a friendlier name and safe defaults."""
    pending = list(coros)
    if not pending:
        return []
    return list(await asyncio.gather(*pending, return_exceptions=return_exceptions))


@dataclass
class TokenBucket:
    """A small token bucket used by the rate limiter.

    ``capacity`` tokens are available, refilling at ``1 / refill`` per second.
    """

    capacity: float
    refill: float
    tokens: float = -1.0
    updated: float = 0.0

    def __post_init__(self) -> None:
        if self.tokens < 0:
            self.tokens = float(self.capacity)
        self.updated = self.updated or time.monotonic()

    def take(self, cost: float = 1.0) -> Tuple[bool, float]:
        """Consume ``cost`` tokens. Returns ``(allowed, seconds_to_wait)``."""
        now = time.monotonic()
        elapsed = max(0.0, now - self.updated)
        self.tokens = min(float(self.capacity), self.tokens + elapsed / max(0.05, self.refill))
        self.updated = now
        if self.tokens >= cost:
            self.tokens -= cost
            return True, 0.0
        return False, max(0.0, (cost - self.tokens) * max(0.05, self.refill))

    def reset(self) -> None:
        self.tokens = float(self.capacity)
        self.updated = time.monotonic()


class Stopwatch:
    """Elapsed-time helper for progress panels and slow command telemetry."""

    __slots__ = ("_start", "_stop")

    def __init__(self) -> None:
        self._start = time.monotonic()
        self._stop: Optional[float] = None

    @property
    def elapsed(self) -> float:
        end = self._stop if self._stop is not None else time.monotonic()
        return max(0.0, end - self._start)

    @property
    def text(self) -> str:
        return format_duration(self.elapsed)

    def stop(self) -> float:
        self._stop = time.monotonic()
        return self.elapsed

    def __str__(self) -> str:
        return self.text


def eta(done: int, total: int, elapsed: float) -> float:
    """Linear remaining-time estimate; ``0`` when it cannot be computed."""
    if done <= 0 or total <= done or elapsed <= 0:
        return 0.0
    return max(0.0, (elapsed / done) * (total - done))


# ═════════════════════════════════════════════════════════════════════════════
# 5. Files & JSON
# ═════════════════════════════════════════════════════════════════════════════


def ensure_dir(path: Any, *, mode: int = 0o700) -> Path:
    """Create a directory (and parents) with restrictive permissions."""
    directory = Path(path).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, mode)
    return directory


def restrict_file(path: Any, *, mode: int = 0o600) -> bool:
    """chmod a file so only its owner can read it (SSH keys, database)."""
    try:
        os.chmod(Path(path).expanduser(), mode)
        return True
    except OSError:
        return False


def read_json(path: Any, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Any, payload: Any, *, mode: int = 0o600) -> bool:
    target = Path(path)
    try:
        ensure_dir(target.parent, mode=0o700)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, target)
        restrict_file(target, mode=mode)
        return True
    except OSError as exc:
        LOGGER.error("Could not write %s: %s", target, exc)
        return False


def json_dumps(payload: Any) -> str:
    """Compact JSON that never raises on odd types."""
    try:
        return json.dumps(payload, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        return "{}"


def json_loads(text: Any, default: Any = None) -> Any:
    try:
        return json.loads(text) if text else (default if default is not None else {})
    except (TypeError, ValueError):
        return default if default is not None else {}


# ═════════════════════════════════════════════════════════════════════════════
# 6. Misc
# ═════════════════════════════════════════════════════════════════════════════


def parse_size(text: Any) -> int:
    """``2GB`` / ``512MB`` / ``1024`` -> bytes."""
    body = str(text or "").strip().upper().replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)(I?B)?", body)
    if not match:
        return 0
    number = float(match.group(1))
    multiplier = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[match.group(2)]
    return int(number * multiplier)


def parse_kv(text: Any) -> Dict[str, str]:
    """Parse ``key=value`` output (``lxc info`` config, ``/proc/meminfo``…)."""
    result: Dict[str, str] = {}
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if sep:
            result[key.strip()] = value.strip()
    return result


def table(rows: Sequence[Sequence[Any]], headers: Sequence[str], *,
          padding: int = 2) -> str:
    """A monospace table for code blocks."""
    if not rows:
        return ""
    widths = [len(str(header)) for header in headers]
    body = [[str(cell) for cell in row] for row in rows]
    for row in body:
        for index, cell in enumerate(row[: len(widths)]):
            widths[index] = max(widths[index], len(cell))
    line = lambda cells: "".join(  # noqa: E731 - local helper, clearer than a def
        str(cell).ljust(widths[index] + padding) for index, cell in enumerate(cells)
    )
    out = [line(headers), line(["-" * width for width in widths])]
    out.extend(line(row[: len(headers)]) for row in body)
    return "\n".join(out)


def first_existing(paths: Sequence[Any]) -> Optional[Path]:
    for candidate in paths:
        path = Path(candidate).expanduser()
        if path.exists():
            return path
    return None


def safe_filename(name: Any, *, suffix: str = "") -> str:
    """A filesystem-safe file name built from user input."""
    body = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "")).strip("._")[:80] or "file"
    return body + suffix


def timed(label: str = "task") -> Callable:
    """Decorator: log how long an async function took (debug level)."""

    def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            watch = Stopwatch()
            try:
                return await func(*args, **kwargs)
            finally:
                LOGGER.debug("%s finished in %s", label, watch.text)

        return wrapper

    return decorator


def unique(values: Iterable[Any]) -> List[Any]:
    """Order-preserving de-duplication."""
    return list(dict.fromkeys(values))


__all__ = [
    "SecretBox", "Stopwatch", "TokenBucket", "Verdict", "ascii_chart", "bad", "bullet_list",
    "chunk_lines", "clamp", "code_block", "discord_timestamp", "ensure_dir", "escape_backticks",
    "eta", "fingerprint", "first_existing", "format_bytes", "format_delta", "format_duration",
    "gather_results", "generate_api_key", "generate_password", "generate_pin", "generate_token",
    "hash_secret", "heat_bar", "human_list", "inline", "json_dumps", "json_loads", "looks_hashed",
    "mask_secrets", "mb_to_text", "non_empty", "numbered_list", "ok", "parse_iso", "parse_kv",
    "parse_size", "percent", "progress_bar", "read_json", "register_secret", "relative",
    "restrict_file", "run_blocking", "safe_filename", "shell_command", "shell_quote",
    "short_date", "slugify", "sparkline", "strip_control", "table", "timed", "to_iso",
    "truncate", "unique", "utcnow", "validate_name", "validate_password", "validate_port",
    "validate_spec", "verify_secret", "write_json",
]
