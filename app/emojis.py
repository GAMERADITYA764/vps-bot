"""Built-in animated GIF emojis synced to Discord Application Emojis."""

from __future__ import annotations

import logging
import struct
from typing import Any, Dict, List, Tuple

LOGGER = logging.getLogger("emojis")

# Map from Branding.emojis key -> (discord_emoji_name, primary_rgb, secondary_rgb, pattern)
EMOJI_SPECS: Dict[str, Tuple[str, Tuple[int, int, int], Tuple[int, int, int], str]] = {
    "success": ("vn_success", (16, 185, 129), (110, 231, 183), "check"),
    "error":   ("vn_error",   (244, 63, 94),  (253, 164, 175), "cross"),
    "warning": ("vn_warning", (245, 158, 11), (253, 224, 71),  "diamond"),
    "info":    ("vn_info",    (90, 169, 255), (186, 230, 253), "diamond"),
    "loading": ("vn_loading", (124, 92, 255), (56, 189, 248),  "spinner"),
    "online":  ("vn_online",  (16, 185, 129), (167, 243, 208), "pulse"),
    "offline": ("vn_offline", (244, 63, 94),  (254, 205, 211), "pulse"),
    "node":    ("vn_node",    (124, 92, 255), (196, 181, 253), "box"),
    "vps":     ("vn_vps",     (76, 141, 255), (147, 197, 253), "box"),
    "network": ("vn_network", (56, 189, 248), (224, 242, 254), "bolt"),
}

_DEFAULT_UNICODE = {
    "success": "✦", "error": "⛔", "warning": "⚠️", "info": "◈",
    "loading": "◌", "online": "🟢", "offline": "🔴",
    "node": "🖥️", "vps": "📦", "network": "⚡",
}


def _lzw_uncompressed(indices: bytes, min_code_size: int = 2) -> bytes:
    """Encode pixel indices into valid GIF LZW sub-blocks without needing compression tables."""
    clear = 1 << min_code_size
    eoi = clear + 1
    bit_width = min_code_size + 1  # 3 bits for 4-colour palette
    bits: List[int] = []

    def push(code: int) -> None:
        for b in range(bit_width):
            bits.append((code >> b) & 1)

    push(clear)
    for idx, px in enumerate(indices):
        push(px)
        # Emit clear code every 2 pixels so code table never overflows 3-bit width (max 7)
        if (idx & 1) == 1:
            push(clear)
    push(eoi)

    raw = bytearray()
    for i in range(0, len(bits), 8):
        byte = 0
        for b in range(8):
            if i + b < len(bits) and bits[i + b]:
                byte |= (1 << b)
        raw.append(byte)

    out = bytearray([min_code_size])
    for i in range(0, len(raw), 255):
        chunk = raw[i:i + 255]
        out.append(len(chunk))
        out.extend(chunk)
    out.append(0)
    return bytes(out)


