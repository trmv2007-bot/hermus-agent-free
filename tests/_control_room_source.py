"""Test helper for the production ROVER control room.

The production UI is intentionally a thin Nexus shell plus its dedicated
Nexus assets.  This helper concatenates those real assets so contract tests do
not depend on browser rendering or a particular bundler.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_ASSETS = (
    "gateway/control.html",
    "gateway/static/nexus.css",
    "gateway/static/control.css",
    "gateway/static/hud.css",
    "gateway/static/scheduler.js",
    "gateway/static/control-client.js",
    "gateway/static/nexus.js",
    "gateway/static/control-room.js",
    "gateway/static/control-core.js",
    "gateway/static/control-agents.js",
    "gateway/static/console.js",
    "gateway/static/personal-space.js",
    "gateway/static/hud.js",
)


def control_room_source() -> str:
    return "\n".join((ROOT / rel).read_text(encoding="utf-8") for rel in _ASSETS)


def control_room_html() -> str:
    return (ROOT / "gateway/control.html").read_text(encoding="utf-8")
