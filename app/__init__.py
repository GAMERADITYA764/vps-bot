"""
Hosting control bot — application package.

The package is organised in layers, each one importable on its own so it can be
unit tested without Discord:

``config``    reads and validates ``.env`` (nodes, mode, plans, limits)
``util``      formatting, validation, crypto, async helpers
``theme``     the embed / meter / pill design language of the whole UI
``db``        SQLite persistence layer
``cluster``   the cluster manager: nodes, health checks, placement
``drivers``   node drivers — LXC and KVM over SSH, HTTP agent, or mock
``security``  permissions, rate limiting, audit trail
``entitlement``  free / invite / paid entitlements and plans
``invites``   invite tracking and redemption
``webconsole``  optional browser SSH terminal
``views``     discord.ui views, buttons and modals
``commands``  command cogs, registered by ``bot``
``bot``       the discord.Client subclass, events and background workers
``main``      entry point

Nothing here touches the network at import time; ``python -m app.main`` is the
only place a live bot is created.
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
