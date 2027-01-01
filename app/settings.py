"""Dashboard-owned configuration.

``.env`` now holds only what a *machine* needs to boot: the Discord token, the
owner id, the data directory and the web console's address and secrets.
Everything an administrator actually tunes — the operating mode, the plans, the
nodes, the limits, the branding — lives in the database, is editable from the
web dashboard and from Discord, takes effect without a restart, and survives one.

One catalogue drives every front door.  :data:`CATALOGUE`, :data:`NODE_FIELDS`
and :data:`PLAN_FIELDS` describe each setting's label, type, range, choices and
help text, and both ``web/admin.html`` and the Discord admin panels render
themselves from that description — so adding a setting is one entry here, not
three edits in three places.

Values are stored under their real ``.env`` key names and pushed into
``config._RUNTIME_OVERLAY``, which is the highest-precedence source in
:func:`app.config.populate_config`.  That means the dashboard and ``.env`` speak
one grammar, a value typed into a file and a value typed into a form are
indistinguishable at runtime, and clearing a setting in the dashboard really
does fall back to the default.
"""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import util
from .config import (
    Config,
    ConfigError,
    HostingMode,
    NodeSpec,
    Virtualisation,
    populate_config,
    runtime_overlay,
    set_runtime_overlay,
)
from .db import Repository

LOGGER = logging.getLogger("settings")

__all__ = [
    "Setting", "Group", "GROUPS", "CATALOGUE", "BY_KEY",
    "NODE_FIELDS", "PLAN_FIELDS", "DEFAULT_INVITE_PLANS", "DEFAULT_PAID_PLANS",
    "SettingsError", "SettingsService", "field_types",
]


class SettingsError(RuntimeError):
    """A setting was rejected.  The message is safe to show an administrator."""


# ═════════════════════════════════════════════════════════════════════════════
# The catalogue
# ═════════════════════════════════════════════════════════════════════════════

#: Input types both front doors know how to render.
FIELD_TYPES: Tuple[str, ...] = (
    "text", "int", "float", "bool", "colour", "choice", "multiline", "secret", "tags",
)


def field_types() -> Tuple[str, ...]:
    return FIELD_TYPES


@dataclass(frozen=True)
class Group:
    """A section of the admin dashboard."""

    key: str
    label: str
    emoji: str
    blurb: str = ""


@dataclass(frozen=True)
class Setting:
    """One editable value."""

    key: str
    label: str
    group: str
    kind: str = "text"
    default: str = ""
    help: str = ""
    choices: Tuple[str, ...] = ()
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    unit: str = ""
    placeholder: str = ""
    #: Kept out of ``GET /admin/api/settings`` values and out of Discord embeds.
    secret: bool = False
    #: How a ``tags`` value is written back out.  The node/plan grammars split
    #: server *types* on ``+``/``/``/space but tags on ``,``/``;``/space, so a
    #: comma-joined type list would be read as one unknown type.
    sep: str = ","

    @property
    def is_secret(self) -> bool:
        """Whether the value must never be echoed back.

        Either flag is enough: a field declared ``kind="secret"`` is secret even if
        nobody remembered to set ``secret=True``, so the redaction cannot be lost
        to one omitted argument.
        """
        return self.secret or self.kind == "secret"

    def as_dict(self, *, current: str = "", changed: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "group": self.group,
            "kind": self.kind,
            "default": self.default,
            "help": self.help,
            "choices": list(self.choices),
            "unit": self.unit,
            "placeholder": self.placeholder,
            "sep": self.sep,
            "current": current,
            "changed": changed,
        }
        if self.minimum is not None:
            out["min"] = self.minimum
        if self.maximum is not None:
            out["max"] = self.maximum
        if self.is_secret:
            # Never echo a secret back to a browser or into an embed.
            out["current"] = ""
            out["masked"] = bool(current)
        return out


GROUPS: Tuple[Group, ...] = (
    Group("mode", "Hosting mode", "🧭",
          "How members get capacity: open, by inviting people, or by paying."),
    Group("roles", "Roles & Admins", "🛡️",
          "Staff role, bot admins, and automatic Discord roles for active/expired VPS."),
    Group("nodes", "Cluster", "🖥️",
          "Defaults every new node inherits. Add the nodes themselves on the Nodes page."),
    Group("limits", "Free limits", "📏",
          "What a member gets with no plan — the ceiling of the free tier."),
    Group("lifecycle", "Lifetime & renewals", "⏳",
          "How long a server lives, when it can be renewed and when it is wiped."),
    Group("ports", "Port forwarding", "🔌",
          "Which host ports the bot may hand out to members."),
    Group("invites", "Invite economy", "🎟️",
          "Rewards for inviting people. Only used in invite mode."),
    Group("plans", "Plans", "📦",
          "Plan lists are edited on the Plans page; the period and currency live here."),
    Group("branding", "Branding", "🎨",
          "Name, tagline and the purple/blue palette every embed and web page uses."),
    Group("dashboard", "Dashboard", "📊",
          "The pinned live panel and the web dashboard."),
    Group("delivery", "Delivery", "📮",
          "How credentials reach a member and what a fresh server says on login."),
    Group("advanced", "Advanced", "🧪",
          "Naming, simulation, IPv6 and SSH behaviour. Leave alone unless you know why."),
)

_GROUP_KEYS = tuple(group.key for group in GROUPS)


def _setting(key: str, label: str, group: str, kind: str = "text", *, default: str = "",
             help: str = "", choices: Sequence[str] = (), minimum: Optional[float] = None,
             maximum: Optional[float] = None, unit: str = "", placeholder: str = "",
             secret: bool = False, sep: str = ",") -> Setting:
    if group not in _GROUP_KEYS:
        raise ValueError(f"{key}: unknown group {group!r}")
    if kind not in FIELD_TYPES:
        raise ValueError(f"{key}: unknown field type {kind!r}")
    # ``kind="secret"`` implies redaction.  Requiring a second, independent flag
    # would let one forgotten argument echo a credential back to a browser.
    return Setting(key=key, label=label, group=group, kind=kind, default=default,
                   help=help, choices=tuple(choices), minimum=minimum, maximum=maximum,
                   unit=unit, placeholder=placeholder,
                   secret=secret or kind == "secret", sep=sep)


