"""Rover reads its own core state (brain, capabilities, awareness, missions, helpers, jobs).

The Control Room showed the person what Rover's core holds; the agent itself
could not read any of it. These tests pin the read-only tool that closes the
gap and the fences around it:

  * every section comes from the measured owner, in a compact shape;
  * one broken owner never sinks the other sections;
  * no credential / secret field leaks into the answer;
  * the tool is local-only (the desktop snapshot lists what is open on this PC);
  * the brain probe is cached until ``fresh=True``;
  * the registry holds the tool and the chat prompt points at it.
"""

from __future__ import annotations

import pytest

from core import rover_state
from core.turn_origin import TurnOrigin, turn_from


@pytest.fixture(autouse=True)
def _clear_state_cache():
    rover_state._CACHE.clear()
    yield
    rover_state._CACHE.clear()


def _patch_brain(monkeypatch, calls: dict | None = None):
    import core.brain as brain_mod

    calls = calls if calls is not None else {"resolve": 0}

    def local_status(force=False):
        return {
            "ollama": {"installed": True, "serving": False, "models": []},
            "lmstudio": {"installed": False},
            "nollama": {"installed": False},
        }

    def resolve_brain(**kwargs):
        calls["resolve"] += 1
        return {
            "kind": "pooled",
            "provider": "pooled",
            "name": "pooled-model",
            "model": "pooled/pooled-model",
            "tier": "pooled",
            "reason": "answers from your pooled gateway",
            "privacy": "words leave this machine through your pooled gateway",
            "ladder": [
                {"rung": "local", "state": "skipped", "ref": "", "why": "nothing serving"},
                {"rung": "pooled", "state": "chosen", "ref": "pooled/pooled-model", "why": "gateway answered"},
            ],
        }

    monkeypatch.setattr(brain_mod, "local_status", local_status)
    monkeypatch.setattr(brain_mod, "resolve_brain", resolve_brain)
    monkeypatch.setattr(brain_mod, "pickup_line", lambda b: f"answering with {b['name']} from your pooled gateway")
    monkeypatch.setattr(brain_mod, "fix_command", lambda b, status=None: "start your pooled gateway")
    monkeypatch.setattr(brain_mod, "privacy_tag", lambda provider: "words leave this machine through your pooled gateway")
    monkeypatch.setattr(brain_mod, "speed_hint", lambda b: "answering through your pooled gateway")
    return calls


def test_brain_section_is_measured_and_carries_no_secret(monkeypatch):
    calls = _patch_brain(monkeypatch)
    result = rover_state.read("brain", fresh=True)
    assert result["ok"] is True
    brain = result["sections"]["brain"]
    assert brain["ok"] is True
    assert brain["answers_with"] == "pooled/pooled-model"
    assert brain["kind"] == "pooled"
    assert brain["why"] == "answers from your pooled gateway"
    assert brain["privacy"].startswith("words leave this machine")
    assert brain["fix"] == "start your pooled gateway"
    assert brain["local"]["ollama"] == {"installed": True, "serving": False, "models": []}
    assert [step["rung"] for step in brain["ladder"]] == ["local", "pooled"]
    # No credential-shaped field anywhere in the section.
    flat = repr(brain).lower()
    assert "api_key" not in flat and "sk-" not in flat and "'key'" not in flat
    assert calls["resolve"] == 1


def test_brain_probe_is_cached_until_fresh(monkeypatch):
    calls = _patch_brain(monkeypatch)
    rover_state.read("brain")
    rover_state.read("brain")
    assert calls["resolve"] == 1, "a second read inside the TTL must reuse the resolved brain"
    rover_state.read("brain", fresh=True)
    assert calls["resolve"] == 2


def test_capabilities_section_shape(monkeypatch):
    import core.self_model as sm

    class _FakeSelfModel:
        def capabilities(self):
            return {
                "available": [{"key": "files", "label": "files", "tools": ["file_read", "file_write"]}],
                "unavailable": [
                    {
                        "key": "browser",
                        "label": "browser automation",
                        "tools": ["browser_click"],
                        "enable": "pip install playwright",
                        "reason": "playwright: not detected",
                    }
                ],
                "registered": 12,
            }

    monkeypatch.setattr(sm, "SelfModel", _FakeSelfModel)
    monkeypatch.setattr(sm, "red_line_titles", lambda: ["No resisting shutdown", "No hidden actions or fake logs"])
    result = rover_state.read("capabilities")
    caps = result["sections"]["capabilities"]
    assert caps["ok"] is True
    assert caps["available"] == [{"key": "files", "label": "files", "tools": ["file_read", "file_write"]}]
    assert caps["unavailable"][0]["enable"] == "pip install playwright"
    assert caps["registered"] == 12
    assert "No resisting shutdown" in caps["red_lines"]


def test_unknown_sections_are_reported_not_ignored(monkeypatch):
    _patch_brain(monkeypatch)
    result = rover_state.read("brain, telepathy")
    assert result["unknown_sections"] == ["telepathy"]
    assert result["available_sections"] == list(rover_state.SECTIONS)
    assert set(result["sections"]) == {"brain"}


