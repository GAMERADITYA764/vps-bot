"""
Theme
=====

The visual language of the whole bot: colours, status pills, meters, embed
builders and the small card renderers that every command and panel reuses.

Design rules the reference hosting UI follows, kept here as invariants:

* **One builder.**  Every embed goes through :func:`embed`, so the footer,
  thumbnail, colour and timestamp are always consistent.
* **Icon-prefixed titles.**  ``✅ Success`` / ``⛔ Error`` / ``⚠️ Warning`` /
  ``ℹ️ Info`` make a card readable before the text is.
* **Few fields.**  At most six per embed, values capped at 1024 characters;
  anything longer is chunked or paginated.
* **Status pills.**  State is always a coloured dot plus an uppercase word, so
  a list of servers scans vertically.
* **Meters, not adjectives.**  Load is ``▰▰▰▱`` or ``🟩🟩⬛`` plus a number —
  never "high" or "low".
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import discord

from . import util
from .config import Branding, Config, NodeStatus, Virtualisation

# ═════════════════════════════════════════════════════════════════════════════
# Colours & glyphs
# ═════════════════════════════════════════════════════════════════════════════

DEFAULT_COLOURS: Dict[str, int] = {
    # Professional purple / blue theme.  Mirrors ``config.Branding`` so a bot
    # started without branding still looks the same.
    "brand": 0x7C5CFF,       # electric purple
    "accent": 0x4C8DFF,      # azure blue
    "success": 0x3DDC97,     # mint
    "danger": 0xFF5C7A,      # coral red
    "warning": 0xFFC24B,     # amber
    "info": 0x5AA9FF,        # sky blue
    "network": 0x37C8E8,     # cyan — Tailscale / ports
    "node": 0xA86BFF,        # light purple — nodes
    "vault": 0xC77DFF,       # lilac — secrets, plans
    "dark": 0x1B1B2F,        # deep indigo — raw output
    "dashboard": 0x5B4BFF,   # live dashboard header
    "plum": 0x2E2A5C,        # panel background accent
    "loading": 0x5AA9FF,
}

#: Animated header frames for panels and "working…" cards.
FRAME_DOTS: Tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
FRAME_PULSE: Tuple[str, ...] = ("✦", "✧", "✦", "·")
FRAME_ARROWS: Tuple[str, ...] = ("▸", "▶", "▸", "·")

#: Progress-panel step icons, keyed by state.
STEP_ICONS: Dict[str, str] = {
    "pending": "◻️",
    "running": "🔄",
    "done": "✅",
    "skipped": "➖",
    "failed": "❌",
    "warning": "⚠️",
}

STATUS_GLYPHS: Dict[str, str] = {
    "running": "🟢",
    "online": "🟢",
    "started": "🟢",
    "active": "🟢",
    "stopped": "🔴",
    "offline": "🔴",
    "error": "🔴",
    "failed": "🔴",
    "suspended": "🟡",
    "paused": "🟡",
    "expiring": "🟡",
    "frozen": "🔵",
    "building": "🔵",
    "provisioning": "🔵",
    "restarting": "🔵",
    "unknown": "⚪",
    "idle": "⚪",
    "degraded": "🟠",
}

#: Which embed colour matches a server state.
STATUS_COLOURS: Dict[str, str] = {
    "running": "success",
    "online": "success",
    "stopped": "danger",
    "offline": "danger",
    "error": "danger",
    "failed": "danger",
    "suspended": "warning",
    "expiring": "warning",
    "frozen": "info",
    "building": "info",
    "provisioning": "info",
    "restarting": "info",
    "degraded": "warning",
    "unknown": "dark",
}

TYPE_ICONS: Dict[Virtualisation, str] = {
    Virtualisation.LXC: "📦",
    Virtualisation.KVM: "🖥️",
}


DEFAULT_EMOJIS: Dict[str, str] = {
    "success": "✦",
    "error": "⛔",
    "warning": "⚠️",
    "info": "◈",
    "loading": "◌",
    "online": "🟢",
    "offline": "🔴",
    "node": "🖥️",
    "vps": "📦",
    "network": "⚡",
}


class Theme:
    """Resolved branding + palette + custom emoji set.

    A single instance is built from the :class:`~app.config.Config` at startup
    and handed to the embed builders, so colours, emojis and the credit line are
    never duplicated across cogs.
    """

    def __init__(self, config: Optional[Config] = None) -> None:
        self.branding: Branding = config.branding if config else Branding()
        self.colours: Dict[str, int] = dict(DEFAULT_COLOURS)
        self.colours.update(self.branding.colours)
        self.emojis: Dict[str, str] = dict(DEFAULT_EMOJIS)
        self.emojis.update(getattr(self.branding, "emojis", {}) or {})
        self._config = config

    def emoji(self, key: str, fallback: str = "") -> str:
        """Resolve a custom animated Discord emoji or Unicode symbol."""
        live = (getattr(self.branding, "emojis", {}) or {}).get(key)
        return live or self.emojis.get(key) or fallback or DEFAULT_EMOJIS.get(key, "◈")

    def preview_data(self) -> Dict[str, Any]:
        """Serializable snapshot used by /admin Embed Studio live preview."""
        merged_emojis = dict(self.emojis)
        merged_emojis.update(getattr(self.branding, "emojis", {}) or {})
        return {
            "name": self.name,
            "tagline": self.branding.tagline,
            "version": self.branding.version,
            "credit": self.credit,
            "footer": self.footer,
            "icon_url": self.icon,
            "banner_url": self.banner,
            "colours": {k: f"#{v:06X}" for k, v in self.colours.items()},
            "emojis": merged_emojis,
        }

    # ── colours ──────────────────────────────────────────────────────────────
    def colour(self, name: Any) -> int:
        """Look a colour up by name; ints and hex strings pass through."""
        if isinstance(name, int):
            return name
        if isinstance(name, str):
            if name.startswith(("0x", "#")):
                try:
                    return int(name.lstrip("#").replace("0x", ""), 16)
                except ValueError:
                    pass
            return int(self.colours.get(name, self.colours["brand"]))
        return int(self.colours["brand"])

    @property
    def name(self) -> str:
        return self.branding.name

    @property
    def credit(self) -> str:
        return self.branding.credit

    @property
    def footer(self) -> str:
        return self.branding.footer

    @property
    def icon(self) -> str:
        return self.branding.icon_url

    @property
    def banner(self) -> str:
        return self.branding.banner_url


#: Module-level default so helpers can be used before a config is loaded.
DEFAULT_THEME = Theme()


# ═════════════════════════════════════════════════════════════════════════════
# Embed builder
# ═════════════════════════════════════════════════════════════════════════════


def embed(title: Optional[str] = None, description: Optional[str] = None,
          colour: Any = "brand", *, theme: Theme = DEFAULT_THEME,
          thumbnail: bool = True, footer: Optional[str] = None,
          timestamp: bool = True, author: Optional[str] = None,
          url: Optional[str] = None, image: Optional[str] = None) -> discord.Embed:
    """Build a branded embed.

    Parameters
    ----------
    title:
        Card title. ``None`` omits it.
    description:
        Body text, truncated to the Discord limit.
    colour:
        Palette name (``"success"``), an ``int``, or a hex string.
    thumbnail:
        Attach the hosting banner/icon when the config supplies one.
    footer:
        Overrides the standard ``<host> v<version> • Powered by …`` footer.
    """
    card = discord.Embed(
        title=util.truncate(title, 256) if title else None,
        description=util.truncate(description, 4096) if description else None,
        colour=theme.colour(colour),
        url=url or None,
    )
    if timestamp:
        card.timestamp = datetime.now(timezone.utc)
    if thumbnail and theme.icon:
        card.set_thumbnail(url=theme.icon)
    if image and theme.banner:
        card.set_image(url=theme.banner)
    text = footer if footer is not None else theme.footer
    if text:
        card.set_footer(text=util.truncate(text, 2048), icon_url=theme.icon or None)
    if author:
        card.set_author(name=util.truncate(author, 256), icon_url=theme.icon or None)
    return card


def add_field(card: discord.Embed, name: str, value: Any, inline: bool = True) -> discord.Embed:
    """Append a field, guaranteeing a non-empty value and a capped length."""
    if len(card.fields) >= 25:
        return card
    card.add_field(
        name=util.truncate(name, 256),
        value=util.non_empty(value, 1024),
        inline=inline,
    )
    return card


def add_fields(card: discord.Embed, pairs: Iterable[Tuple[str, Any]],
               inline: bool = True) -> discord.Embed:
    for name, value in pairs:
        add_field(card, name, value, inline)
    return card


def _titled(icon: str, title: str) -> str:
    return f"{icon} {title}" if title else icon


def success(title: str, description: str = "", **kwargs: Any) -> discord.Embed:
    active: Theme = kwargs.get("theme", DEFAULT_THEME)
    kwargs.setdefault("colour", "success")
    body = f"▸ {description}" if description and not description.startswith(("▸", "━", "-", "*", "`", "<")) else description
    return embed(_titled(active.emoji("success"), title), body, **kwargs)


def error(title: str, description: str = "", **kwargs: Any) -> discord.Embed:
    active: Theme = kwargs.get("theme", DEFAULT_THEME)
    kwargs.setdefault("colour", "danger")
    kwargs.setdefault("thumbnail", False)
    body = f"▸ {description}" if description and not description.startswith(("▸", "━", "-", "*", "`", "<")) else description
    return embed(_titled(active.emoji("error"), title), body, **kwargs)


def warning(title: str, description: str = "", **kwargs: Any) -> discord.Embed:
    active: Theme = kwargs.get("theme", DEFAULT_THEME)
    kwargs.setdefault("colour", "warning")
    kwargs.setdefault("thumbnail", False)
    body = f"▸ {description}" if description and not description.startswith(("▸", "━", "-", "*", "`", "<")) else description
    return embed(_titled(active.emoji("warning"), title), body, **kwargs)


def info(title: str, description: str = "", **kwargs: Any) -> discord.Embed:
    active: Theme = kwargs.get("theme", DEFAULT_THEME)
    kwargs.setdefault("colour", "info")
    body = f"▸ {description}" if description and not description.startswith(("▸", "━", "-", "*", "`", "<")) else description
    return embed(_titled(active.emoji("info"), title), body, **kwargs)


def loading(title: str = "Working", subtitle: str = "Hang tight, this only takes a moment…",
            *, frame: int = 0, theme: Theme = DEFAULT_THEME) -> discord.Embed:
    """A "still working" card; ``frame`` animates the header."""
    glyph = theme.emojis.get("loading") if theme.emojis.get("loading", "").startswith("<") else FRAME_DOTS[frame % len(FRAME_DOTS)]
    pulse = FRAME_PULSE[frame % len(FRAME_PULSE)]
    card = embed(f"{glyph} {title}", f"▸ {subtitle}\n\n-# {pulse} processing…", "loading",
                 theme=theme, thumbnail=False)
    return card


def neutral(title: str, description: str = "", colour: Any = "dark", **kwargs: Any) -> discord.Embed:
    return embed(title, description, colour, **kwargs)


# ═════════════════════════════════════════════════════════════════════════════
# Pills, meters and lines
# ═════════════════════════════════════════════════════════════════════════════


def pill(state: Any) -> str:
    """``🟢 `RUNNING` `` — the canonical way state is shown anywhere in the UI."""
    key = str(state or "unknown").strip().lower()
    glyph = STATUS_GLYPHS.get(key, "⚪")
    return f"{glyph} `{key.upper()}`"


def node_pill(status: Any) -> str:
    """Pill for a :class:`~app.config.NodeStatus`."""
    value = status.value if isinstance(status, NodeStatus) else str(status or "unknown")
    return NodeStatus(value).pill if value in {s.value for s in NodeStatus} else pill(value)


def type_icon(kind: Any) -> str:
    if isinstance(kind, Virtualisation):
        return TYPE_ICONS[kind]
    return TYPE_ICONS.get(Virtualisation(str(kind).lower()), "📦")


def type_label(kind: Any) -> str:
    value = kind if isinstance(kind, Virtualisation) else Virtualisation(str(kind or "lxc").lower())
    return f"{type_icon(value)} `{value.value.upper()}`"


def meter(ratio: float, *, width: int = 10, label: Optional[str] = None) -> str:
    """``🟩🟩🟩⬛⬛⬛⬛⬛⬛⬛ 30%`` heat meter with an optional prefix."""
    value = max(0.0, min(1.0, float(ratio or 0.0)))
    bar = util.heat_bar(value, width)
    text = f"{bar} `{value * 100:.0f}%`"
    return f"{label} {text}" if label else text


def bar(done: float, total: float, *, width: int = 12, label: Optional[str] = None) -> str:
    """``▰▰▰▱▱▱▱▱▱▱▱▱ 25%`` progress/quota bar."""
    ratio = util.percent(done, total) / 100
    text = f"{util.progress_bar(done, total, width)} `{ratio * 100:.0f}%`"
    return f"{label} {text}" if label else text


def quota(used: int, total: int, *, noun: str = "slot") -> str:
    """Quota line with the bar and the raw numbers."""
    plural = "" if total == 1 else "s"
    return f"{bar(used, total)} · `{used}/{total}` {noun}{plural}"


def expiry_line(expires_at: Any, *, warn_days: int = 3) -> str:
    """🟢 Active / 🟡 Expiring / 🔴 Expired / 🔵 No expiration + a Discord stamp."""
    moment = util.parse_iso(expires_at)
    if moment is None:
        return "🔵 `NO EXPIRATION`"
    remaining = (moment - util.utcnow()).total_seconds()
    if remaining <= 0:
        state, glyph = "EXPIRED", "🔴"
    elif remaining <= warn_days * 86400:
        state, glyph = "EXPIRING", "🟡"
    else:
        state, glyph = "ACTIVE", "🟢"
    return f"{glyph} `{state}` • {util.discord_timestamp(moment, 'R')}"


def duration_line(seconds: Any) -> str:
    return util.format_duration(seconds)


def divider(char: str = "─", width: int = 28) -> str:
    return char * width


def section(header: str, *, width: int = 28, char: str = "─") -> str:
    """``── Servers ─────────────────`` separator for long descriptions."""
    label = f" {header.strip()} "
    filler = max(0, width - len(label))
    left = filler // 2
    return char * left + label + char * (filler - left)


def key_value(rows: Iterable[Tuple[str, Any]], *, separator: str = " • ") -> str:
    """Compact ``**Key** value`` lines for a description block."""
    return "\n".join(f"**{key}**{separator}{value}" for key, value in rows if value not in (None, ""))


def code(text: Any, *, language: str = "", limit: int = 900) -> str:
    return util.code_block(text, language=language, limit=limit)


def trend(values: Sequence[float], *, width: int = 24) -> str:
    return util.sparkline(values, width)


# ═════════════════════════════════════════════════════════════════════════════
# Cards
# ═════════════════════════════════════════════════════════════════════════════


def server_card(server: Dict[str, Any], *, index: Optional[int] = None,
                compact: bool = False) -> str:
    """One line per server, used in lists and the manage panel dropdown.

    ``1. 🟢 `gamer-vps1` 📦 LXC • 2 GB • 2 vCPU • 50 GB — node1``
    """
    name = str(server.get("name") or server.get("container_name") or "unknown")
    state = server.get("state") or server.get("status") or "unknown"
    kind = server.get("type") or "lxc"
    ram = util.mb_to_text(server.get("ram_mb", 0))
    vcpu = server.get("vcpu", 0)
    disk = server.get("disk_gb", 0)
    node = server.get("node") or server.get("node_name") or "—"
    prefix = f"`{index}.` " if index else ""
    head = f"{prefix}{pill(state)} {util.inline(name)} {type_icon(kind)} `{str(kind).upper()}`"
    if compact:
        return head
    specs = f"{ram} • {vcpu} vCPU • {disk} GB"
    tail = f" — {util.inline(node)}"
    expiry = server.get("expires_at")
    if expiry:
        tail += f" • {expiry_line(expiry)}"
    return f"{head}\n-# {specs}{tail}"


def node_card(node: Dict[str, Any], *, servers: int = 0, compact: bool = False) -> str:
    """One block per cluster node, used in the status embed."""
    name = str(node.get("name") or "node")
    status = node.get("status", NodeStatus.UNKNOWN)
    status = status.value if isinstance(status, NodeStatus) else str(status)
    host = node.get("host") or "—"
    types = node.get("types") or []
    if isinstance(types, (list, tuple)):
        types_label = " + ".join(str(t.value if isinstance(t, Virtualisation) else t).upper() for t in types)
    else:
        types_label = str(types).upper()
    driver = str(node.get("driver") or "ssh").upper()
    region = node.get("region") or ""
    load = node.get("load") or {}

    parked = bool(node.get("maintenance"))
    head = f"{node_pill(status)} **{name}** • `{driver}` • {types_label}"
    if parked:
        head += " • 🔧 `MAINTENANCE`"
    if compact:
        return head
    lines = [head, f"-# `{host}`{f' • {region}' if region else ''} • {servers} server(s)"]
    if load:
        cpu = float(load.get("cpu", 0) or 0)
        ram = float(load.get("ram", 0) or 0)
        disk = float(load.get("disk", 0) or 0)
        ram_used = int(load.get("ram_used_mb", 0) or 0)
        ram_total = int(load.get("ram_total_mb", 0) or 0)
        disk_used = float(load.get("disk_used_gb", 0) or 0)
        disk_total = float(load.get("disk_total_gb", 0) or 0)
        ram_label = f"`{ram_used / 1024:.1f}/{ram_total / 1024:.0f} GB` ({ram:.0f}%)" if ram_total >= 1024 else f"`{ram:.0f}%`"
        disk_label = f"`{disk_used:.0f}/{disk_total:.0f} GB` ({disk:.0f}%)" if disk_total > 0 else f"`{disk:.0f}%`"
        lines.append(
            f"-# CPU {util.heat_bar(cpu / 100, 8)} `{cpu:.0f}%` · "
            f"RAM {ram_label} · DISK {disk_label}"
        )
        net_in = float(load.get("net_in", 0) or 0)
        net_out = float(load.get("net_out", 0) or 0)
        up_sec = float(load.get("uptime", 0) or 0)
        if net_in > 0 or net_out > 0 or up_sec > 0:
            def _r(bps: float) -> str:
                return f"{bps / (1024 * 1024):.2f} MB/s" if bps >= 1024 * 1024 else f"{bps / 1024:.1f} KB/s"
            net_bits = [f"↓ `{_r(net_in)}`", f"↑ `{_r(net_out)}`"]
            if up_sec > 0:
                net_bits.append(f"up `{util.format_duration(up_sec)}`")
            lines.append("-# " + " • ".join(net_bits))
    return "\n".join(lines)


def plan_card(plan: Any, *, index: Optional[int] = None, mode: str = "invite",
              active: bool = False) -> str:
    """A plan rendered for the ``!plans`` embed and the claim/deploy dropdowns."""
    prefix = f"`{index}.` " if index else ""
    badge = " — **ACTIVE**" if active else ""
    ram = util.mb_to_text(plan.ram_mb)
    cost = (
        f"🎟️ **{plan.cost} invite(s)**" if mode == "invite"
        else (f"💳 **{plan.price:,.2f} {plan.currency}**/{plan.period_days}d" if plan.price
              else "🆓 **Free**")
    )
    specs = f"{ram} RAM • {plan.vcpu} vCPU • {plan.disk_gb} GB • {plan.max_servers} server(s)"
    extras = f" • {plan.ports} port(s)" if plan.ports else ""
    types = " + ".join(t.value.upper() for t in plan.allowed_types)
    lifetime = f" • {plan.lifetime_days} days" if plan.lifetime_days else " • no expiry"
    line = f"{prefix}**{plan.name}**{badge} — {cost}\n-# {specs}{extras}{lifetime} • `{types}`"
    if plan.premium_features:
        line += f"\n-# ✨ {util.human_list(plan.premium_features, limit=4)}"
    return line


def compare_table(plans: Sequence[Any], *, mode: str = "invite") -> str:
    """Side-by-side plan matrix for a code block (mobile friendly)."""
    if not plans:
        return "no plans configured"
    headers = ["PLAN"]
    for plan in plans:
        headers.append(util.truncate(plan.name, 12).upper())
    rows: List[List[str]] = []

    def row(label: str, pick: Any) -> None:
        rows.append([label] + [str(pick(plan)) for plan in plans])

    if mode == "invite":
        row("INVITES", lambda p: p.cost)
    else:
        row("PRICE", lambda p: f"{p.price:,.2f}" if p.price else "free")
    row("SERVERS", lambda p: p.max_servers)
    row("RAM", lambda p: util.mb_to_text(p.ram_mb).replace(" ", ""))
    row("VCPU", lambda p: p.vcpu)
    row("DISK", lambda p: f"{p.disk_gb}GB")
    row("PORTS", lambda p: p.ports)
    row("DAYS", lambda p: p.lifetime_days or "∞")
    row("SSH", lambda p: "yes" if p.allow_ssh else "no")
    row("TYPES", lambda p: "+".join(t.value for t in p.allowed_types))
    return util.table(rows, headers)


def stat_grid(stats: Dict[str, Any], *, columns: int = 2) -> List[Tuple[str, str]]:
    """Turn a stats dict into embed field pairs with meters where it helps."""
    fields: List[Tuple[str, str]] = []
    for key, value in stats.items():
        label = key.replace("_", " ").title()
        if isinstance(value, (int, float)) and key.endswith(("_pct", "_percent")):
            fields.append((label, meter(float(value) / 100, label=None)))
        else:
            fields.append((label, util.inline(value)))
    return fields


def credits(theme: Theme = DEFAULT_THEME) -> str:
    """The mandatory branding line."""
    return f"-# ✨ {theme.credit}"


def banner(theme: Theme = DEFAULT_THEME) -> str:
    """Header used by ``!help`` and ``!about``."""
    lines = [f"### {theme.branding.name}"]
    if theme.branding.tagline:
        lines.append(theme.branding.tagline)
    lines.append(credits(theme))
    return "\n".join(lines)


__all__ = [
    "DEFAULT_COLOURS", "DEFAULT_THEME", "FRAME_ARROWS", "FRAME_DOTS", "FRAME_PULSE",
    "STATUS_COLOURS", "STATUS_GLYPHS", "STEP_ICONS", "Theme", "TYPE_ICONS", "add_field",
    "add_fields", "bar", "banner", "code", "compare_table", "credits", "divider",
    "duration_line", "embed", "error", "expiry_line", "info", "key_value", "loading",
    "meter", "neutral", "node_card", "node_pill", "pill", "plan_card",
    "quota", "section", "server_card", "stat_grid", "success", "trend", "type_icon",
    "type_label", "warning",
]