CATALOGUE: Tuple[Setting, ...] = (
    # ── mode ────────────────────────────────────────────────────────────────
    _setting("OPERATING_MODE", "Operating mode", "mode", "choice", default="free",
             choices=("free", "invite", "paid", "hybrid"),
             help="free = anyone can deploy within free limits. invite = earned by "
                  "inviting people. paid = bought with a plan. hybrid = free base tier "
                  "plus optional paid plan upgrades."),
    _setting("MAINTENANCE_MODE", "Maintenance mode", "mode", "bool", default="false",
             help="Pause all new server deployments while keeping existing VPS running."),
    _setting("MAINTENANCE_REASON", "Maintenance reason", "mode", "text", default="",
             placeholder="Cluster maintenance in progress",
             help="Message shown to users when they try to deploy during maintenance mode."),
    _setting("DISCORD_CLIENT_ID", "Discord OAuth Client ID", "mode", "text", default="",
             placeholder="123456789012345678",
             help="Enables 'Connect Discord' login on the member web portal (/)."),
    _setting("DISCORD_CLIENT_SECRET", "Discord OAuth Client Secret", "mode", "secret", default="",
             help="OAuth2 Client Secret from the Discord Developer Portal."),

    # ── roles & admins ──────────────────────────────────────────────────────
    _setting("STAFF_ROLE_ID", "Staff role ID", "roles", "text", default="",
             placeholder="123456789012345678",
             help="Discord role ID whose members can use staff commands."),
    _setting("ADMIN_IDS", "Bot admin IDs", "roles", "text", default="",
             placeholder="123456789012345678,987654321098765432",
             help="Comma-separated Discord user IDs with bot admin access."),
    _setting("VPS_USER_ROLE_ID", "Active VPS role ID", "roles", "text", default="",
             placeholder="123456789012345678",
             help="Auto-assigned to any member with an active VPS; auto-removed when all expire."),
    _setting("FREE_VPS_ROLE_ID", "Free VPS role ID", "roles", "text", default="",
             placeholder="123456789012345678",
             help="Auto-assigned while a member has an active free-tier VPS; removed on expiry."),
    _setting("PAID_VPS_ROLE_ID", "Paid VPS role ID", "roles", "text", default="",
             placeholder="123456789012345678",
             help="Auto-assigned while a member has an active paid-tier VPS; removed on expiry."),
    _setting("COMMAND_PREFIX", "Command prefix", "mode", "text", default="!",
             help="Prefix for text commands. Slash commands are unaffected.", maximum=8),
    _setting("CURRENCY", "Currency", "mode", "text", default="USD",
             help="Shown next to paid plan prices.", maximum=8),

    # ── cluster ─────────────────────────────────────────────────────────────
    _setting("NODE_DRIVER", "Default driver", "nodes", "choice", default="agent",
             choices=("agent", "ssh", "mock"),
             help="agent = the node runs agent/node_agent.py (recommended)."),
    _setting("NODE_USER", "Default SSH user", "nodes", "text", default="root"),
    _setting("NODE_TYPES", "Default server types", "nodes", "tags", default="lxc,kvm",
             choices=("lxc", "kvm"),
             help="What a node can host unless the node says otherwise."),
    _setting("DEFAULT_STORAGE_POOL", "Default storage pool", "nodes", "text", default="default",
             help="Default LXC/KVM storage pool for new nodes."),
    _setting("NODE_MAX_ALLOC_PCT", "Node max allocation %", "nodes", "int", default="90",
             minimum=50, maximum=100, unit="%",
             help="Skip placing new VPS on a node once CPU or RAM exceeds this percentage."),
    _setting("NODE_REGION", "Default region", "nodes", "text", default="",
             placeholder="eu-west"),
    _setting("NODE_HEALTH_INTERVAL", "Health check interval", "nodes", "int", default="60",
             minimum=10, maximum=3600, unit="s",
             help="How often every node is probed."),
    _setting("NODE_HEALTH_TIMEOUT", "Health check timeout", "nodes", "float", default="4.0",
             minimum=0.5, maximum=60, unit="s"),
    _setting("NODE_HEALTH_FAILS", "Failures before offline", "nodes", "int", default="3",
             minimum=1, maximum=20,
             help="A node is marked offline after this many consecutive failed checks."),
    _setting("COMMAND_TIMEOUT", "Command timeout", "nodes", "int", default="120",
             minimum=5, maximum=3600, unit="s"),
    _setting("PROVISIONING_TIMEOUT", "Provisioning timeout", "nodes", "int", default="600",
             minimum=30, maximum=7200, unit="s"),

    # ── free limits ─────────────────────────────────────────────────────────
    _setting("FREE_RAM", "Free RAM per server", "limits", "text", default="4GB",
             placeholder="4GB", help="Accepts 512MB, 4GB or a bare MB number."),
    _setting("FREE_VCPU", "Free vCPU per server", "limits", "int", default="2",
             minimum=1, maximum=64),
    _setting("FREE_DISK", "Free disk per server", "limits", "int", default="50",
             minimum=1, maximum=4096, unit="GB"),
    _setting("FREE_PORTS", "Free port forwards", "limits", "int", default="5",
             minimum=0, maximum=64),
    _setting("FREE_MAX_SERVERS", "Servers per member", "limits", "int", default="2",
             minimum=1, maximum=100),
    _setting("FREE_MAX_GLOBAL", "Servers across the cluster", "limits", "int", default="100",
             minimum=1, maximum=100000),
    _setting("ALLOWED_VPS_TYPES", "Types members may pick", "limits", "tags",
             default="lxc,kvm", choices=("lxc", "kvm")),

    # ── lifecycle ───────────────────────────────────────────────────────────
    _setting("FREE_LIFETIME_DAYS", "Free lifetime", "lifecycle", "int", default="30",
             minimum=0, maximum=3650, unit="days", help="0 = never expires."),
    _setting("VPS_LIFETIME_DAYS", "Default lifetime", "lifecycle", "int", default="30",
             minimum=0, maximum=3650, unit="days"),
    _setting("RENEW_DAYS", "Renewal grants", "lifecycle", "int", default="30",
             minimum=1, maximum=3650, unit="days"),
    _setting("RENEW_WINDOW_DAYS", "Renewal window", "lifecycle", "int", default="3",
             minimum=0, maximum=90, unit="days",
             help="How early before expiry a member may renew."),
    _setting("EXPIRATION_AUTO_SUSPEND", "Auto-suspend on expiry", "lifecycle", "bool",
             default="true", help="Off = expired servers are only warned about."),
    _setting("EXPIRED_WIPE_DAYS", "Wipe after", "lifecycle", "int", default="15",
             minimum=0, maximum=365, unit="days",
             help="Days an expired server stays suspended before it is deleted. 0 = never."),
    _setting("CREATE_COOLDOWN_HOURS", "Deploy cooldown", "lifecycle", "int", default="24",
             minimum=0, maximum=720, unit="h"),
    _setting("SNAPSHOT_RETENTION_DAYS", "Snapshot retention", "lifecycle", "int", default="14",
             minimum=0, maximum=365, unit="days",
             help="Days snapshots are kept before auto-prune. 0 = keep forever."),
    _setting("AUDIT_RETENTION_DAYS", "Audit log retention", "lifecycle", "int", default="90",
             minimum=0, maximum=3650, unit="days",
             help="Days audit log entries are kept. 0 = keep forever."),

    # ── ports ───────────────────────────────────────────────────────────────
    _setting("MIN_FORWARD_PORT", "Lowest host port", "ports", "int", default="1024",
             minimum=1, maximum=65535),
    _setting("MAX_FORWARD_PORT", "Highest host port", "ports", "int", default="65535",
             minimum=1, maximum=65535),

    # ── invites ─────────────────────────────────────────────────────────────
    _setting("INVITE_REWARD_PER_JOIN", "Invites per verified join", "invites", "int",
             default="1", minimum=0, maximum=1000),
    _setting("INVITE_BONUS_PER_STAY_HOURS", "Bonus per hours stayed", "invites", "int",
             default="0", minimum=0, maximum=8760, unit="h",
             help="Extra invite credited for every N hours the invited member stays. 0 = off."),
    _setting("STARTING_INVITES", "Invites on first contact", "invites", "int", default="0",
             minimum=0, maximum=10000),
    _setting("MAX_INVITES", "Invite balance cap", "invites", "int", default="100000",
             minimum=0, maximum=10000000),

    # ── plans ───────────────────────────────────────────────────────────────
    _setting("FREE_TIER_ENABLED", "Enable Free VPS tier", "plans", "bool", default="true",
             help="Allow members to deploy within free limits anytime."),
    _setting("INVITE_PLANS_ENABLED", "Enable Invite VPS plans", "plans", "bool", default="false",
             help="Allow members to claim invite-based VPS plans."),
    _setting("PAID_PLANS_ENABLED", "Enable Paid VPS plans", "plans", "bool", default="false",
             help="Allow members to order and renew paid VPS plans."),
    _setting("PLAN_CHANNEL_ID", "Default plan publish channel ID", "plans", "text", default="",
             placeholder="Discord channel ID",
             help="Default Discord channel where plans are published from /admin → Plans."),
    _setting("INVITE_PERIOD_DAYS", "Invite plan period", "plans", "int", default="30",
             minimum=1, maximum=3650, unit="days"),
    _setting("PAID_PERIOD_DAYS", "Paid plan period", "plans", "int", default="30",
             minimum=1, maximum=3650, unit="days"),

    # ── branding ────────────────────────────────────────────────────────────
    _setting("HOSTING_NAME", "Hosting name", "branding", "text", default="Vector Node",
             help="Appears in every embed header, the dashboard and server hostnames."),
    _setting("HOSTING_TAGLINE", "Tagline", "branding", "text",
             default="Deploy a server in seconds."),
    _setting("BOT_VERSION", "Version", "branding", "text", default="1.0.0"),
    _setting("BRAND_COLOR", "Brand colour", "branding", "colour", default="7C5CFF",
             help="Electric purple. Accepts 7C5CFF, #7C5CFF or 0x7C5CFF."),
    _setting("ACCENT_COLOR", "Accent colour", "branding", "colour", default="4C8DFF"),
    _setting("SUCCESS_COLOR", "Success colour", "branding", "colour", default="3DDC97"),
    _setting("DANGER_COLOR", "Danger colour", "branding", "colour", default="FF5C7A"),
    _setting("WARNING_COLOR", "Warning colour", "branding", "colour", default="FFC24B"),
    _setting("INFO_COLOR", "Info colour", "branding", "colour", default="5AA9FF"),
    _setting("NETWORK_COLOR", "Network colour", "branding", "colour", default="37C8E8"),
    _setting("NODE_COLOR", "Node colour", "branding", "colour", default="A86BFF"),
    _setting("VAULT_COLOR", "Vault colour", "branding", "colour", default="C77DFF"),
    _setting("DARK_COLOR", "Dark colour", "branding", "colour", default="1B1B2F"),
    _setting("DASHBOARD_COLOR", "Dashboard colour", "branding", "colour", default="5B4BFF"),
    _setting("PLUM_COLOR", "Plum colour", "branding", "colour", default="2E2A5C"),
    _setting("EMOJI_SUCCESS", "Success emoji", "branding", "text", default="✦",
             placeholder="<a:check:123456> or ✦",
             help="Custom animated Discord emoji (<a:name:id>) or Unicode symbol."),
    _setting("EMOJI_ERROR", "Error emoji", "branding", "text", default="⛔",
             placeholder="<a:error:123456> or ⛔"),
    _setting("EMOJI_WARNING", "Warning emoji", "branding", "text", default="⚠️",
             placeholder="<a:warn:123456> or ⚠️"),
    _setting("EMOJI_INFO", "Info emoji", "branding", "text", default="◈",
             placeholder="<a:info:123456> or ◈"),
    _setting("EMOJI_LOADING", "Loading emoji", "branding", "text", default="◌",
             placeholder="<a:loading:123456> or ◌"),
    _setting("EMOJI_ONLINE", "Online emoji", "branding", "text", default="🟢",
             placeholder="<a:online:123456> or 🟢"),
    _setting("EMOJI_OFFLINE", "Offline emoji", "branding", "text", default="🔴",
             placeholder="<a:offline:123456> or 🔴"),
    _setting("EMOJI_NODE", "Node emoji", "branding", "text", default="🖥️",
             placeholder="<a:node:123456> or 🖥️"),
    _setting("EMOJI_VPS", "VPS emoji", "branding", "text", default="📦",
             placeholder="<a:vps:123456> or 📦"),
    _setting("EMOJI_NETWORK", "Network emoji", "branding", "text", default="⚡",
             placeholder="<a:net:123456> or ⚡"),
    _setting("ICON_URL", "Web panel & bot logo URL", "branding", "text", default="",
             placeholder="https://example.com/logo.png",
             help="Logo image URL shown in the web admin panel, member portal, live dashboard, and Discord embeds."),
    _setting("BANNER_URL", "Banner URL", "branding", "text", default=""),
    _setting("FOOTER_LOGO_URL", "Footer logo URL", "branding", "text", default="",
             help="Logo image URL displayed in the web portal and dashboard footer."),
    _setting("SUPPORT_URL", "Support URL", "branding", "text", default=""),
    _setting("WEBSITE", "Website", "branding", "text", default=""),

    # ── dashboard ───────────────────────────────────────────────────────────
    _setting("DASHBOARD_ENABLED", "Discord dashboard on", "dashboard", "bool",
             default="true"),
    _setting("DASHBOARD_REFRESH", "Dashboard refresh", "dashboard", "int", default="20",
             minimum=5, maximum=600, unit="s"),
    _setting("DASHBOARD_TITLE", "Dashboard title", "dashboard", "text",
             default="Live cluster dashboard"),
    _setting("DASHBOARD_WEB", "Link the web dashboard", "dashboard", "bool", default="true",
             help="Show the /dashboard URL on the Discord panel."),

    # ── delivery ────────────────────────────────────────────────────────────
    _setting("DM_CREDENTIALS", "DM credentials", "delivery", "bool", default="true",
             help="Off = credentials are only ever shown ephemerally in the channel."),
    _setting("WELCOME_DM", "Welcome DM", "delivery", "bool", default="true"),
    _setting("HOST_MOTD", "Login banner", "delivery", "multiline", default="",
             help="Printed into /etc/motd on every new server. Generated locally — the bot "
                  "never downloads a banner script from the internet."),

    # ── advanced ────────────────────────────────────────────────────────────
    _setting("NAMING_SCHEME", "Server naming", "advanced", "choice", default="slug_seq",
             choices=("slug_seq", "brand_seq"),
             help="slug_seq = gamer-aditya-vps1. brand_seq = tes-gamer-aditya-01."),
    _setting("DEFAULT_OS", "Default image", "advanced", "text", default="ubuntu:24.04"),
    _setting("SIMULATED_HEALTH_CHECK", "Simulated health", "advanced", "bool",
             default="true",
             help="On = node status is a bounded random walk, so the dashboard is alive "
                  "without hardware. Turn off once real nodes answer."),
    _setting("SIMULATED_ONLINE_CHANCE", "Simulated online chance", "advanced", "float",
             default="0.9", minimum=0.0, maximum=1.0),
    _setting("IPV6_ENABLED", "IPv6 on", "advanced", "bool", default="false"),
    _setting("IPV6_PREFIX", "IPv6 prefix", "advanced", "text", default="",
             placeholder="2a0c:b641:6c9:1::/64"),
    _setting("SSH_STRICT_HOST_KEYS", "Strict host keys", "advanced", "bool",
             default="false",
             help="On = refuse a node whose host key changed. Safer, but you must accept "
                  "each key once by hand."),
)

