"""
Helpers
=======

``app.util`` is the only module every other module imports, so its guarantees are
worth pinning down: nothing may raise on junk input, nothing may leak a secret,
and every string it produces must fit inside Discord's limits.
"""

from __future__ import annotations

import datetime

import pytest

from app import util


# ── sizes & numbers ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw,expected", [
    ("4GB", 4 * 1024 ** 3), ("512MB", 512 * 1024 ** 2), ("2048", 2048),
    ("1.5GB", int(1.5 * 1024 ** 3)), (" 2 TB ", 2 * 1024 ** 4),
])
def test_parse_size_returns_bytes(raw, expected):
    assert util.parse_size(raw) == expected


def test_percent_never_divides_by_zero():
    assert util.percent(0, 0) == 0.0
    assert util.percent(1, 3) == pytest.approx(33.3333, abs=0.001)
    assert util.percent(5, 2) == 100.0, "a quota bar never passes 100%"


@pytest.mark.parametrize("value,low,high,default,expected", [
    (1000, 5, 600, 20, 600), (1, 5, 600, 20, 5), (45, 5, 600, 20, 45),
    ("nonsense", 5, 600, 20, 20), (None, 5, 600, 20, 20),
])
def test_clamp(value, low, high, default, expected):
    assert util.clamp(value, low, high, default) == expected


def test_mb_to_text_picks_the_human_unit():
    assert util.mb_to_text(4096) == "4 GB"
    assert util.mb_to_text(512) == "512 MB"


def test_format_duration_is_readable():
    assert util.format_duration(90) == "1m 30s"
    assert util.format_duration(3661, short=True) == "1h"


def test_eta_scales_with_progress():
    assert util.eta(5, 10, 10.0) == pytest.approx(10.0)
    assert util.eta(0, 10, 5.0) == 0.0


# ── validation ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("port,ok", [(22, True), (25565, True), (0, False),
                                     (65536, False), ("abc", False), (None, False)])
def test_validate_port(port, ok):
    assert util.validate_port(port).ok is ok


def test_validate_port_respects_the_forwarding_range():
    assert util.validate_port(80, low=1024).ok is False
    assert util.validate_port(1024, low=1024).ok is True


@pytest.mark.parametrize("name,ok", [("my-vps", True), ("vps1", True), ("a", True),
                                     ("bad name!", False), ("-lead", False),
                                     ("trail-", False), ("", False)])
def test_validate_name(name, ok):
    assert util.validate_name(name).ok is ok


def test_validate_name_message_names_the_field():
    verdict = util.validate_name("nope nope", kind="Hostname")
    assert verdict.ok is False
    assert "Hostname" in verdict.message


def test_validate_password_needs_length_and_classes():
    assert util.validate_password("Str0ng!pass").ok is True
    assert util.validate_password("abc").ok is False
    assert util.validate_password("aaaaaaaaaaaa").ok is False


def test_validate_spec_rejects_impossible_hardware():
    assert util.validate_spec(4096, 2, 50).ok is True
    assert util.validate_spec(0, 2, 50).ok is False
    assert util.validate_spec(4096, 0, 50).ok is False
    assert util.validate_spec(4096, 2, 0).ok is False


def test_slugify_is_safe_for_hostnames():
    assert util.slugify("Gamer Aditya!!") == "gamer-aditya"
    assert util.slugify("") == "user"
    assert len(util.slugify("x" * 200, max_length=12)) <= 12


def test_safe_filename_strips_traversal():
    assert util.safe_filename("../../etc/passwd") == "etc_passwd"
    assert "/" not in util.safe_filename("/etc/shadow")


# ── secrets ───────────────────────────────────────────────────────────────────


def test_tokens_are_unique_and_the_right_shape():
    assert len(util.generate_token(32)) == 43          # urlsafe base64 of 32 bytes
    assert len({util.generate_token(32) for _ in range(200)}) == 200
    pin = util.generate_pin(6)
    assert len(pin) == 6 and pin.isdigit()
    assert len(util.generate_password()) >= 16


def test_fingerprint_is_stable_but_not_reversible():
    first = util.fingerprint("123456", length=64)
    assert first == util.fingerprint("123456", length=64)
    assert len(first) == 64
    assert "123456" not in first
    assert first != util.fingerprint("123457", length=64)


def test_hash_and_verify_secret():
    stored = util.hash_secret("hunter2")
    assert util.verify_secret("hunter2", stored) is True
    assert util.verify_secret("hunter3", stored) is False
    assert util.verify_secret("hunter2", None) is False


