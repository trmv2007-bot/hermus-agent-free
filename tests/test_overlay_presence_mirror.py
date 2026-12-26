"""Overlay presence mirror: durable presence drives the floating overlay store.

The overlay SSE (/api/presence/stream) reads presence_app.bridge.PresenceBridge,
while the agent writes core.presence.PresenceManager. These tests pin the seam:
the singleton manager projects its state onto the bridge, a scratch manager
never touches the global overlay, rationale-only updates still advance the
version, and the renderer knows the "waiting" mood.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import core.presence as presence_mod
from core.presence import PresenceManager
from presence_app import states as overlay_states
from presence_app.bridge import reset_presence_bridge

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def overlay():
    bridge = reset_presence_bridge()
    yield bridge
    reset_presence_bridge()


@pytest.fixture()
def singleton(tmp_path, monkeypatch, overlay):
    manager = PresenceManager(tmp_path / "presence.json")
    monkeypatch.setattr(presence_mod, "_manager", manager)
    yield manager
    manager.shutdown()


@pytest.mark.parametrize(
    ("durable", "mapped"),
    [
        ("offline", "sleeping"),
        ("idle", "idle"),
        ("thinking", "thinking"),
        ("working", "acting"),
        ("verifying", "thinking"),
        ("learning", "thinking"),
        ("waiting_approval", "waiting"),
        ("error", "error"),
        ("sleeping", "sleeping"),
    ],
)
def test_singleton_manager_mirrors_state_onto_overlay(singleton, overlay, durable, mapped):
    singleton.set_state(durable, detail=f"detail for {durable}")
    snap = overlay.snapshot()
    assert snap["state"] == mapped
    assert f"detail for {durable}" in snap["rationale"]


def test_scratch_manager_does_not_touch_global_overlay(tmp_path, overlay):
    before = overlay.snapshot()
    scratch = PresenceManager(tmp_path / "scratch.json")
    try:
        assert presence_mod._manager is not scratch
        scratch.set_state("working", detail="scratch work")
    finally:
        scratch.shutdown()
    after = overlay.snapshot()
    assert after["state"] == "idle"
    assert after["version"] == before["version"]


def test_same_state_rationale_update_moves_bridge_version(overlay):
    first = overlay.set_state("thinking", rationale="reading config.py")
    again = overlay.set_state("thinking", rationale="reading config.py")
    assert again["version"] == first["version"]
    changed = overlay.set_state("thinking", rationale="running tests")
    assert changed["state"] == "thinking"
    assert changed["rationale"] == "running tests"
    assert changed["version"] > first["version"]


def test_waiting_is_a_known_overlay_state():
    assert "waiting" in overlay_states.STATES
    assert overlay_states.STATES.index("waiting") == overlay_states.STATES.index("speaking") + 1
    assert overlay_states.normalize_state("waiting") == "waiting"


def test_renderer_and_styles_know_waiting_mood():
    app_js = (ROOT / "gateway" / "static" / "presence" / "app.js").read_text(encoding="utf-8")
    app_css = (ROOT / "gateway" / "static" / "presence" / "app.css").read_text(encoding="utf-8")
    # One palette + one mood entry for the new state.
    assert app_js.count("waiting: { core:") == 1
    assert app_js.count("waiting: { spin:") == 1
    assert 'state.name === "waiting"' in app_js
    assert '.point-label[data-tone="waiting"]' in app_css