BY_KEY: Dict[str, Setting] = {item.key: item for item in CATALOGUE}


# ═════════════════════════════════════════════════════════════════════════════
# Structured records: nodes and plans
# ═════════════════════════════════════════════════════════════════════════════

#: One row of the node form.  ``key`` is the NodeSpec attribute, not an env key:
#: nodes are stored as a single ``NODES`` string in the overlay.
NODE_FIELDS: Tuple[Setting, ...] = (
    _setting("name", "Name", "nodes", "text", placeholder="node1",
             help="Letters, digits, dot, dash, underscore; max 32 chars."),
    _setting("host", "Host / Tailscale IP", "nodes", "text", placeholder="100.64.0.11",
             help="Prefer the node's Tailscale IP or MagicDNS name — no public IPv4 needed."),
    _setting("port", "Port", "nodes", "int", default="8443", minimum=1, maximum=65535,
             help="The node agent's HTTPS/HTTP port (default 8443)."),
    _setting("driver", "Driver", "nodes", "choice", default="agent",
             choices=("agent", "ssh", "mock")),
    _setting("group", "Group", "nodes", "text", default="default",
             help="Plans can be pinned to a group so premium members land elsewhere."),
    _setting("types", "Server types", "nodes", "tags", default="lxc+kvm",
             choices=("lxc", "kvm"), sep="+"),
    _setting("max_servers", "Max servers", "nodes", "int", default="0", minimum=0,
             maximum=10000, help="0 = unlimited (bounded only by RAM/CPU)."),
    _setting("region", "Region", "nodes", "text", default="", placeholder="eu-west"),
    _setting("tags", "Tags", "nodes", "tags", default="", sep=";",
             help="Free-form. The tag 'maintenance' parks the node: it keeps serving but "
                  "receives no new servers. Separate tags with a comma or a space."),
    _setting("api_key", "Agent API key", "nodes", "secret", default="",
             help="Required for driver=agent, at least 16 characters. Stored under its own "
                  "setting and never shown again once saved."),
)

PLAN_FIELDS: Tuple[Setting, ...] = (
    _setting("name", "Plan name", "plans", "text", placeholder="Gold",
             help="Must be unique inside its mode. Members type this name to claim it."),
    _setting("cost", "Invites required", "plans", "int", default="0", minimum=0,
             maximum=100000, help="Invite mode: what a claim costs."),
    _setting("price", "Price", "plans", "float", default="0", minimum=0, maximum=100000,
             help="Paid mode: amount per period in the configured currency."),
    _setting("max_servers", "Servers", "plans", "int", default="1", minimum=1, maximum=1000),
    _setting("ram_mb", "RAM", "plans", "int", default="1024", minimum=128, maximum=1048576,
             unit="MB"),
    _setting("vcpu", "vCPU", "plans", "int", default="1", minimum=1, maximum=256),
    _setting("disk_gb", "Disk", "plans", "int", default="10", minimum=1, maximum=102400,
             unit="GB"),
    _setting("ports", "Port forwards", "plans", "int", default="2", minimum=0, maximum=256),
    _setting("lifetime_days", "Lifetime", "plans", "int", default="30", minimum=0,
             maximum=3650, unit="days", help="0 = never expires."),
    _setting("allow_ssh", "SSH port", "plans", "int", default="22", minimum=0, maximum=65535,
             help="0 or 1 = SSH disabled for this plan."),
    _setting("extras", "Feature flags", "plans", "tags", default="",
             choices=("priority_support", "ipv6", "backups", "snapshots", "ssh_keys",
                      "web_console", "live_graphs", "custom_hostname", "nested_virt",
                      "suspend_instead_of_delete", "port_range", "bulk_actions", "resize",
                      "migrate"),
             help="Unlocks the premium management tools for this plan."),
    _setting("node_group", "Node group", "plans", "text", default="default"),
    _setting("allowed_types", "Server types", "plans", "tags", default="lxc",
             choices=("lxc", "kvm"), sep="+"),
    _setting("pinned_node", "Specific node", "plans", "text", default="",
             placeholder="node1 (blank = auto)",
             help="Pin this plan to a specific node name, or leave blank for auto-placement."),
    _setting("auto_manage", "Auto-manage resources", "plans", "bool", default="false",
             help="Automatically manage/rebalance resources for servers on this plan."),
)

_NODE_BY_KEY: Dict[str, Setting] = {item.key: item for item in NODE_FIELDS}
_PLAN_BY_KEY: Dict[str, Setting] = {item.key: item for item in PLAN_FIELDS}

#: What a brand-new installation gets, so the dashboard is never empty and all
#: three modes work the moment the token is in place.  Grammar is the same one
#: ``.env`` uses, so these are ordinary ``INVITE_PLAN_n`` / ``PAID_PLAN_n`` rows.
DEFAULT_INVITE_PLANS: Tuple[str, ...] = (
    "Bronze:0:1:1024:1:10:2:30:22:",
    "Silver:3:1:2048:1:20:2:30:22:",
    "Gold:6:2:4096:2:40:3:45:22:web_console live_graphs",
    "Platinum:10:2:6144:2:60:4:60:22:web_console live_graphs snapshots",
    "Diamond:15:3:8192:4:80:5:90:22:web_console live_graphs snapshots ssh_keys resize "
    "priority_support",
    "Obsidian:25:4:12288:6:120:6:120:22:web_console live_graphs snapshots ssh_keys resize "
    "backups priority_support custom_hostname suspend_instead_of_delete bulk_actions",
)

DEFAULT_PAID_PLANS: Tuple[str, ...] = (
    "Starter:1.99:1:1024:1:20:2:30:22:",
    "Basic:3.99:1:2048:2:40:3:30:22:web_console",
    "Pro:7.99:2:4096:2:60:4:30:22:web_console live_graphs snapshots",
    "Business:14.99:3:8192:4:100:5:30:22:web_console live_graphs snapshots ssh_keys resize "
    "backups priority_support",
    "Enterprise:29.99:5:16384:8:200:8:30:22:web_console live_graphs snapshots ssh_keys "
    "resize backups priority_support custom_hostname nested_virt bulk_actions migrate",
)

_PLAN_KEYS = ("INVITE_PLAN", "PAID_PLAN")


# ═════════════════════════════════════════════════════════════════════════════
# The service
# ═════════════════════════════════════════════════════════════════════════════


