"""The tools-free Chat Mode is gone and Agent Mode is the default everywhere.

Chat mode answered with no tools at all (``tools_available: 0``), so the model
could not read files, use Rover's own state or do anything but talk. These
tests pin that it is removed from the mode list and that legacy callers still
sending ``mode="chat"`` land on Agent Mode instead of erroring.
"""

from __future__ import annotations

import pytest

from core.modes import AgentMode, get_mode_config, list_modes


def test_chat_is_not_a_mode_anymore():
    assert "chat" not in {mode.value for mode in AgentMode}
    assert "chat" not in list_modes()
    assert "agent" in list_modes()


def test_legacy_chat_mode_lands_on_agent_mode():
    assert get_mode_config("chat").name == "Agent Mode"
    from core.agent import RoverAgent

    agent = RoverAgent(model="pollinations/openai-fast", mode="chat")
    assert agent.mode == AgentMode.AGENT
    assert agent.mode_config.name == "Agent Mode"
    assert agent.mode_config.tools_allowed == ["all"]


def test_agent_is_the_default_mode():
    from core.agent import RoverAgent

    agent = RoverAgent(model="pollinations/openai-fast")
    assert agent.mode == AgentMode.AGENT


def test_default_mode_of_the_api_surface_is_agent():
    from core.orchestrator import ROVEROrchestrator
    from core.rover_engine import Intent

    assert Intent(text="hi").mode == "agent"


def test_persisted_legacy_chat_preference_reads_as_agent(monkeypatch):
    from core.memory import memory
    from core.skin_engine import skin_engine

    monkeypatch.setattr(memory, "load_user_model", lambda: {"preferences": {"mode": "chat"}})
    assert skin_engine.get_current_mode() == "agent"


@pytest.mark.parametrize("mode", ["agent", "multi-agent", "multi-chat", "swe", "engineer"])
def test_remaining_modes_still_resolve(mode):
    assert AgentMode(mode)