def _draw_frame(pattern: str, frame: int, size: int = 16) -> bytes:
    """Render one 16x16 frame with palette indices: 0=transparent, 1=primary, 2=secondary, 3=white."""
    grid = bytearray(size * size)
    cx, cy = (size - 1) / 2.0, (size - 1) / 2.0
    col = 1 if (frame % 2 == 0) else 2
    hi = 3 if (frame == 1) else 2

    if pattern == "pulse":
        r = 4.2 + (frame % 3) * 0.8
        for y in range(size):
            for x in range(size):
                d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
                if d <= r - 1.5:
                    grid[y * size + x] = 1
                elif d <= r:
                    grid[y * size + x] = hi
    elif pattern == "spinner":
        import math
        ang_head = (frame * 2 * math.pi) / 4.0
        for y in range(size):
            for x in range(size):
                dx, dy = x - cx, y - cy
                d = (dx * dx + dy * dy) ** 0.5
                if 4.0 <= d <= 6.5:
                    ang = math.atan2(dy, dx)
                    diff = (ang - ang_head) % (2 * math.pi)
                    grid[y * size + x] = 3 if diff < 1.3 else (2 if diff < 2.6 else 1)
    elif pattern == "check":
        pts = [(3, 8), (4, 9), (5, 10), (6, 11), (7, 10), (8, 9), (9, 8), (10, 7), (11, 6), (12, 5)]
        for px, py in pts:
            for ox, oy in ((0, 0), (0, 1), (1, 0)):
                if 0 <= px + ox < size and 0 <= py + oy < size:
                    grid[(py + oy) * size + (px + ox)] = col if frame != 2 else 3
    elif pattern == "cross":
        for i in range(4, 12):
            grid[i * size + i] = col
            grid[i * size + (15 - i)] = col
            if i + 1 < 12:
                grid[i * size + i + 1] = hi
                grid[i * size + (14 - i)] = hi
    elif pattern == "diamond":
        r = 5 if frame % 2 == 0 else 6
        for y in range(size):
            for x in range(size):
                dist = abs(x - cx) + abs(y - cy)
                if dist <= r - 1.5:
                    grid[y * size + x] = 1
                elif dist <= r:
                    grid[y * size + x] = hi
    elif pattern == "bolt":
        coords = [(9, 2), (8, 3), (7, 4), (6, 5), (5, 6), (6, 7), (7, 7), (8, 7), (9, 8), (8, 9), (7, 10), (6, 11), (5, 12), (4, 13)]
        for px, py in coords:
            grid[py * size + px] = hi
            if px + 1 < size:
                grid[py * size + px + 1] = col
    else:  # box
        pad = 3 if frame % 2 == 0 else 2
        for y in range(pad, size - pad):
            for x in range(pad, size - pad):
                border = y in (pad, size - pad - 1) or x in (pad, size - pad - 1)
                grid[y * size + x] = hi if border else 1

    return bytes(grid)


def build_animated_gif(primary: Tuple[int, int, int], secondary: Tuple[int, int, int], pattern: str) -> bytes:
    """Build a 4-frame looping 16x16 transparent animated GIF89a in memory."""
    size = 16
    buf = bytearray()
    buf.extend(b"GIF89a")
    buf.extend(struct.pack("<HHBBB", size, size, 0x91, 0, 0))  # 4-colour GCT (2^(1+1)=4)
    # Palette: 0=black(transparent), 1=primary, 2=secondary, 3=white
    buf.extend(bytes([0, 0, 0, *primary, *secondary, 255, 255, 255]))
    # Netscape 2.0 loop forever extension
    buf.extend(b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00")

    for frame in range(4):
        # GCE: disposal=2 (restore bg), transparent=1, delay=14 (140ms), transparent_idx=0
        buf.extend(b"\x21\xf9\x04\x09\x0e\x00\x00\x00")
        buf.extend(struct.pack("<BHHHHB", 0x2C, 0, 0, size, size, 0))
        buf.extend(_lzw_uncompressed(_draw_frame(pattern, frame, size)))

    buf.append(0x3B)
    return bytes(buf)


async def sync_application_emojis(bot: Any, config: Any) -> Dict[str, str]:
    """Ensure built-in animated emojis exist on the Discord Application and apply them to config."""
    resolved: Dict[str, str] = {}
    if not hasattr(bot, "fetch_application_emojis") or not hasattr(bot, "create_application_emoji"):
        return resolved

    try:
        existing = await bot.fetch_application_emojis()
    except Exception as exc:
        LOGGER.warning("Could not fetch application emojis: %s", exc)
        return resolved

    by_name = {e.name: e for e in existing}
    for key, (ename, p_rgb, s_rgb, pattern) in EMOJI_SPECS.items():
        emoji = by_name.get(ename)
        if emoji is None:
            try:
                gif = build_animated_gif(p_rgb, s_rgb, pattern)
                emoji = await bot.create_application_emoji(name=ename, image=gif)
                LOGGER.info("Uploaded animated application emoji :%s: (%s)", emoji.name, emoji.id)
            except Exception as exc:
                LOGGER.warning("Could not create application emoji %s: %s", ename, exc)
                continue
        tag = f"<a:{emoji.name}:{emoji.id}>" if getattr(emoji, "animated", True) else f"<:{emoji.name}:{emoji.id}>"
        resolved[key] = tag

        # Apply to branding.emojis unless user already set a custom Discord emoji (<a:...> or <:...>)
        current = str(config.branding.emojis.get(key, "")).strip()
        if not current or current == _DEFAULT_UNICODE.get(key, "") or current.startswith(f"<a:{ename}:"):
            config.branding.emojis[key] = tag

    return resolved