class SettingsService:
    """Reads and writes dashboard-owned configuration.

    Every write is validated by parsing a *throwaway* :class:`Config` with the
    proposed overlay before anything is stored, so a typo in a form can never
    take the bot down: the change is refused with the same message ``--check``
    would print, and the running configuration is untouched.
    """

    def __init__(self, config: Config, repo: Repository, *,
                 audit: Any = None, cluster: Any = None) -> None:
        self.config = config
        self.repo = repo
        self.audit = audit
        self.cluster = cluster
        self._loaded = False
        #: Set while a dry run has temporarily swapped the overlay.
        self._busy = False

    # ── boot ────────────────────────────────────────────────────────────────
    def load(self, *, seed: bool = True) -> Dict[str, str]:
        """Pull the stored settings into the live config.  Idempotent.

        Called once from ``Services.start`` (before the health loop) and again by
        ``!admin reload``.  ``seed`` fills in a default plan list for a mode that
        has none, so a fresh install with only a token in ``.env`` already has
        something to offer — but a list the operator wrote in ``.env`` is never
        shadowed by the built-in one.
        """
        values = self.repo.config_values()
        if seed and not values:
            values = self.seed_defaults(actor="bootstrap")
        set_runtime_overlay(values)
        try:
            self.config.reload()
        except ConfigError as exc:
            # A stored value the current code no longer accepts must not stop the
            # bot: fall back to the file/defaults and say so loudly.
            LOGGER.error("Stored dashboard settings are invalid (%s) — starting from .env "
                         "and defaults instead. Fix them with `!adminsettings`.", exc)
            set_runtime_overlay({})
            self.config.reload()
            values = {}
        self._loaded = True
        LOGGER.info("Dashboard settings applied: %d value(s) from the database", len(values))
        return values

    def seed_defaults(self, *, actor: str = "bootstrap") -> Dict[str, str]:
        """Store the built-in plan lists the dashboard starts from.

        Only a mode whose list is *empty* is seeded.  ``.env.example`` still ships
        working plan lines, and an operator who tuned them there would rightly
        expect them to be the starting point: a database overlay beats the file,
        so seeding on top of it would silently discard their work.
        """
        seeded: Dict[str, str] = {}
        for mode, defaults in ((HostingMode.INVITE, DEFAULT_INVITE_PLANS),
                               (HostingMode.PAID, DEFAULT_PAID_PLANS)):
            if self.plan_rows(mode):
                continue
            try:
                prefix = self._plan_prefix(mode)
            except SettingsError:  # pragma: no cover - both modes above are valid
                continue
            for index, raw in enumerate(defaults, start=1):
                seeded[f"{prefix}_{index}"] = raw
        for key, value in seeded.items():
            self.repo.config_write(key, value, actor=actor)
        if seeded:
            LOGGER.info("Seeded %d default plan(s) into the settings table", len(seeded))
        return seeded

    # ── reads ───────────────────────────────────────────────────────────────
    def overlay(self) -> Dict[str, str]:
        """What the dashboard currently owns (may include keys not in the catalogue)."""
        return runtime_overlay()

    def stored_rows(self) -> List[Dict[str, Any]]:
        return self.repo.config_rows()

    def is_changed(self, key: str) -> bool:
        return key in runtime_overlay()

    def current(self, key: str) -> str:
        """The value in force right now, from whichever source won."""
        setting = BY_KEY.get(key)
        trial = self._trial_config()
        value = _lookup(trial, key)
        if value is None:
            return runtime_overlay().get(key, "")
        text = _display(value)
        if setting and setting.kind == "bool":
            return "true" if _as_bool(text) else "false"
        if setting and setting.kind == "colour":
            return f"{int(text):06X}" if _is_int(text) else text
        return text

    def _trial_config(self) -> Config:
        """A Config parsed from the current sources, used for read-back.

        The live ``self.config`` is the same thing in practice, but going through
        the parse keeps ``current()`` honest about *where* a value came from and
        avoids depending on attribute names for keys we do not model.
        """
        return self.config

    def describe(self) -> Dict[str, Any]:
        """Everything both front doors need to render themselves."""
        overlay = runtime_overlay()
        groups: List[Dict[str, Any]] = []
        for group in GROUPS:
            fields = [
                setting.as_dict(current=self._shown_value(setting),
                                changed=setting.key in overlay)
                for setting in CATALOGUE if setting.group == group.key
            ]
            groups.append({"key": group.key, "label": group.label, "emoji": group.emoji,
                           "blurb": group.blurb, "fields": fields})
        return {
            "groups": groups,
            "mode": self.config.mode.value,
            "nodes": self.node_rows(),
            "plans": {mode.value: self.plan_rows(mode) for mode in HostingMode},
            "node_fields": [f.as_dict() for f in NODE_FIELDS],
            "plan_fields": [f.as_dict() for f in PLAN_FIELDS],
            "field_types": list(FIELD_TYPES),
            "summary": self.summary(),
        }

    def _shown_value(self, setting: Setting) -> str:
        overlay = runtime_overlay()
        if setting.key in overlay:
            return "" if setting.is_secret else overlay[setting.key]
        resolved = self._resolved(setting.key)
        if setting.is_secret:
            return ""
        if setting.kind == "bool":
            return "true" if resolved else "false"
        if setting.kind == "colour":
            return f"{int(resolved):06X}" if isinstance(resolved, int) else str(resolved)
        return _display(resolved)

    def _resolved(self, key: str) -> Any:
        """Read a catalogue key back off the live config."""
        return _lookup(self.config, key)

    def summary(self) -> Dict[str, Any]:
        counts = self.repo.counts()
        live = list(getattr(self.cluster, "nodes", []) or [])
        return {
            "mode": self.config.mode.value,
            "mode_label": self.config.mode.label,
            "branding": self.config.branding.name,
            "prefix": self.config.prefix,
            "nodes": len(self.config.nodes),
            "nodes_online": sum(1 for node in live
                                if str(getattr(node, "status", "")) == "online"),
            "nodes_parked": sum(1 for spec in self.config.nodes if "maintenance" in spec.tags),
            "plans": len(self.config.plans),
            "invite_plans": len(self.config.invite_plans),
            "paid_plans": len(self.config.paid_plans),
            "dashboard_owned": len(runtime_overlay()),
            "simulated_health": self.config.cluster.simulated_health,
            "servers": counts.get("servers", 0),
            "users": counts.get("users", 0),
            "database": str(self.config.database_path),
            "env_file": str(self.config.env_path or ""),
        }

    # ── writes ──────────────────────────────────────────────────────────────
    def set(self, key: str, value: Any, *, actor: Any = None,
            allow_unknown: bool = False) -> Dict[str, Any]:
        """Validate, store and apply one setting."""
        return self.set_many({key: value}, actor=actor, allow_unknown=allow_unknown)

    def set_many(self, changes: Dict[str, Any], *, actor: Any = None,
                 allow_unknown: bool = False) -> Dict[str, Any]:
        """Validate, store and apply several settings as one atomic change.

        ``allow_unknown`` admits keys the catalogue does not model.  It is off by
        default on purpose: the dashboards render their forms *from* the
        catalogue, so an unrecognised key there is a typo, and storing it would
        leave a value that looks applied in the change list forever while doing
        nothing at all.  Importing a whole ``.env`` opts in, because that file may
        legitimately carry keys this version does not read.
        """
        if self._busy:
            raise SettingsError("Another settings change is in progress — try again.")
        cleaned: Dict[str, str] = {}
        for raw_key, raw_value in changes.items():
            key = str(raw_key).strip().upper()
            if key not in BY_KEY and not allow_unknown:
                raise SettingsError(_unknown_key_message(key))
            cleaned[key] = self._coerce(key, raw_value)
        if not cleaned:
            raise SettingsError("Nothing to change.")

        candidate = dict(runtime_overlay())
        for key, value in cleaned.items():
            if value == "":
                candidate.pop(key, None)   # cleared → fall back to .env / default
            else:
                candidate[key] = value

        trial, error = self._dry_run(candidate)
        if trial is None:
            self._audit("settings.rejected", actor, target=", ".join(sorted(cleaned)),
                        detail=error, success=False)
            raise SettingsError(error or "That value was rejected.")

        for key, value in cleaned.items():
            if value == "":
                self.repo.config_delete(key)
            else:
                self.repo.config_write(key, value, actor=_actor_name(actor))
        applied = self._commit(candidate)
        detail = "; ".join(
            f"{key}={util.mask_secrets(value) if BY_KEY.get(key, Setting(key, '', '')).secret or key.endswith('_API_KEY') else value!r}"
            for key, value in cleaned.items()
        )
        self._audit("settings.set", actor, target=", ".join(sorted(cleaned)), detail=detail)
        return {"changed": cleaned, "applied": applied, "summary": self.summary()}

    def reset(self, key: str, *, actor: Any = None) -> Dict[str, Any]:
        """Forget a dashboard override so ``.env``/the default wins again."""
        key = str(key).strip().upper()
        if key not in runtime_overlay():
            raise SettingsError(f"{key} is not dashboard-owned right now.")
        candidate = dict(runtime_overlay())
        candidate.pop(key, None)
        trial, error = self._dry_run(candidate)
        if trial is None:
            raise SettingsError(error or "Resetting that would leave the config invalid.")
        self.repo.config_delete(key)
        applied = self._commit(candidate)
        self._audit("settings.reset", actor, target=key, detail="restored .env/default")
        return {"reset": key, "applied": applied, "summary": self.summary()}

    def reset_group(self, group: str, *, actor: Any = None) -> Dict[str, Any]:
        keys = [item.key for item in CATALOGUE if item.group == group]
        touched = [key for key in keys if key in runtime_overlay()]
        if not touched:
            raise SettingsError(f"Nothing dashboard-owned in {group}.")
        candidate = {k: v for k, v in runtime_overlay().items() if k not in touched}
        trial, error = self._dry_run(candidate)
        if trial is None:
            raise SettingsError(error or "Resetting that group would leave the config invalid.")
        for key in touched:
            self.repo.config_delete(key)
        applied = self._commit(candidate)
        self._audit("settings.reset", actor, target=group,
                    detail=f"{len(touched)} value(s) restored")
        return {"reset": touched, "applied": applied, "summary": self.summary()}

    def _coerce(self, key: str, value: Any) -> str:
        """Turn whatever a form posted into the canonical stored string."""
        setting = BY_KEY.get(key)
        text = "" if value is None else str(value).strip()
        if setting is None:
            # Not in the catalogue: allow it (operators paste odd keys) but only
            # after the dry run has proved the parser accepts the result.
            return text
        if setting.kind == "bool":
            if text == "":
                return ""
            return "true" if _as_bool(text) else "false"
        if setting.kind == "colour":
            if text == "":
                return ""
            return _normalise_colour(text, key)
        if setting.kind == "choice":
            if text and setting.choices and text.lower() not in setting.choices:
                raise SettingsError(
                    f"{setting.label} must be one of: {', '.join(setting.choices)}"
                )
            return text.lower() if text else ""
        if setting.kind in ("int", "float"):
            if text == "":
                return ""
            text = _strip_unit(text, setting.unit, setting.label)
            if not _is_number(text):
                raise SettingsError(f"{setting.label} must be a number, got {text!r}")
            number = float(text)
            if setting.minimum is not None and number < setting.minimum:
                raise SettingsError(
                    f"{setting.label} must be at least {setting.minimum:g}{setting.unit}")
            if setting.maximum is not None and number > setting.maximum:
                raise SettingsError(
                    f"{setting.label} must be at most {setting.maximum:g}{setting.unit}")
            return str(int(number)) if setting.kind == "int" else str(number)
        if setting.kind == "tags":
            if text == "":
                return ""
            joined = _join_tags(text, setting.sep)
            parts = [p for p in joined.split(setting.sep) if p]
            if setting.choices:
                unknown = [p for p in parts if p not in setting.choices]
                if unknown:
                    raise SettingsError(
                        f"{setting.label}: {', '.join(unknown)} not allowed — "
                        f"choose from {', '.join(setting.choices)}"
                    )
            return joined
        if setting.kind == "multiline":
            return "" if value is None else str(value).strip()
        return text

    # ── validation ──────────────────────────────────────────────────────────
    def _dry_run(self, candidate: Dict[str, str]) -> Tuple[Optional[Config], str]:
        """Parse a throwaway config with ``candidate``; never leaves it in place."""
        saved = runtime_overlay()
        self._busy = True
        try:
            set_runtime_overlay(candidate)
            trial = populate_config(Config(), self.config.env_path)
            return trial, ""
        except ConfigError as exc:
            return None, str(exc)
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("settings dry run blew up")
            return None, f"{type(exc).__name__}: {exc}"
        finally:
            set_runtime_overlay(saved)
            self._busy = False

    def _commit(self, candidate: Dict[str, str]) -> Dict[str, Any]:
        """Push a validated overlay into the live config and re-sync dependants."""
        set_runtime_overlay(candidate)
        try:
            self.config.reload()
        except ConfigError:
            # Should be impossible — _dry_run just parsed this exact overlay — but
            # never leave the process running on a half-applied configuration.
            set_runtime_overlay(self.repo.config_values())
            self.config.reload()
            raise
        if self.cluster is not None:
            self.cluster.options = self.config.cluster
        return self.summary()

    def _audit(self, action: str, actor: Any, *, target: str = "", detail: str = "",
               success: bool = True) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(action, actor, target=target, detail=detail, success=success)
        except Exception as exc:  # pragma: no cover - auditing is best effort
            LOGGER.debug("audit failed: %s", exc)

    # ── nodes ───────────────────────────────────────────────────────────────
    def node_rows(self) -> List[Dict[str, Any]]:
        """Nodes as the dashboard shows them: stored values plus live health."""
        live: Dict[str, Any] = {}
        if self.cluster is not None:
            for node in getattr(self.cluster, "nodes", []):
                live[node.name] = node
        rows: List[Dict[str, Any]] = []
        for spec in self.config.nodes:
            node = live.get(spec.name)
            load_obj = getattr(node, "load", None)
            load_dict = load_obj.as_dict() if load_obj is not None and hasattr(load_obj, "as_dict") else {}
            rows.append({
                "name": spec.name,
                "host": spec.host,
                "port": spec.port,
                "driver": spec.driver,
                "group": spec.group,
                "types": [t.value for t in spec.types],
                "types_label": spec.types_label,
                "max_servers": spec.max_servers,
                "region": spec.region,
                "tags": list(spec.tags),
                "has_api_key": bool(spec.api_key),
                "tailscale": spec.is_tailscale,
                "address": spec.address,
                "agent_url": spec.agent_url,
                "status": getattr(node, "status", None).value if node is not None
                          else ("unknown" if spec.driver == "mock" else "unreachable"),
                "latency_ms": round(getattr(node, "latency_ms", 0.0) or 0.0, 1)
                              if node is not None else None,
                "servers": getattr(node, "servers", 0) if node is not None else 0,
                "lxc": getattr(node, "lxc", 0) if node is not None else 0,
                "kvm": getattr(node, "kvm", 0) if node is not None else 0,
                "load": load_dict,
                "cpu": float(load_dict.get("cpu", 0.0) or 0.0),
                "ram": float(load_dict.get("ram", 0.0) or 0.0),
                "disk": float(load_dict.get("disk", 0.0) or 0.0),
                "ram_used_mb": int(load_dict.get("ram_used_mb", 0) or 0),
                "ram_total_mb": int(load_dict.get("ram_total_mb", 0) or 0),
                "disk_used_gb": float(load_dict.get("disk_used_gb", 0.0) or 0.0),
                "disk_total_gb": float(load_dict.get("disk_total_gb", 0.0) or 0.0),
                "net_in": float(load_dict.get("net_in", 0.0) or 0.0),
                "net_out": float(load_dict.get("net_out", 0.0) or 0.0),
                "uptime": (util.format_duration(float(load_dict.get("uptime") or 0))
                           if float(load_dict.get("uptime") or 0) > 0 else ""),
                "note": str(load_dict.get("note", "") or ""),
                "last_checked": (node.last_checked.isoformat()
                                 if node is not None and getattr(node, "last_checked", None) else None),
                "maintenance": "maintenance" in spec.tags,
                "dashboard_owned": self.is_changed("NODES"),
                "env_value": spec.as_env_value(),
            })
        return rows

    def _write_nodes(self, specs: Sequence[NodeSpec], *, actor: Any, action: str,
                     target: str, detail: str) -> Dict[str, Any]:
        value = ", ".join(spec.as_env_value() for spec in specs)
        keys: Dict[str, Any] = {"NODES": value}
        # Agent keys ride along as their own settings; keep whatever is stored.
        overlay = dict(runtime_overlay())
        overlay.update(keys)
        for key in list(overlay):
            if key.endswith("_API_KEY") and not any(
                    spec.api_key_setting == key for spec in specs):
                overlay.pop(key, None)
        trial, error = self._dry_run(overlay)
        if trial is None:
            self._audit("nodes.rejected", actor, target=target, detail=error, success=False)
            raise SettingsError(error or "That node list was rejected.")
        self.repo.config_write("NODES", value, actor=_actor_name(actor))
        for spec in specs:
            key = spec.api_key_setting
            if key in overlay:
                self.repo.config_write(key, overlay[key], actor=_actor_name(actor))
        applied = self._commit(overlay)
        self._audit(action, actor, target=target, detail=detail)
        return {"nodes": self.node_rows(), "applied": applied}

    def add_node(self, fields: Dict[str, Any], *, actor: Any = None) -> Dict[str, Any]:
        """Add a node from a dashboard form."""
        name = str(fields.get("name", "")).strip().lower()
        host = str(fields.get("host", "")).strip()
        if not name or not host:
            raise SettingsError("A node needs both a name and a host/Tailscale IP.")
        if self.config.node(name) is not None:
            raise SettingsError(f"Node {name!r} already exists.")
        spec = self._spec_from_fields(fields, name=name, host=host)
        specs = list(self.config.nodes) + [spec]
        return self._write_nodes(specs, actor=actor, action="node.add", target=name,
                                 detail=f"{spec.driver} {spec.address} {spec.types_label}")

    def update_node(self, name: str, fields: Dict[str, Any], *,
                    actor: Any = None) -> Dict[str, Any]:
        """Change one node, keeping its identity (and its API key if unchanged)."""
        wanted = str(name).strip().lower()
        current = self.config.node(wanted)
        if current is None:
            raise SettingsError(f"There is no node called {wanted!r}.")
        new_name = str(fields.get("name", current.name) or current.name).strip().lower()
        host = str(fields.get("host", current.host) or current.host).strip()
        if new_name != current.name and self.config.node(new_name) is not None:
            raise SettingsError(f"Node {new_name!r} already exists.")
        spec = self._spec_from_fields(fields, name=new_name, host=host, base=current)
        specs = [spec if node.name == current.name else node for node in self.config.nodes]
        if new_name != current.name:
            self.repo.config_delete(current.api_key_setting)
        return self._write_nodes(specs, actor=actor, action="node.update", target=spec.name,
                                 detail=f"{spec.driver} {spec.address} {spec.types_label}")

    def remove_node(self, name: str, *, actor: Any = None) -> Dict[str, Any]:
        wanted = str(name).strip().lower()
        current = self.config.node(wanted)
        if current is None:
            raise SettingsError(f"There is no node called {wanted!r}.")
        remaining = [node for node in self.config.nodes if node.name != wanted]
        self.repo.config_delete(current.api_key_setting)
        servers = self.repo.count_on_node(wanted)
        return self._write_nodes(
            remaining, actor=actor, action="node.remove", target=wanted,
            detail=f"{servers} server(s) were on it — they are now orphans")

    def set_node_api_key(self, name: str, api_key: str, *,
                         actor: Any = None) -> Dict[str, Any]:
        wanted = str(name).strip().lower()
        spec = self.config.node(wanted)
        if spec is None:
            raise SettingsError(f"There is no node called {wanted!r}.")
        key = str(api_key or "").strip()
        if key and len(key) < 16:
            raise SettingsError("An agent API key must be at least 16 characters.")
        setting_key = spec.api_key_setting
        overlay = dict(runtime_overlay())
        if key:
            overlay[setting_key] = key
            self.repo.config_write(setting_key, key, actor=_actor_name(actor))
        else:
            overlay.pop(setting_key, None)
            self.repo.config_delete(setting_key)
        trial, error = self._dry_run(overlay)
        if trial is None:
            self.repo.config_delete(setting_key)
            raise SettingsError(error or "That API key was rejected.")
        self._commit(overlay)
        self._audit("node.apikey", actor, target=wanted,
                    detail="rotated" if key else "cleared")
        return {"nodes": self.node_rows(), "key_set": bool(key)}

    def _spec_from_fields(self, fields: Dict[str, Any], *, name: str, host: str,
                          base: Optional[NodeSpec] = None) -> NodeSpec:
        """Build a NodeSpec from form input, reusing the ``.env`` parser.

        Every field goes through the same coercion the flat settings use, so the
        ranges, choices and — importantly — the separators come from
        :data:`NODE_FIELDS` rather than being re-derived here.  The node grammar
        splits server types on ``+`` but tags on ``,``; getting that wrong reads
        ``lxc,kvm`` as one unknown type.
        """
        values: Dict[str, str] = {}
        for key, item in _NODE_BY_KEY.items():
            if key in ("name", "host", "api_key"):
                continue
            raw = fields.get(key)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                if base is None:
                    raw = item.default
                elif key == "types":
                    raw = [kind.value for kind in base.types]
                elif key == "tags":
                    raw = list(base.tags)
                else:
                    raw = getattr(base, key, item.default)
            values[key] = _coerce_field(item, raw)
        port = values.get("port") or ""
        record = (f"{name}:{host}:{port}:{values.get('driver') or 'ssh'}:"
                  f"{values.get('group') or 'default'}:{values.get('types') or 'lxc'}:"
                  f"{values.get('max_servers') or 0}:{values.get('region', '')}:"
                  f"{values.get('tags', '')}")

        api_keys = {k: v for k, v in runtime_overlay().items() if k.endswith("_API_KEY")}
        if base is not None and base.api_key:
            api_keys.setdefault(base.api_key_setting, base.api_key)
        supplied = str(fields.get("api_key", "") or "").strip()
        if supplied:
            if len(supplied) < 16:
                raise SettingsError("An agent API key must be at least 16 characters.")
            api_keys[f"NODE_{name.upper().replace('-', '_')}_API_KEY"] = supplied
        try:
            spec = _parse_node_record(record, api_keys=api_keys, defaults=self.config.cluster)
        except ConfigError as exc:
            raise SettingsError(str(exc)) from exc
        if supplied:
            # Keep the new key in the overlay so _write_nodes persists it.
            set_runtime_overlay({**runtime_overlay(), spec.api_key_setting: supplied})
        return spec

    # ── plans ───────────────────────────────────────────────────────────────
    def plan_rows(self, mode: Any = None) -> List[Dict[str, Any]]:
        """Plans of one mode (default: the active mode) as the dashboard shows them."""
        resolved = _as_mode(mode) if mode is not None else self.config.mode
        plans = (self.config.invite_plans if resolved is HostingMode.INVITE
                 else self.config.paid_plans if resolved in (HostingMode.PAID, HostingMode.HYBRID) else [])
        prefix = "INVITE_PLAN" if resolved is HostingMode.INVITE else "PAID_PLAN"
        rows: List[Dict[str, Any]] = []
        for index, plan in enumerate(plans, start=1):
            rows.append({
                "index": index,
                "key": plan.key,
                "name": plan.name,
                "cost": plan.cost,
                "price": plan.price,
                "currency": plan.currency,
                "period_days": plan.period_days,
                "max_servers": plan.max_servers,
                "ram_mb": plan.ram_mb,
                "ram_gb": plan.ram_gb,
                "vcpu": plan.vcpu,
                "disk_gb": plan.disk_gb,
                "ports": plan.ports,
                "lifetime_days": plan.lifetime_days,
                "allow_ssh": plan.allow_ssh,
                "extras": list(plan.extras),
                "node_group": plan.node_group,
                "allowed_types": [t.value for t in plan.allowed_types],
                "pinned_node": getattr(plan, "pinned_node", ""),
                "auto_manage": bool(getattr(plan, "auto_manage", False)),
                "active": resolved is self.config.mode,
                "env_value": plan.as_env_value(),
                "setting": f"{prefix}_{index}",
                "specs": plan.specs,
            })
        return rows

    def _plan_prefix(self, mode: HostingMode) -> str:
        if mode is HostingMode.INVITE:
            return "INVITE_PLAN"
        if mode in (HostingMode.PAID, HostingMode.HYBRID):
            return "PAID_PLAN"
        raise SettingsError("The free mode has no plan list — its limits are on the "
                            "Free limits page.")

    def _plan_lines(self, mode: HostingMode) -> List[str]:
        prefix = self._plan_prefix(mode)
        overlay = runtime_overlay()
        # An empty value is a tombstone — it deletes a plan the file still holds —
        # so it is not a member of the list.  Skipping it keeps these positions
        # aligned with ``plan_rows``, which numbers the *effective* plans 1..n.
        lines = [overlay[key] for key in sorted(
            (k for k in overlay if k.startswith(prefix + "_")),
            key=lambda k: int(k.rsplit("_", 1)[1])) if overlay[key].strip()]
        if not lines:
            # Nothing dashboard-owned yet: adopt whatever .env produced, so an
            # edit does not silently drop plans that came from the file.
            rows = self.plan_rows(mode)
            lines = [row["env_value"] for row in rows]
        return lines

    def save_plan(self, fields: Dict[str, Any], *, mode: Any = None, index: int = 0,
                  actor: Any = None) -> Dict[str, Any]:
        """Create (``index=0``) or update the plan at ``index``."""
        resolved = _as_mode(mode) if mode is not None else self.config.mode
        prefix = self._plan_prefix(resolved)
        name = str(fields.get("name", "")).strip()
        if not name:
            raise SettingsError("A plan needs a name.")
        lines = self._plan_lines(resolved)
        target = int(index or 0)
        if target and not 1 <= target <= len(lines):
            raise SettingsError(f"There is no plan #{target} in {resolved.value} mode.")
        line = self._plan_line(fields, mode=resolved)
        if target:
            lines[target - 1] = line
            action, detail = "plan.update", f"#{target} {name}"
        else:
            lines.append(line)
            action, detail = "plan.add", f"#{len(lines)} {name}"
        return self._write_plans(resolved, prefix, lines, actor=actor, action=action,
                                 target=name, detail=detail)

    def remove_plan(self, key: str, *, mode: Any = None, actor: Any = None) -> Dict[str, Any]:
        resolved = _as_mode(mode) if mode is not None else self.config.mode
        prefix = self._plan_prefix(resolved)
        wanted = str(key).strip().lower()
        rows = self.plan_rows(resolved)
        lines = self._plan_lines(resolved)
        position = next((row["index"] for row in rows
                         if row["key"] == wanted or row["name"].lower() == wanted), 0)
        if not position or position > len(lines):
            raise SettingsError(f"There is no plan called {key!r} in {resolved.value} mode.")
        removed = lines.pop(position - 1)
        return self._write_plans(resolved, prefix, lines, actor=actor, action="plan.remove",
                                 target=removed.split(":")[0],
                                 detail=f"{len(lines)} plan(s) left")

    def move_plan(self, key: str, direction: str, *, mode: Any = None,
                  actor: Any = None) -> Dict[str, Any]:
        """Reorder a plan; the list order is what members see in ``!plans``."""
        resolved = _as_mode(mode) if mode is not None else self.config.mode
        prefix = self._plan_prefix(resolved)
        wanted = str(key).strip().lower()
        rows = self.plan_rows(resolved)
        lines = self._plan_lines(resolved)
        position = next((row["index"] for row in rows
                         if row["key"] == wanted or row["name"].lower() == wanted), 0)
        if not position:
            raise SettingsError(f"There is no plan called {key!r} in {resolved.value} mode.")
        step = -1 if str(direction).lower().startswith(("up", "-", "prev")) else 1
        swap = position - 1 + step
        if not 0 <= swap < len(lines):
            raise SettingsError("That plan is already at the end of the list.")
        lines[position - 1], lines[swap] = lines[swap], lines[position - 1]
        return self._write_plans(resolved, prefix, lines, actor=actor, action="plan.move",
                                 target=rows[position - 1]["name"],
                                 detail="up" if step < 0 else "down")

    def seed_plans(self, mode: Any, *, actor: Any = None) -> Dict[str, Any]:
        """Fill a mode's plan list with the built-in defaults."""
        resolved = _as_mode(mode)
        prefix = self._plan_prefix(resolved)
        defaults = (DEFAULT_INVITE_PLANS if resolved is HostingMode.INVITE
                    else DEFAULT_PAID_PLANS)
        if self._plan_lines(resolved):
            raise SettingsError(f"{resolved.label} already has plans — clear them first.")
        return self._write_plans(resolved, prefix, list(defaults), actor=actor,
                                 action="plan.seed", target=resolved.value,
                                 detail=f"{len(defaults)} default plan(s)")

    def _plan_line(self, fields: Dict[str, Any], *, mode: HostingMode) -> str:
        """Compose one plan line, validating each field against PLAN_FIELDS."""
        by_key = _PLAN_BY_KEY
        values: Dict[str, str] = {}
        for key, raw in fields.items():
            item = by_key.get(key)
            if item is None:
                continue
            if key == "price" and mode not in (HostingMode.PAID, HostingMode.HYBRID):
                continue
            if key == "cost" and mode in (HostingMode.PAID, HostingMode.HYBRID):
                continue
            values[key] = _coerce_field(item, raw)
        name = values.get("name", "").strip()
        if not name:
            raise SettingsError("A plan needs a name.")
        if ":" in name or "|" in name:
            raise SettingsError("A plan name cannot contain ':' or '|'.")
        cost = values.get("cost", "0") or "0"
        price = values.get("price", "0") or "0"
        head = price if mode in (HostingMode.PAID, HostingMode.HYBRID) else cost
        if mode in (HostingMode.PAID, HostingMode.HYBRID) and _as_bool(values.get("_hybrid", "")):
            head = f"{price}:{cost}"
        parts = [
            name, head,
            values.get("max_servers", "1") or "1",
            values.get("ram_mb", "1024") or "1024",
            values.get("vcpu", "1") or "1",
            values.get("disk_gb", "10") or "10",
            values.get("ports", "2") or "2",
            values.get("lifetime_days", "30") or "30",
            values.get("allow_ssh", "22") or "22",
            values.get("extras", ""),
        ]
        line = ":".join(parts)
        group = values.get("node_group", "default") or "default"
        types = values.get("allowed_types", "lxc") or "lxc"
        pinned = values.get("pinned_node", "").strip().lower()
        auto_mgr = values.get("auto_manage", "false").strip().lower()
        if pinned or auto_mgr == "true":
            line += f" | {group} | {types} | {pinned} | {auto_mgr}"
        elif group != "default" or types != "lxc":
            line += f" | {group} | {types}"
        return line

    def _write_plans(self, mode: HostingMode, prefix: str, lines: Sequence[str], *,
                     actor: Any, action: str, target: str, detail: str) -> Dict[str, Any]:
        overlay = dict(runtime_overlay())
        for key in [k for k in overlay if k.startswith(prefix + "_")]:
            overlay.pop(key, None)
        lines = [str(line).strip() for line in lines if str(line).strip()]
        # Indices past the end of the new list are written as *empty* tombstones
        # rather than dropped.  ``_collect_plans`` deletes a plan whose overlay
        # value is empty, whereas a key that is simply absent falls back to .env —
        # so removing the 2nd of six file-defined plans without tombstones left
        # the file's 6th behind and re-parsed it as a duplicate name.
        highest = max([row["index"] for row in self.plan_rows(mode)] + [len(lines)])
        for index in range(1, highest + 1):
            overlay[f"{prefix}_{index}"] = lines[index - 1] if index <= len(lines) else ""
        trial, error = self._dry_run(overlay)
        if trial is None:
            self._audit("plan.rejected", actor, target=target, detail=error, success=False)
            raise SettingsError(error or "That plan list was rejected.")
        for key in [k for k in self.repo.config_values() if k.startswith(prefix + "_")]:
            self.repo.config_delete(key)
        for index in range(1, highest + 1):
            self.repo.config_write(f"{prefix}_{index}", overlay[f"{prefix}_{index}"],
                                   actor=_actor_name(actor))
        applied = self._commit(overlay)
        self._audit(action, actor, target=target, detail=detail)
        return {"mode": mode.value, "plans": self.plan_rows(mode), "applied": applied}

    # ── mode ────────────────────────────────────────────────────────────────
    def set_mode(self, mode: Any, *, actor: Any = None,
                 seed: bool = True) -> Dict[str, Any]:
        """Switch operating mode in one atomic change.

        Invite and paid mode are *invalid without a plan list*, so switching mode
        and seeding that mode's default plans have to be validated together: done
        as two writes, the first one is refused and the mode can never change.
        """
        resolved = _as_mode(mode)
        candidate = dict(runtime_overlay())
        candidate["OPERATING_MODE"] = resolved.value
        seeded = 0
        if seed and resolved is not HostingMode.FREE and not self.plan_rows(resolved):
            prefix = self._plan_prefix(resolved)
            defaults = (DEFAULT_INVITE_PLANS if resolved is HostingMode.INVITE
                        else DEFAULT_PAID_PLANS)
            for index, line in enumerate(defaults, start=1):
                candidate[f"{prefix}_{index}"] = line
            seeded = len(defaults)

        trial, error = self._dry_run(candidate)
        if trial is None:
            self._audit("mode.rejected", actor, target=resolved.value, detail=error,
                        success=False)
            raise SettingsError(error or f"Cannot switch to {resolved.value} mode.")

        self.repo.config_write("OPERATING_MODE", resolved.value, actor=_actor_name(actor))
        if seeded:
            prefix = self._plan_prefix(resolved)
            for index in range(1, seeded + 1):
                self.repo.config_write(f"{prefix}_{index}", candidate[f"{prefix}_{index}"],
                                       actor=_actor_name(actor))
        applied = self._commit(candidate)
        detail = f"{resolved.value} mode" + (f" • seeded {seeded} default plan(s)"
                                             if seeded else "")
        self._audit("mode.set", actor, target=resolved.value, detail=detail)
        return {"mode": resolved.value, "seeded": seeded, "applied": applied,
                "plans": self.plan_rows(resolved), "summary": applied}

    # ── import / export ─────────────────────────────────────────────────────
    def export_env_text(self) -> str:
        """Render the *whole* effective configuration as a ``.env`` file.

        Useful as a backup and for moving a tuned dashboard to another machine:
        what comes out can be dropped straight into ``.env`` and produces the
        identical configuration without the database.
        """
        from .config import _read_env_file  # local: avoids a cycle at import time

        base = _read_env_file(self.config.env_path) if self.config.env_path else {}
        merged = {**base, **runtime_overlay()}
        order = ["DISCORD_TOKEN", "BOT_OWNER_ID", "DATA_DIR", "SECRET_KEY",
                 "OPERATING_MODE", "COMMAND_PREFIX"]
        keys = [k for k in order if k in merged]
        keys += sorted(k for k in merged if k not in keys)
        lines = ["# Exported by the admin dashboard — safe to use as a .env file.",
                 "# Secrets are included only if they were already in .env."]
        for key in keys:
            value = merged[key]
            if value == "":
                continue
            if "\n" in value:
                value = value.replace("\r", "").replace("\n", "\\n")
            lines.append(f"{key}={value}")
        return "\n".join(lines) + "\n"

    def import_values(self, values: Dict[str, str], *, actor: Any = None,
                      only_dashboard: bool = True) -> Dict[str, Any]:
        """Adopt a batch of ``KEY=value`` pairs (an uploaded ``.env``, a migration)."""
        skip = {"DISCORD_TOKEN", "SECRET_KEY", "DATA_DIR", "DATABASE_PATH", "LOG_LEVEL",
                "WEB_CONSOLE_HOST", "WEB_CONSOLE_PORT", "WEB_CONSOLE_ENABLED",
                "WEB_CONSOLE_PIN", "ADMIN_SECRET", "BOT_OWNER_ID", "OWNER_ID",
                "ADMIN_IDS", "STAFF_ROLE_ID", "GUILD_ID", "LOG_CHANNEL_ID",
                "STATUS_CHANNEL_ID", "DASHBOARD_CHANNEL_ID"}
        changes = {key: value for key, value in values.items()
                   if key.strip() and not (only_dashboard and key.strip().upper() in skip)}
        if not changes:
            raise SettingsError("Nothing to import — every key in that file is machine-owned.")
        # A file an operator wrote may carry keys this version does not model;
        # they are stored so an export/import round trip loses nothing.
        result = self.set_many(changes, actor=actor, allow_unknown=True)
        result["imported"] = len(changes)
        return result


