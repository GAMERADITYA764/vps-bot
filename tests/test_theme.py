"""
Presentation layer
==================

Every card the bot posts is built here, so the rules that keep an embed inside
Discord's limits — and the look the operator configured — are tested directly.
"""

from __future__ import annotations

import discord
import pytest

from app import theme, util
from app.cluster import NodeStatus
from app.theme import Theme


# ── state pills ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("state,glyph", [
    ("running", "🟢"), ("stopped", "🔴"), ("suspended", "🟡"),
    ("frozen", "🔵"), ("something-new", "⚪"), ("", "⚪"), (None, "⚪"),
])
def test_pill_maps_state_to_a_colour(state, glyph):
    text = theme.pill(state)
    assert text.startswith(glyph)
    assert str(state or "unknown").upper() in text


def test_meter_shows_a_percentage():
    assert theme.meter(0.42, label="CPU") == "CPU 🟩🟩🟩🟩⬛⬛⬛⬛⬛⬛ `42%`"
    assert theme.meter(2.0).endswith("`100%`")


def test_bar_reports_a_quota():
    text = theme.bar(1, 2)
    assert "50%" in text and "▰" in text


# ── cards ─────────────────────────────────────────────────────────────────────


def test_node_card_names_the_node_its_transport_and_its_load():
    card = theme.node_card({
        "name": "node1", "status": "online", "host": "100.64.0.11",
        "types": ["lxc"], "cpu": 12.0, "ram": 40.0, "disk": 5.0,
    }, servers=3)
    assert "**node1**" in card
    assert "100.64.0.11" in card
    assert "3 server(s)" in card
    assert card.startswith("🟢")


def test_node_card_accepts_a_real_status_enum():
    card = theme.node_card({"name": "n", "status": NodeStatus.OFFLINE, "host": "h"})
    assert "🔴" in card


def test_server_card_shows_specs_and_node():
    card = theme.server_card({
        "name": "gamer-vps1", "state": "running", "type": "lxc",
        "ram_mb": 4096, "vcpu": 2, "disk_gb": 50, "node": "node1",
    }, index=1)
    assert "gamer-vps1" in card
    assert "4 GB" in card and "2 vCPU" in card and "50 GB" in card
    assert "node1" in card
    assert card.startswith("`1.`")


def test_cards_survive_a_row_with_missing_columns():
    assert theme.server_card({})
    assert theme.node_card({})


# ── embeds ────────────────────────────────────────────────────────────────────


def test_embed_is_branded_and_timestamped():
    card = theme.embed("Hello", "Body", theme=Theme())
    assert isinstance(card, discord.Embed)
    assert card.title == "Hello"
    assert card.colour.value == theme.DEFAULT_COLOURS["brand"] == 0x7C5CFF
    assert "Powered by" in (card.footer.text or "")
    assert card.timestamp is not None


def test_success_error_warning_info_use_their_own_colour_and_icon():
    assert theme.success("Done").title.startswith("✅")
    assert theme.error("Nope").title.startswith("⛔")
    assert theme.warning("Careful").title.startswith("⚠️")
    assert theme.info("Note").title.startswith("ℹ️")
    colours = {theme.success("a").colour.value, theme.error("a").colour.value,
               theme.warning("a").colour.value, theme.info("a").colour.value}
    assert len(colours) == 4, "each severity must be visually distinct"


def test_add_field_caps_values_and_never_leaves_one_empty():
    card = theme.embed("t")
    theme.add_field(card, "Name", "x" * 5000)
    assert len(card.fields[0].value) <= 1024
    theme.add_field(card, "Blank", "")
    assert card.fields[1].value.strip() != ""


def test_add_field_stops_at_discords_limit():
    card = theme.embed("t")
    for index in range(40):
        theme.add_field(card, f"f{index}", "v")
    assert len(card.fields) == 25


def test_long_descriptions_are_truncated_not_rejected():
    card = theme.embed("t", "y" * 9000)
    assert len(card.description or "") <= 4096


def test_loading_card_animates():
    frames = {theme.loading(frame=index).title for index in range(6)}
    assert len(frames) > 1


# ── theme object ──────────────────────────────────────────────────────────────


def test_theme_follows_the_configured_palette(config):
    parsed = config("free", BRAND_COLOR="0x123456", DASHBOARD_COLOR="0x654321")
    skin = Theme(parsed)
    assert skin.colour("brand") == 0x123456
    assert skin.colour("dashboard") == 0x654321
    assert skin.colour("not-a-colour") == skin.colour("brand")
    assert parsed.branding.name in skin.footer


def test_default_palette_is_purple_and_blue():
    colours = theme.DEFAULT_COLOURS
    assert colours["brand"] == 0x7C5CFF
    assert colours["accent"] == 0x4C8DFF
    assert colours["dashboard"] == 0x5B4BFF
    assert colours["node"] == 0xA86BFF


def test_theme_accepts_an_int_colour_as_well_as_a_name():
    skin = Theme()
    assert skin.colour(0xFF0000) == 0xFF0000


def test_divider_and_code_are_safe_for_embeds():
    assert theme.divider()
    block = theme.code("line1\nline2")
    assert block.startswith("```") and block.endswith("```")
    assert len(block) <= 1024 or len(block) <= 4096


def test_util_escaping_is_used_for_untrusted_text():
    # Anything a guest prints can contain markdown; the code helper must fence it.
    assert "```" in theme.code("rm -rf /")
    assert util.escape_backticks("```") .count("```") == 0