def test_one_broken_owner_does_not_sink_the_other_sections(monkeypatch):
    _patch_brain(monkeypatch)

    def boom(**kwargs):
        raise RuntimeError("job queue unavailable")

    monkeypatch.setitem(rover_state._READERS, "jobs", boom)
    result = rover_state.read("brain,jobs")
    assert result["sections"]["brain"]["ok"] is True
    assert result["sections"]["jobs"]["ok"] is False
    assert result["sections"]["jobs"]["available"] is False
    assert "job queue unavailable" in result["sections"]["jobs"]["error"]


def test_state_is_refused_from_another_device(monkeypatch):
    called = {"n": 0}

    def reader(**kwargs):
        called["n"] += 1
        return {"ok": True}

    monkeypatch.setitem(rover_state._READERS, "brain", reader)
    with turn_from(TurnOrigin(peer="192.168.1.50", channel="http")):
        result = rover_state.read_for_turn("brain")
    assert result["ok"] is False
    assert result["error"] == "state_local_only"
    assert "local-only" in result["reason"]
    assert "192.168.1.50" in result["reason"]
    assert called["n"] == 0, "a refused remote turn must not read the host state"


def test_registered_tool_reads_state_and_is_local_only(monkeypatch):
    class _Registry:
        def __init__(self):
            self.tools = {}

        def register(self, name, fn, definition, source=""):
            self.tools[name] = (fn, definition, source)

    registry = _Registry()
    rover_state.register(registry)
    assert "rover_state" in registry.tools
    fn, definition, source = registry.tools["rover_state"]
    assert source == "core.rover_state"
    assert definition["type"] == "function"
    assert definition["function"]["name"] == "rover_state"
    assert set(definition["function"]["parameters"]["properties"]) == {"sections", "fresh"}

    seen: dict = {}

    def fake_read(sections=None, *, fresh=False):
        seen["sections"] = sections
        seen["fresh"] = fresh
        return {"ok": True, "sections": {}}

    monkeypatch.setattr(rover_state, "read", fake_read)
    assert fn(sections="goals")["ok"] is True
    assert seen["sections"] == "goals"
    assert fn(sections="all", fresh="true")["ok"] is True
    assert seen["fresh"] is True

    seen.clear()
    with turn_from(TurnOrigin(peer="192.168.1.50", channel="http")):
        refused = fn(sections="brain")
    assert refused["ok"] is False and refused["error"] == "state_local_only"
    assert seen == {}, "refused remote call must not reach the reader"


def test_tool_is_registered_and_offered_on_a_roomy_turn():
    from core.tool_registry import tool_registry
    from core.tool_select import ROOMY_CORE_TOOLS, select_tools, tool_name

    tool_registry.load(force=True)
    listing = tool_registry.list_tools()
    assert "rover_state" in listing["tools"]
    assert listing["sources"].get("rover_state") == "core.rover_state"
    assert "rover_state" in ROOMY_CORE_TOOLS
    chosen = select_tools(tool_registry.definitions, "which model are you running on right now", limit=8)
    assert "rover_state" in {tool_name(tool) for tool in chosen}


def test_prompts_point_at_rover_state(monkeypatch):
    from core.agent import RoverAgent

    assert "rover_state" in rover_state.prompt_hint()
    assert "rover_state" in rover_state.prompt_hint(compact=True)
    schema = {
        "type": "function",
        "function": {"name": "rover_state", "description": "", "parameters": {"type": "object", "properties": {}}},
    }
    agent = RoverAgent(model="pollinations/openai-fast", mode="agent")
    monkeypatch.setattr(agent, "_tools_for_turn", lambda message: [schema])
    compact = agent._build_compact_system_prompt("which model are you?")
    assert "rover_state" in compact
    full = agent._build_system_prompt("which model are you?")
    assert "rover_state" in full


def test_prompt_only_points_at_rover_state_when_the_tool_is_offered(monkeypatch):
    """A tools-free turn that is told to call rover_state emits the call as prose.

    Live chat turns carry no tools (``tools_available: 0``); the real reply came
    back as the literal text ``{"tool": "rover_state", "arguments": {}}``. The
    hint must only appear when the tool is actually on offer.
    """
    from core.agent import RoverAgent

    schema = {
        "type": "function",
        "function": {"name": "rover_state", "description": "", "parameters": {"type": "object", "properties": {}}},
    }
    agent = RoverAgent(model="pollinations/openai-fast", mode="agent")

    monkeypatch.setattr(agent, "_tools_for_turn", lambda message: [])
    assert "rover_state" not in agent._build_compact_system_prompt("which model are you?")
    assert "rover_state" not in agent._build_system_prompt("which model are you?")

    monkeypatch.setattr(agent, "_tools_for_turn", lambda message: [schema])
    assert "rover_state" in agent._build_compact_system_prompt("which model are you?")
    assert "rover_state" in agent._build_system_prompt("which model are you?")