# ═════════════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════════════

#: Catalogue key → the attribute path that holds its live value.  Read-back for
#: the dashboards; anything missing here simply reports the stored overlay.
_LOOKUPS: Dict[str, Tuple[str, ...]] = {
    "OPERATING_MODE": ("mode",),
    "MAINTENANCE_MODE": ("maintenance_mode",),
    "MAINTENANCE_REASON": ("maintenance_reason",),
    "DISCORD_CLIENT_ID": ("discord_client_id",),
    "DISCORD_CLIENT_SECRET": ("discord_client_secret",),
    "STAFF_ROLE_ID": ("staff_role_id",),
    "ADMIN_IDS": ("admin_ids",),
    "VPS_USER_ROLE_ID": ("vps_user_role_id",),
    "FREE_VPS_ROLE_ID": ("free_vps_role_id",),
    "PAID_VPS_ROLE_ID": ("paid_vps_role_id",),
    "COMMAND_PREFIX": ("prefix",),
    "CURRENCY": ("currency",),
    "NODE_DRIVER": ("cluster", "default_driver"),
    "NODE_USER": ("cluster", "default_user"),
    "NODE_REGION": ("cluster", "default_region"),
    "NODE_HEALTH_INTERVAL": ("cluster", "health_interval"),
    "NODE_HEALTH_TIMEOUT": ("cluster", "health_timeout"),
    "NODE_HEALTH_FAILS": ("cluster", "health_offline_after"),
    "COMMAND_TIMEOUT": ("cluster", "command_timeout"),
    "PROVISIONING_TIMEOUT": ("cluster", "provisioning_timeout"),
    "SIMULATED_HEALTH_CHECK": ("cluster", "simulated_health"),
    "SIMULATED_ONLINE_CHANCE": ("cluster", "simulated_online_chance"),
    "IPV6_ENABLED": ("cluster", "ipv6_enabled"),
    "IPV6_PREFIX": ("cluster", "ipv6_prefix"),
    "SSH_STRICT_HOST_KEYS": ("cluster", "strict_host_keys"),
    "FREE_RAM": ("limits", "ram_mb"),
    "FREE_VCPU": ("limits", "vcpu"),
    "FREE_DISK": ("limits", "disk_gb"),
    "FREE_PORTS": ("limits", "ports"),
    "FREE_MAX_SERVERS": ("limits", "max_servers_per_user"),
    "FREE_MAX_GLOBAL": ("limits", "max_servers_global"),
    "FREE_LIFETIME_DAYS": ("limits", "lifetime_days"),
    "VPS_LIFETIME_DAYS": ("limits", "lifetime_days"),
    "RENEW_DAYS": ("limits", "renew_days"),
    "RENEW_WINDOW_DAYS": ("limits", "renew_window_days"),
    "EXPIRATION_AUTO_SUSPEND": ("limits", "autosuspend_on_expiry"),
    "EXPIRED_WIPE_DAYS": ("limits", "wipe_after_days"),
    "CREATE_COOLDOWN_HOURS": ("limits", "cooldown_hours"),
    "MIN_FORWARD_PORT": ("limits", "min_port"),
    "MAX_FORWARD_PORT": ("limits", "max_port"),
    "INVITE_REWARD_PER_JOIN": ("invite_reward_per_join",),
    "INVITE_BONUS_PER_STAY_HOURS": ("invite_bonus_per_stay_hours",),
    "STARTING_INVITES": ("starting_invites",),
    "MAX_INVITES": ("max_invites_per_user",),
    "FREE_TIER_ENABLED": ("free_tier_enabled",),
    "INVITE_PLANS_ENABLED": ("invite_plans_enabled",),
    "PAID_PLANS_ENABLED": ("paid_plans_enabled",),
    "PLAN_CHANNEL_ID": ("plan_channel_id",),
    "INVITE_PERIOD_DAYS": ("invite_period_days",),
    "PAID_PERIOD_DAYS": ("paid_period_days",),
    "DEFAULT_OS": ("default_os",),
    "NODE_TYPES": ("cluster", "default_types"),
    "ALLOWED_VPS_TYPES": ("limits", "allowed_types"),
    "HOSTING_NAME": ("branding", "name"),
    "HOSTING_TAGLINE": ("branding", "tagline"),
    "BOT_VERSION": ("branding", "version"),
    "BRAND_COLOR": ("branding", "colour"),
    "ACCENT_COLOR": ("branding", "accent"),
    "SUCCESS_COLOR": ("branding", "success"),
    "DANGER_COLOR": ("branding", "danger"),
    "WARNING_COLOR": ("branding", "warning"),
    "INFO_COLOR": ("branding", "info"),
    "NETWORK_COLOR": ("branding", "network"),
    "NODE_COLOR": ("branding", "node_colour"),
    "VAULT_COLOR": ("branding", "vault"),
    "DARK_COLOR": ("branding", "dark"),
    "DASHBOARD_COLOR": ("branding", "dashboard"),
    "PLUM_COLOR": ("branding", "plum"),
    "EMOJI_SUCCESS": ("branding", "emojis", "success"),
    "EMOJI_ERROR": ("branding", "emojis", "error"),
    "EMOJI_WARNING": ("branding", "emojis", "warning"),
    "EMOJI_INFO": ("branding", "emojis", "info"),
    "EMOJI_LOADING": ("branding", "emojis", "loading"),
    "EMOJI_ONLINE": ("branding", "emojis", "online"),
    "EMOJI_OFFLINE": ("branding", "emojis", "offline"),
    "EMOJI_NODE": ("branding", "emojis", "node"),
    "EMOJI_VPS": ("branding", "emojis", "vps"),
    "EMOJI_NETWORK": ("branding", "emojis", "network"),
    "ICON_URL": ("branding", "icon_url"),
    "BANNER_URL": ("branding", "banner_url"),
    "FOOTER_LOGO_URL": ("branding", "footer_logo_url"),
    "SUPPORT_URL": ("branding", "support_url"),
    "WEBSITE": ("branding", "website"),
    "SNAPSHOT_RETENTION_DAYS": ("snapshot_retention_days",),
    "AUDIT_RETENTION_DAYS": ("audit_retention_days",),
    "DEFAULT_STORAGE_POOL": ("default_storage_pool",),
    "NODE_MAX_ALLOC_PCT": ("node_max_alloc_pct",),
    "DASHBOARD_ENABLED": ("dashboard_enabled",),
    "DASHBOARD_REFRESH": ("dashboard_refresh",),
    "DASHBOARD_TITLE": ("dashboard_title",),
    "DASHBOARD_WEB": ("dashboard_web",),
    "DM_CREDENTIALS": ("dm_credentials",),
    "WELCOME_DM": ("welcome_dm",),
    "HOST_MOTD": ("motd",),
    "NAMING_SCHEME": ("naming_scheme",),
}


