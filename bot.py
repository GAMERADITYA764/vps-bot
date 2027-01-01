"""Launcher entrypoint for Vector Node.

Run with:
    python3 bot.py
    python3 bot.py --selftest
    python3 bot.py --check
"""

from __future__ import annotations

import sys

from app.main import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