def test_secret_box_round_trips_and_never_returns_plaintext_on_tampering():
    box = util.SecretBox("0" * 64)
    sealed = box.encrypt("hunter2")
    assert sealed != "hunter2"
    assert box.decrypt(sealed) == "hunter2"
    assert box.decrypt("not-a-real-token") == "not-a-real-token"
    assert util.looks_hashed(sealed) is True


def test_mask_secrets_hides_registered_values():
    util.register_secret("topsecret")
    masked = util.mask_secrets("the key is topsecret here")
    assert "topsecret" not in masked
    assert "REDACTED" in masked


# ── formatting ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("ratio,glyph", [(0.35, "🟩"), (0.5, "🟨"), (0.75, "🟧"),
                                         (0.9, "🟥"), (1.0, "🟥")])
def test_heat_bar_glyphs(ratio, glyph):
    bar = util.heat_bar(ratio, 10)
    assert len(bar) == 10
    assert glyph in bar


def test_heat_bar_lights_the_right_number_of_cells():
    assert util.heat_bar(0.0, 10) == "⬛" * 10
    assert util.heat_bar(0.35, 10) == "🟩" * 4 + "⬛" * 6


def test_heat_bar_clamps_out_of_range_values():
    assert util.heat_bar(1.5) == "🟥" * 10
    assert util.heat_bar(-1) == "⬛" * 10


def test_sparkline_shows_the_shape_of_the_series():
    assert util.sparkline([1, 2, 3, 4, 5, 6, 7, 8]) == "▁▂▃▄▅▆▇█"
    assert util.sparkline([]) == "—"
    assert len(util.sparkline([5] * 40, width=24)) == 24


def test_progress_bar_marks_done_and_remaining():
    assert util.progress_bar(3, 9) == "▰" * 4 + "▱" * 8
    assert util.progress_bar(0, 0) == "▱" * 12


def test_escape_html_neutralises_markup():
    assert util.escape_html('<b>&"x"</b>') == "&lt;b&gt;&amp;&quot;x&quot;&lt;/b&gt;"


def test_truncate_and_non_empty_respect_limits():
    assert len(util.truncate("x" * 2000)) <= 1024
    # A zero-width space keeps Discord happy where an empty value would not be.
    assert util.non_empty("") == "\u200b"
    assert util.non_empty(None) == "\u200b"


def test_chunk_lines_never_exceeds_the_limit():
    chunks = util.chunk_lines(["a" * 400] * 10, char_limit=1000)
    assert len(chunks) == 5
    assert all(len(chunk) <= 1000 for chunk in chunks)
    assert sum(chunk.count("a" * 400) for chunk in chunks) == 10


def test_human_list_and_bullets():
    assert util.human_list(["a", "b", "c"]) == "a, b and c"
    assert util.human_list([]) == "none"
    assert util.bullet_list(["x", "y"]) == "• x\n• y"


def test_json_dumps_handles_datetimes_and_sets():
    text = util.json_dumps({"when": util.utcnow(), "ports": {80, 443}})
    assert "when" in text and "ports" in text
    assert util.json_loads(text)["when"]


def test_json_loads_falls_back_instead_of_raising():
    assert util.json_loads("{broken", default=[]) == []


def test_relative_and_iso_round_trip():
    moment = util.utcnow() - datetime.timedelta(minutes=5)
    assert util.relative(moment) == "5m ago"
    assert util.parse_iso(util.to_iso(moment)).year == moment.year
    assert util.parse_iso("not a date") is None


def test_table_aligns_columns():
    rendered = util.table([[1, 2], [30, 4]], ["a", "b"])
    lines = rendered.splitlines()
    assert lines[0].startswith("a")
    assert len(lines) == 4, "header, rule and one line per row"
    assert "30" in lines[-1]


# ── async helpers ─────────────────────────────────────────────────────────────


async def test_run_blocking_keeps_the_result_and_offloads_the_call():
    def work(value):
        return value * 2

    assert await util.run_blocking(work, 21) == 42


async def test_gather_results_survives_a_failing_coroutine():
    async def good():
        return "ok"

    async def bad():
        raise RuntimeError("nope")

    results = await util.gather_results([good(), bad(), good()])
    assert results[0] == "ok"
    assert isinstance(results[1], RuntimeError)
    assert results[2] == "ok"


async def test_token_bucket_limits_bursts():
    bucket = util.TokenBucket(capacity=2, refill=0.0)
    assert bucket.take()[0] is True
    assert bucket.take()[0] is True
    allowed, retry_after = bucket.take()
    assert allowed is False
    assert retry_after > 0.0


def test_stopwatch_measures_elapsed_time():
    watch = util.Stopwatch()
    assert watch.elapsed >= 0.0
    assert "s" in str(watch)
