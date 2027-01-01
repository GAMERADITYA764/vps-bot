"""
Discord UI layer
================

Every button, dropdown, modal and animated panel the bot shows.  Views never
contain business logic: they render state, collect a click, call a service and
render the result.

Sub-modules
-----------
``base``            :class:`BaseView`, :class:`ConfirmView`, :class:`Paginator`,
                    :class:`ProgressPanel`, :class:`LivePanel` and the safe
                    ``respond`` / ``safe_edit`` helpers.
``deploy``          the deploy wizard, the specs/name modals, the rebuild flow.
``manage``          the per-server control panel and its sub-panels (ports,
                    password, share, advanced, migrate, live).
``cluster_views``   the public status board and the staff node panels.
``plans``           invite cards and plan browsers (invite mode), paid plans
                    (paid mode), the free-tier card (free mode).
``help``            the help registry and its browsable panel.
``dashboard``       the live, channel-resident dashboard and its per-member
                    server picker / action dispatcher.
``admin``           the staff configuration panels: mode, nodes, plans, the
                    setting catalogue and the audit log — the Discord half of
                    the same ``SettingsService`` that backs ``/admin``.

The public names below are what the command layer imports.
"""

from __future__ import annotations

from .admin import (
    AdminHubView,
    AuditAdminView,
    NodeKeyModal,
    NodeModal,
    NodeMoreModal,
    NodesAdminView,
    PlanPlaceModal,
    PlanSpecsModal,
    PlanTermsModal,
    PlansAdminView,
    SettingModal,
    SettingsView,
)
from .base import (
    BaseView,
    ConfirmView,
    DEFAULT_TIMEOUT,
    LivePanel,
    Paginator,
    ProgressPanel,
    confirm_action,
    defer,
    deny,
    options_for,
    respond,
    safe_delete,
    safe_edit,
    split_rows,
)
from .cluster_views import ClusterPanel, NodePanel, OrphanPanel, StatusBoard
from .dashboard import ACTIONS, DashboardPanel, ServerPickerView, dashboard_embed, run_action
from .deploy import DeployState, DeployView, NameModal, RebuildView, SpecsModal
from .help import (
    CATEGORIES,
    CATEGORY_ORDER,
    HelpEntry,
    HelpRegistry,
    HelpView,
    REGISTRY,
    build_default_registry,
    entry_card,
)
from .manage import (
    AdvancedView,
    ExecModal,
    LiveServerPanel,
    ManageView,
    MigrateView,
    PasswordModal,
    PasswordView,
    PortModal,
    PortsView,
    ResizeModal,
    ShareModal,
    ShareView,
    SnapshotModal,
    SshKeyModal,
)
from .plans import FreeTierView, InviteCard, PaidPlansView, PlansView, claim_plan

__all__ = [
    "ACTIONS", "AdminHubView", "AdvancedView", "AuditAdminView", "BaseView", "CATEGORIES",
    "CATEGORY_ORDER", "ClusterPanel", "DashboardPanel",
    "ConfirmView", "DEFAULT_TIMEOUT", "DeployState", "DeployView", "ExecModal",
    "FreeTierView", "HelpEntry", "HelpRegistry", "HelpView", "InviteCard", "LivePanel",
    "LiveServerPanel", "ManageView", "MigrateView", "NameModal", "NodePanel", "OrphanPanel",
    "PaidPlansView", "Paginator", "PasswordModal", "PasswordView", "PlansView", "PortModal",
    "PortsView", "ProgressPanel", "REGISTRY", "RebuildView", "ResizeModal", "ShareModal",
    "ServerPickerView", "ShareView", "SnapshotModal", "SpecsModal", "SshKeyModal",
    "StatusBoard",
    "build_default_registry", "claim_plan", "confirm_action", "dashboard_embed", "defer",
    "deny", "entry_card", "run_action",
    "options_for", "respond", "safe_delete", "safe_edit", "split_rows",
]
