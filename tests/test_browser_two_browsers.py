"""Two browsers exist and Rover must never confuse them again.

Live failure (run web_local_e2515730): the person said "open youtube and play
the first video". Rover launched the person's visible Chrome with
computer_action, drove its own hidden headless page with browser_navigate,
claimed YouTube was playing on screen, then taskkill'ed every chrome.exe to
"close" what it had opened - taking the person's Room tab with it.

These tests pin the separation: the built-in browser says it is hidden and
separate; open_in_browser is the handoff to the person's own visible browser;
desktop awareness labels on-screen browsers as the person's; and the prompts
carry the rule.
"""

from __future__ import annotations

import webbrowser

from core.awareness.render import render_snapshot
from core.undo_inventory import NOT_STATE_CHANGING, READ_ONLY, classify_candidate
from tools.browser import TOOL_MAP, TOOLS, open_in_browser


def _description(name: str) -> str:
    for tool in TOOLS:
        fn = tool.get("function", {})
        if fn.get("name") == name:
            return str(fn.get("description") or "")
    raise AssertionError(f"{name} has no schema in tools.browser.TOOLS")


def _registered(name: str) -> str:
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    for tool in tool_registry.definitions:
        fn = tool.get("function", {})
        if fn.get("name") == name:
            return str(fn.get("description") or "")
    raise AssertionError(f"{name} is not registered")


def test_open_in_browser_is_registered_and_speaks_of_the_persons_visible_browser():
    description = _registered("open_in_browser")
    lowered = description.lower()
    assert "person's own normal, visible browser" in lowered
    assert "cannot read or control" in lowered
    assert "not the built-in browser" in lowered
    assert "open_in_browser" in TOOL_MAP


def test_builtin_browser_tools_say_they_are_hidden_and_not_the_persons():
    for name in (
        "browser_navigate",
        "browser_click",
        "browser_type",
        "browser_screenshot",
        "browser_extract",
        "browser_close",
    ):
        lowered = _description(name).lower()
        assert "built-in" in lowered and "hidden" in lowered, name
        assert "person's" in lowered or "person" in lowered, name
    navigate = _description("browser_navigate").lower()
    assert "open_in_browser" in navigate, "the built-in navigate points at the handoff tool"
    assert "headless" in navigate and "not on the person's screen" in navigate
    assert "never closes the person's normal browser" in _description("browser_close").lower()


def test_computer_action_says_it_acts_on_the_persons_visible_desktop():
    lowered = _registered("computer_action").lower()
    assert "person's live, visible desktop" in lowered
    assert "not rover's built-in" in lowered


def test_open_in_browser_hands_the_address_to_the_persons_default_browser(monkeypatch):
    calls = []

    def fake_open(url, new=0, autoraise=True):  # noqa: ARG001
        calls.append((url, new))
        return True

    monkeypatch.setattr(webbrowser, "open", fake_open)
    result = open_in_browser("youtube.com")
    assert result["ok"] is True
    assert result["url"] == "https://youtube.com"
    assert calls == [("https://youtube.com", 2)]
    assert "not rover's built-in" in result["where"].lower()
    assert "cannot read" in result["where"].lower()


def test_open_in_browser_refuses_script_urls_and_turns_words_into_a_search(monkeypatch):
    calls = []
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: calls.append(url) or True)

    refused = open_in_browser("javascript:alert(1)")
    assert refused["ok"] is False
    assert "only http and https" in refused["error"]
    assert calls == []

    searched = open_in_browser("cats playing piano")
    assert searched["ok"] is True
    assert searched["url"].startswith("https://duckduckgo.com/?q=")
    assert "cats+playing+piano" in searched["url"]


def test_open_in_browser_reports_when_no_default_browser_accepted(monkeypatch):
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: False)
    result = open_in_browser("https://example.com")
    assert result["ok"] is False
    assert "no default browser" in result["error"]
    assert result["url"] == "https://example.com"
    assert "computer_action" in result["hint"]


def test_open_in_browser_is_allowed_network_and_explicitly_changes_nothing():
    from core.permissions import permission_manager

    info = permission_manager.classify("open_in_browser", {"url": "https://example.com"})
    assert info["risk"] == "network"
    assert info["default"] == "allow"
    assert "open_in_browser" in NOT_STATE_CHANGING
    row = classify_candidate("open_in_browser", "network")
    assert row is not None
    assert row["guarantee"] == READ_ONLY
    assert row["effect"] == "none"
    assert "person's own browser" in row["how"]


def test_roomy_core_tools_keep_the_handoff_tool():
    from core.tool_select import ROOMY_CORE_TOOLS

    assert "open_in_browser" in ROOMY_CORE_TOOLS


def test_awareness_says_on_screen_browsers_are_the_persons_not_rovers():
    snapshot = {
        "focused": {"ok": True, "value": {"process": "chrome.exe", "title": "rover - Chromium"}},
        "windows": {"ok": True, "value": [{"process": "chrome.exe", "title": "rover - Chromium"}]},
    }
    text = render_snapshot(snapshot)
    assert "person's own visible browser" in text
    assert "not Rover's built-in" in text

    quiet = render_snapshot(
        {
            "focused": {"ok": True, "value": {"process": "notepad.exe", "title": "note.txt"}},
            "windows": {"ok": True, "value": [{"process": "notepad.exe", "title": "note.txt"}]},
        }
    )
    assert "built-in" not in quiet


def test_prompts_tell_rover_which_browser_is_which(monkeypatch):
    from core.agent import RoverAgent
    from core.config import config

    monkeypatch.setattr(config, "prompt_compact_mode", "off", raising=False)
    agent = RoverAgent(model="mock/mock", mode="agent")

    full = agent._build_system_prompt("open youtube and play the first video").lower()
    assert "two browsers exist" in full
    assert "open_in_browser" in full
    assert "taskkill chrome.exe/msedge.exe" in full
    assert "never on the person's screen" in full

    compact = agent._build_compact_system_prompt("open youtube and play the first video").lower()
    assert "built-in hidden headless page" in compact
    assert "open_in_browser" in compact
    assert "taskkill" in compact


def test_shell_warns_when_a_command_kills_the_persons_browser_processes():
    from tools.shell import _browser_kill_warning

    warning = _browser_kill_warning("taskkill /F /IM chrome.exe /T")
    assert warning and "browser_close" in warning and "Room tab" in warning
    assert _browser_kill_warning("powershell -Command Stop-Process -Name msedge -Force")
    assert _browser_kill_warning("pkill -f firefox")
    assert _browser_kill_warning("taskkill /F /IM notepad.exe /T") is None
    assert _browser_kill_warning("chromedriver --version") is None
    assert _browser_kill_warning("Get-Process chrome") is None