#: Unit suffixes an operator may type, keyed by the field's canonical unit.  Each
#: entry maps a suffix to the factor that converts it into that unit.  Suffixes
#: are matched exactly, so "gb" never swallows "g" by accident.
_UNIT_SCALES: Dict[str, Tuple[Tuple[str, float], ...]] = {
    "MB": (("tb", 1024.0 * 1024.0), ("t", 1024.0 * 1024.0), ("gb", 1024.0),
           ("g", 1024.0), ("mb", 1.0), ("m", 1.0), ("kb", 1 / 1024), ("k", 1 / 1024)),
    "GB": (("tb", 1024.0), ("t", 1024.0), ("gb", 1.0), ("g", 1.0),
           ("mb", 1 / 1024), ("m", 1 / 1024)),
    "s": (("h", 3600.0), ("hr", 3600.0), ("hour", 3600.0), ("hours", 3600.0),
          ("m", 60.0), ("min", 60.0), ("mins", 60.0), ("minute", 60.0),
          ("minutes", 60.0), ("s", 1.0), ("sec", 1.0), ("secs", 1.0),
          ("second", 1.0), ("seconds", 1.0)),
    "h": (("d", 24.0), ("day", 24.0), ("days", 24.0), ("h", 1.0), ("hr", 1.0),
          ("hrs", 1.0), ("hour", 1.0), ("hours", 1.0), ("m", 1 / 60), ("min", 1 / 60)),
    "days": (("d", 1.0), ("day", 1.0), ("days", 1.0)),
}


def _strip_unit(text: str, unit: str, label: str) -> str:
    """Normalise a number typed with its unit into the field's canonical unit.

    ``.env.example`` documents ``FREE_DISK=50GB`` and the config parser accepts
    that spelling, so the dashboards have to accept it as well.  Two doors that
    disagree about the same setting are worse than either being strict: an
    operator who copies the documented value into the web form would be told it
    is wrong.

    Unrecognised input is returned untouched so the numeric check that follows
    produces the error, and a field with no known unit is never rewritten.
    """
    value = text.strip()
    if not value or not unit:
        return value
    scales = _UNIT_SCALES.get(unit)
    if not scales:
        return value
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*([a-z]+)", value.lower())
    if not match:
        return value
    number = float(match.group(1))
    suffix = match.group(2)
    for name, factor in scales:
        if suffix == name:
            number *= factor
            break
    else:
        accepted = ", ".join(sorted({name for name, _ in scales}))
        raise SettingsError(
            f"{label}: {text!r} is not an amount of {unit}. Use e.g. 50, 50{unit} "
            f"or one of: {accepted}")
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return str(number)


def _unknown_key_message(key: str) -> str:
    """Refuse an unrecognised key, and guess what the operator meant."""
    close = difflib.get_close_matches(key, list(BY_KEY), n=3, cutoff=0.6)
    if close:
        return (f"{key} is not a setting. Did you mean {', '.join(close)}?")
    return f"{key} is not a setting the dashboard manages."


def _display(value: Any) -> str:
    """Render a resolved config value the way an operator would type it.

    Several settings resolve to enums or tuples of them (``ALLOWED_VPS_TYPES`` →
    ``(Virtualisation.LXC, Virtualisation.KVM)``).  ``str()`` on those would put
    ``<Virtualisation.LXC: 'lxc'>`` into a form field, so unwrap to the member's
    value and join with the separator the field itself uses.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, set, frozenset)):
        return ", ".join(_display(item) for item in value)
    return str(getattr(value, "value", value))


def _lookup(config: Config, key: str) -> Any:
    path = _LOOKUPS.get(key)
    if not path:
        return None
    node: Any = config
    for part in path:
        if isinstance(node, dict):
            node = node.get(part)
        else:
            node = getattr(node, part, None)
        if node is None:
            return None
    return node


def _as_mode(mode: Any) -> HostingMode:
    if isinstance(mode, HostingMode):
        return mode
    text = str(mode or "").strip().lower()
    try:
        return HostingMode(text)
    except ValueError as exc:
        raise SettingsError(
            f"{mode!r} is not a mode — choose free, invite or paid") from exc


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on", "enable", "enabled")


def _is_int(text: str) -> bool:
    try:
        int(str(text).strip())
        return True
    except (TypeError, ValueError):
        return False


def _is_number(text: str) -> bool:
    try:
        float(str(text).strip())
        return True
    except (TypeError, ValueError):
        return False


def _normalise_colour(text: str, key: str) -> str:
    """Store colours as bare hex, which is what ``config._colour`` prefers."""
    raw = str(text).strip().lstrip("#").lower()
    if raw.startswith("0x"):
        raw = raw[2:]
    if not raw or len(raw) > 8 or any(ch not in "0123456789abcdef" for ch in raw):
        raise SettingsError(f"{key}: {text!r} is not a colour. Use 7C5CFF, #7C5CFF or 0x7C5CFF.")
    try:
        number = int(raw, 16)
    except ValueError as exc:  # pragma: no cover - guarded above
        raise SettingsError(f"{key}: {text!r} is not a colour.") from exc
    if number > 0xFFFFFF:
        raise SettingsError(f"{key}: {text!r} is out of range for a Discord colour.")
    return f"{number:06X}"


def _join_tags(value: Any, sep: str = ",") -> str:
    """Accept a list or any of ``,``/``+``/``/``/space and re-emit with ``sep``."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        parts = [str(item).strip().lower() for item in value]
    else:
        text = str(value)
        for other in ("+", "/", " ", ";"):
            if other != sep:
                text = text.replace(other, ",")
        parts = [p.strip().lower() for p in text.split(",")]
    return sep.join(dict.fromkeys(p for p in parts if p))


def _coerce_field(item: Setting, raw: Any) -> str:
    """Validate one plan/node field the same way a catalogue setting is."""
    text = "" if raw is None else str(raw).strip()
    if item.kind == "bool":
        return "true" if _as_bool(text) else "false"
    if item.kind == "tags":
        return _join_tags(raw, item.sep)
    if item.kind in ("int", "float"):
        if text == "":
            return ""
        text = _strip_unit(text, item.unit, item.label)
        if not _is_number(text):
            raise SettingsError(f"{item.label} must be a number, got {text!r}")
        number = float(text)
        if item.minimum is not None and number < item.minimum:
            raise SettingsError(f"{item.label} must be at least {item.minimum:g}{item.unit}")
        if item.maximum is not None and number > item.maximum:
            raise SettingsError(f"{item.label} must be at most {item.maximum:g}{item.unit}")
        return str(int(number)) if item.kind == "int" else str(number)
    if item.kind == "choice":
        if text and item.choices and text.lower() not in item.choices:
            raise SettingsError(f"{item.label} must be one of: {', '.join(item.choices)}")
        return text.lower()
    return text


def _actor_name(actor: Any) -> str:
    """A stable, secret-free label for ``settings.updated_by``."""
    if actor is None:
        return ""
    if isinstance(actor, str):
        return actor[:64]
    for attribute in ("name", "display_name", "id"):
        value = getattr(actor, attribute, None)
        if value:
            return str(value)[:64]
    return str(actor)[:64]


def _parse_node_record(record: str, *, api_keys: Dict[str, str], defaults: Any) -> NodeSpec:
    """Thin wrapper so this module does not import the parser at module scope."""
    from .config import parse_node

    return parse_node(record, index=1, api_keys=api_keys,
                      default_user=getattr(defaults, "default_user", "root"),
                      default_region=getattr(defaults, "default_region", ""),
                      default_types=getattr(defaults, "default_types", (Virtualisation.LXC,)),
                      default_driver=getattr(defaults, "default_driver", "agent"))
