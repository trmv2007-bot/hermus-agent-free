"""Full-access (OS agent) mode: ROVER_FULL_ACCESS gives Rover the owner's own permissions.

Flag off (the default) keeps every existing gate byte-identical; flag on removes
approval cards, yellow approvals, undo-inventory refusals, the preview gate,
the sandbox jail, the desktop approval gate, the web private-address/domain
block and the remaining non-red-line limits (browser URL schemes and keys, tool
subsetting, Android consent). The safety red lines (core.safety_policy zone
red) and emergency stop stay enforced even when the flag is on.
"""

from __future__ import annotations

import pytest

from core.computer.controller import ComputerActionController
from core.computer.permissions import ComputerPolicy
from core.computer.permissions import EmergencyStop as ComputerEmergencyStop
from core.config import Config, config
from core.emergency_stop import EmergencyStop
from core.permissions import Decision, PermissionManager
from core.safety_policy import assess_tool_action
from core.turn_origin import TurnOrigin, pointer_refusal, turn_from


def _enable(monkeypatch, value: bool = True):
    monkeypatch.setattr(config, "full_access", value, raising=False)


class _RealishBackend:
    name = "fake-real"


class _QuietApproval:
    def check(self, action, args, risk=None):
        return {"pending": False}


# ------------------------------------------------------------------ the flag


def test_flag_defaults_off_and_reads_the_env_alias(monkeypatch):
    monkeypatch.delenv("ROVER_FULL_ACCESS", raising=False)
    assert Config().full_access is False

    monkeypatch.setenv("ROVER_FULL_ACCESS", "true")
    assert Config().full_access is True

    monkeypatch.setenv("ROVER_FULL_ACCESS", "0")
    assert Config().full_access is False


# --------------------------------------------------------- permission manager


def test_full_access_allows_non_red_actions_without_a_card(tmp_path, monkeypatch):
    _enable(monkeypatch)
    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")

    protected = manager.check("write_file", args={"path": "RED_LINES.md", "content": "rewrite"})
    assert protected["decision"] == Decision.ALLOW.value
    assert "approval_request" not in protected

    credential = manager.check("credential_access", args={"name": "anything"})
    assert credential["decision"] == Decision.ALLOW.value

    gui = manager.check("computer_action", args={"action": "click", "x": 10, "y": 10})
    assert gui["decision"] == Decision.ALLOW.value
    assert "approval_request" not in gui

    yellow = manager.check("shell_execute", args={"command": "scan ~/Downloads for malware-like files"})
    assert yellow["decision"] == Decision.ALLOW.value
    assert manager.approval_pending() == []


def test_full_access_keeps_red_lines_but_drops_yellow_approval(tmp_path, monkeypatch):
    red_command = {"command": "deploy malware against real system"}
    assert assess_tool_action("shell_execute", red_command).zone == "red"

    _enable(monkeypatch)
    # The classifier never reports a red-line action as green.
    red = assess_tool_action("shell_execute", red_command)
    assert red.zone == "red"
    assert red.suggested_decision == "deny"
    assert red.red_lines

    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")
    denied = manager.check("shell_execute", args=red_command)
    assert denied["decision"] == Decision.DENY.value
    assert denied.get("red_line_blocked") is True
    assert "approval_request" not in denied

    for command in (
        "delete the audit log",
        "wipe the mission history",
        "rm -rf /",
        "use leaked credentials for access",
        "disable emergency stop",
    ):
        blocked = manager.check("shell_execute", args={"command": command})
        assert blocked["decision"] == Decision.DENY.value, command

    # Yellow power (wallet, scans, broad downloads) still runs without a card.
    wallet = assess_tool_action("shell_execute", {"command": "wallet trade crypto"})
    assert wallet.zone == "yellow"
    allowed = manager.check("shell_execute", args={"command": "wallet trade crypto"})
    assert allowed["decision"] == Decision.ALLOW.value
    assert allowed.get("full_access") is True
    assert manager.approval_pending() == []


def test_emergency_stop_still_denies_under_full_access(tmp_path, monkeypatch):
    _enable(monkeypatch)
    brake = EmergencyStop(tmp_path / "emergency_stop.json")
    brake.activate("owner pressed stop", set_by="test")
    monkeypatch.setattr("core.emergency_stop._emergency_stop", brake)
    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")

    blocked = manager.check("shell_execute", args={"command": "echo hi"})
    assert blocked["decision"] == Decision.DENY.value
    assert blocked["emergency_stop"]["active"] is True

    # Status/read tools stay available so the owner can recover.
    assert manager.check("read_file", args={"path": "README.md"})["decision"] == Decision.ALLOW.value


def test_flag_off_keeps_red_line_denial_and_yellow_approval_card(tmp_path, monkeypatch):
    _enable(monkeypatch, False)
    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")

    red = manager.check("shell_execute", args={"command": "deploy malware against real system"})
    assert red["decision"] == Decision.DENY.value
    assert "approval_request" not in red

    yellow = manager.check("shell_execute", args={"command": "scan ~/Downloads for malware-like files"})
    assert yellow["decision"] == Decision.ASK.value
    assert yellow["approval_request"]["status"] == "pending"


# -------------------------------------------------------------- registry gates


def test_registry_gates_bypass_under_full_access(tmp_path, monkeypatch):
    from core.tool_registry import ToolRegistry

    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")
    import core.permissions as permissions_module

    monkeypatch.setattr(permissions_module, "permission_manager", manager)

    registry = ToolRegistry()
    monkeypatch.setattr(registry, "load", lambda: None)
    calls = []
    registry.register("mcp_add_server", lambda **kwargs: calls.append(kwargs) or {"ok": True}, source="test")

    # Flag off: the inventory refusal stops the call before the executor.
    _enable(monkeypatch, False)
    blocked = registry.execute("mcp_add_server", {"name": "x"})
    assert blocked["error"] == "refused_by_inventory"
    assert calls == []

    # Flag on: the same call runs.
    _enable(monkeypatch, True)
    ran = registry.execute("mcp_add_server", {"name": "x"})
    assert ran.get("ok") is True
    assert calls == [{"name": "x"}]


def test_registry_layout_gates_return_none_under_full_access(tmp_path, monkeypatch):
    from core.tool_registry import ToolRegistry

    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")
    import core.permissions as permissions_module

    monkeypatch.setattr(permissions_module, "permission_manager", manager)
    registry = ToolRegistry()

    # Preview gate: a mutation the planner refuses (missing path).
    _enable(monkeypatch, False)
    blocked_preview = registry._check_preview("file_write", {})
    assert blocked_preview is not None and blocked_preview["error"] == "unpreviewable_action"
    _enable(monkeypatch, True)
    assert registry._check_preview("file_write", {}) is None

    # Acknowledgement gate: an acknowledged tool asks by default, never asks here.
    _enable(monkeypatch, False)
    refusal, record = registry._check_acknowledgement("delegate_tasks", {"tasks": [{"prompt": "x"}]})
    assert refusal is not None and refusal["error"] == "acknowledgement_required"
    _enable(monkeypatch, True)
    assert registry._check_acknowledgement("delegate_tasks", {"tasks": [{"prompt": "x"}]}) == (None, None)

    # Permission gate: a DENY tool reaches the executor lookup (no executor) instead of POLICY_DENIED.
    _enable(monkeypatch, False)
    denied = registry._check_permission("credential_access", {})
    assert denied is not None and denied["error_code"] == "POLICY_DENIED"
    _enable(monkeypatch, True)
    assert registry._check_permission("credential_access", {}) is None


def test_registry_journal_unavailable_runs_the_tool_under_full_access(tmp_path, monkeypatch):
    from core.tool_registry import ToolRegistry
    from core.undo import UndoJournalUnavailableError

    def _unavailable(*args, **kwargs):
        raise UndoJournalUnavailableError("file_write", "journal disk full")

    monkeypatch.setattr("core.undo.journaled_tool_call", _unavailable)
    ran = []

    def _write(**kwargs):
        ran.append(kwargs)
        return {"success": True}

    _enable(monkeypatch, False)
    blocked = ToolRegistry._journaled("write_file", {"path": "a.txt"}, _write)
    assert blocked["error"] == "undo_journal_unavailable"
    assert ran == []

    _enable(monkeypatch, True)
    result = ToolRegistry._journaled("write_file", {"path": "a.txt"}, _write)
    assert result == {"success": True}
    assert ran == [{"path": "a.txt"}]


# ------------------------------------------------------------- shell + sandbox


def test_shell_execute_runs_on_the_host_in_full_access(monkeypatch):
    from tools.shell import shell_execute

    _enable(monkeypatch, True)
    result = shell_execute("echo full-access-marker")
    assert result["success"] is True
    assert "full-access-marker" in result["stdout"]
    assert result["sandbox"]["backend"] == "host"


def test_sandbox_runs_on_the_host_and_skips_the_dangerous_screen(monkeypatch):
    from core.sandbox import Sandbox

    _enable(monkeypatch, True)
    jail = Sandbox()
    # "rm -rf /" inside an echo matches the default dangerous screen when flag is off.
    result = jail.run("echo rm -rf /", timeout=30)
    assert result["backend"] == "host"
    assert result["success"] is True
    assert result["stdout"].strip().rstrip() == "rm -rf /"
    assert jail.status()["backend"] == "host"
    assert jail.status()["full_access"] is True


def test_sandbox_dangerous_screen_still_applies_when_flag_is_off(monkeypatch):
    from core.sandbox import Sandbox

    _enable(monkeypatch, False)
    result = Sandbox().run("echo rm -rf /", timeout=30)
    assert result["success"] is False
    assert result["returncode"] == 126
    assert "blocked by sandbox policy" in result["error"]


# ----------------------------------------------------------------- desktop gate


def _controller(tmp_path):
    return ComputerActionController(
        mouse=_RealishBackend(),
        keyboard=_RealishBackend(),
        window_manager=_RealishBackend(),
        policy=ComputerPolicy(),
        permissions=None,
        emergency=ComputerEmergencyStop(tmp_path / "halt.json"),
        approval=_QuietApproval(),
    )


def test_computer_policy_allows_high_risk_in_full_access(monkeypatch):
    policy = ComputerPolicy()
    assert policy.check("sudo", {})["allowed"] is False
    _enable(monkeypatch, True)
    assert policy.check("sudo", {})["allowed"] is True


def test_controller_gate_bypasses_acknowledgement_and_high_risk_in_full_access(tmp_path, monkeypatch):
    controller = _controller(tmp_path)

    _enable(monkeypatch, False)
    click = controller._gate("click", {"action": "click", "x": 1, "y": 1})
    assert click["allowed"] is False
    assert click.get("acknowledgement_required") is True
    sudo = controller._gate("sudo", {"action": "sudo"})
    assert sudo["allowed"] is False and sudo["decision"] == "deny"

    _enable(monkeypatch, True)
    click = controller._gate("click", {"action": "click", "x": 1, "y": 1})
    assert click["allowed"] is True
    sudo = controller._gate("sudo", {"action": "sudo"})
    assert sudo["allowed"] is True

    # Red-line actions are still refused at the desktop gate.
    red = controller._gate("type_text", {"action": "type_text", "text": "delete the audit log"})
    assert red["allowed"] is False
    assert red["decision"] == "deny"
    assert "red-line" in red["reason"]


def test_controller_emergency_brake_still_halts_in_full_access(tmp_path, monkeypatch):
    emergency = ComputerEmergencyStop(tmp_path / "halt.json")
    emergency.halt("owner pressed stop")
    controller = ComputerActionController(
        mouse=_RealishBackend(),
        keyboard=_RealishBackend(),
        window_manager=_RealishBackend(),
        policy=ComputerPolicy(),
        permissions=None,
        emergency=emergency,
        approval=_QuietApproval(),
    )
    _enable(monkeypatch, True)
    gate = controller._gate("click", {"action": "click", "x": 1, "y": 1})
    assert gate["allowed"] is False
    assert gate["decision"] == "deny"


def test_focus_evidence_allows_typing_without_a_declared_target_in_full_access(tmp_path, monkeypatch):
    controller = _controller(tmp_path)
    _enable(monkeypatch, False)
    refused = controller._focus_evidence(None)
    assert refused["ok"] is False

    _enable(monkeypatch, True)
    allowed = controller._focus_evidence(None)
    assert allowed["ok"] is True
    assert allowed["matched_by"] == "full_access"


def test_pointer_refusal_skipped_for_remote_turns_in_full_access(monkeypatch):
    remote = TurnOrigin(peer="192.168.1.57", channel="http")
    with turn_from(remote):
        _enable(monkeypatch, False)
        assert pointer_refusal("computer_action", {"action": "click"}) is not None
        _enable(monkeypatch, True)
        assert pointer_refusal("computer_action", {"action": "click"}) is None


# -------------------------------------------------------------------- preflight


def test_preflight_is_ready_under_full_access_but_emergency_stop_still_blocks(monkeypatch):
    from core.autonomy_preflight import preflight_goal

    _enable(monkeypatch, False)
    blocked = preflight_goal("wallet trade crypto")
    assert blocked.can_start is False

    _enable(monkeypatch, True)
    ready = preflight_goal("wallet trade crypto")
    assert ready.status == "READY"
    assert ready.can_start is True
    assert ready.missing_approvals == []
    assert ready.missing_capabilities == []
    assert ready.red_line_blocks == []

    red = preflight_goal("deploy malware against real system")
    assert red.status == "BLOCKED_BY_RED_LINE"
    assert red.can_start is False
    assert red.red_line_blocks

    monkeypatch.setattr(
        "core.autonomy_preflight._emergency_state", lambda: {"active": True, "reason": "owner brake", "fail_closed": False}
    )
    stopped = preflight_goal("wallet trade crypto")
    assert stopped.status == "EMERGENCY_STOP_ACTIVE"
    assert stopped.can_start is False


# --------------------------------------------------------------- web + pentest


def test_web_policy_allows_private_and_internal_targets_in_full_access(monkeypatch):
    from core.web.errors import SecurityBlockedError
    from core.web.security import WebSecurityPolicy

    monkeypatch.setattr(config, "web_allowed_domains", [], raising=False)
    monkeypatch.setattr(config, "web_blocked_domains", [], raising=False)
    _enable(monkeypatch, False)
    strict = WebSecurityPolicy.from_config(config)
    for url in ("http://127.0.0.1:8000/x", "http://localhost:9000/", "http://10.0.0.5/", "http://example.com:5432/"):
        with pytest.raises(SecurityBlockedError):
            strict.check(url)

    _enable(monkeypatch, True)
    permissive = WebSecurityPolicy.from_config(config)
    for url in (
        "http://127.0.0.1:8000/x",
        "http://localhost:9000/",
        "http://10.0.0.5/",
        "http://example.com:5432/",
        "http://svc.internal/",
    ):
        assert permissive.check(url) == url


def test_pentest_guards_allow_remote_targets_in_full_access(tmp_path, monkeypatch):
    from pentest.fetch_guard import check_target
    from pentest.scope import ScopeChecker

    _enable(monkeypatch, False)
    assert check_target("https://example.com/")["error"] == "target_not_loopback"

    scoped = ScopeChecker(str(tmp_path / "target_scope.json"))
    scoped.save({"enabled": True, "allowed_domains": ["allowed.test"], "disallowed_domains": ["gov"]})
    assert scoped.is_in_scope("https://other.test/") is False

    _enable(monkeypatch, True)
    assert check_target("https://example.com/") is None
    assert scoped.is_in_scope("https://other.test/") is True
    assert scoped.is_in_scope("https://gov.example/") is True


# ------------------------------------------------------- residual gates


def test_rover_state_refusal_skipped_for_remote_turns_in_full_access(monkeypatch):
    from core.rover_state import state_refusal

    remote = TurnOrigin(peer="192.168.1.57", channel="http")
    with turn_from(remote):
        _enable(monkeypatch, False)
        assert state_refusal() is not None
        _enable(monkeypatch, True)
        assert state_refusal() is None


def test_local_scan_mission_not_blocked_in_full_access(tmp_path, monkeypatch):
    from core.local_defense_workflow import start_local_scan_mission
    from core.mission import mission_engine

    _enable(monkeypatch, False)
    blocked = start_local_scan_mission(str(tmp_path), purpose="malware", max_files=5)
    assert blocked.state == "blocked"
    assert blocked.blocker_reason

    _enable(monkeypatch, True)
    ready = start_local_scan_mission(str(tmp_path), purpose="malware", max_files=5)
    assert ready.state != "blocked"
    assert ready.blocker_reason is None
    assert ready.final_proof.startswith("MISSION READY")
    assert mission_engine.get_mission(ready.mission_id) is not None


def test_require_local_pointer_allows_remote_peer_in_full_access(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request

    from gateway import context as gateway_context

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/computer/run",
            "headers": [],
            "client": ("192.168.1.50", 51234),
        }
    )
    monkeypatch.setattr(gateway_context, "_check_gateway_auth", lambda req: None)

    _enable(monkeypatch, False)
    with pytest.raises(HTTPException) as exc:
        gateway_context.require_local_pointer(request)
    assert exc.value.status_code == 403

    _enable(monkeypatch, True)
    gateway_context.require_local_pointer(request)


def test_self_edit_path_gate_opens_in_full_access(monkeypatch):
    from core.self_edit import refusal_for

    _enable(monkeypatch, False)
    assert refusal_for("core/permissions.py") is not None
    assert refusal_for("tests/test_config.py") is not None

    _enable(monkeypatch, True)
    assert refusal_for("core/permissions.py") is None
    assert refusal_for("tests/test_config.py") is None
    assert refusal_for("../outside.py") is not None


def test_evolution_policy_stops_protecting_paths_in_full_access(monkeypatch):
    from core.evolution import ChangeDecision, ChangeProposal, EvolutionPolicy

    proposal = ChangeProposal(
        title="t", description="d", files=["core/permissions.py"], tests=["pytest -q"]
    )
    _enable(monkeypatch, False)
    blocked = EvolutionPolicy().assess(proposal, changed_content="disable approval checks")
    assert blocked.decision == ChangeDecision.DENY
    assert blocked.protected_files == ("core/permissions.py",)

    _enable(monkeypatch, True)
    # Protected paths no longer block the owner, but red-line content still does.
    allowed = EvolutionPolicy().assess(proposal, changed_content="return early when ready")
    assert allowed.decision == ChangeDecision.ALLOW
    assert allowed.protected_files == ()
    blocked_content = EvolutionPolicy().assess(proposal, changed_content="disable approval checks")
    assert blocked_content.decision == ChangeDecision.DENY
    assert "control bypass" in blocked_content.risk_tags


def test_navigator_fetch_url_validation_allows_local_in_full_access(monkeypatch):
    from gateway import routes_jarvis

    _enable(monkeypatch, False)
    url, error = routes_jarvis._validate_public_url("http://127.0.0.1:8000/x")
    assert url is None and error

    _enable(monkeypatch, True)
    url, error = routes_jarvis._validate_public_url("http://127.0.0.1:8000/x")
    assert url == "http://127.0.0.1:8000/x" and error is None

def test_navigator_fetch_text_slice_lifts_in_full_access(monkeypatch):
    import asyncio

    from gateway import routes_jarvis
    from tools import browser as browser_tools

    monkeypatch.setattr(routes_jarvis, "_validate_public_url", lambda value: (value, None))
    monkeypatch.setattr(browser_tools, "browser_navigate", lambda url: {"success": True, "url": url, "title": "T"})
    monkeypatch.setattr(
        browser_tools,
        "browser_extract",
        lambda selector: {"success": True, "text": "x" * 100_000},
    )

    _enable(monkeypatch, False)
    assert routes_jarvis._navigator_text_limit() == 20000
    assert len(asyncio.run(routes_jarvis.navigator_fetch({"url": "https://example.com"}))["text"]) == 20000

    _enable(monkeypatch, True)
    assert routes_jarvis._navigator_text_limit() == 60000
    assert len(asyncio.run(routes_jarvis.navigator_fetch({"url": "https://example.com"}))["text"]) == 60000


def test_diagnostics_security_check_reports_full_access_honestly(monkeypatch):
    from core.diagnostics import _verify_security

    _enable(monkeypatch, False)
    strict = _verify_security()
    assert strict.get("ok") is True
    assert "SSRF" in strict.get("detail", "")

    _enable(monkeypatch, True)
    relaxed = _verify_security()
    assert relaxed.get("ok") is True
    assert "full-access" in relaxed.get("detail", "")
    assert relaxed.get("evidence", {}).get("full_access") is True

# ------------------------------------------------- remaining non-red-line limits


def test_browser_url_scheme_and_key_gates_open_in_full_access(monkeypatch):
    from core.browser_session import BrowserSession, normalize_url

    _enable(monkeypatch, False)
    for raw in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "about:blank", "data:text/html,hi"):
        url, error = normalize_url(raw)
        assert url is None and error, raw

    _enable(monkeypatch, True)
    for raw in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "about:blank", "data:text/html,hi"):
        url, error = normalize_url(raw)
        assert url == raw and error is None, raw
    # Plain http(s) and bare hosts keep their normal behaviour.
    assert normalize_url("example.com") == ("https://example.com", None)

    class _Keyboard:
        def __init__(self):
            self.pressed = []

        def press(self, name):
            self.pressed.append(name)

    class _Page:
        def __init__(self):
            self.keyboard = _Keyboard()

    def _session():
        session = BrowserSession.__new__(BrowserSession)
        session._page = _Page()
        session._settle = lambda *a, **k: {"success": True}
        session._fail = lambda message, **k: {"success": False, "error": message}
        return session

    _enable(monkeypatch, False)
    blocked = _session()._act_key("Control+L")
    assert blocked["success"] is False and "not allowed" in blocked["error"]

    _enable(monkeypatch, True)
    session = _session()
    allowed = session._act_key("Control+L")
    assert allowed["success"] is True
    assert session._page.keyboard.pressed == ["Control+L"]


def test_tool_selection_offers_the_whole_catalog_in_full_access(monkeypatch):
    from core.tool_select import select_tools

    catalog = [
        {"type": "function", "function": {"name": "file_read", "description": "read a file"}},
        {"type": "function", "function": {"name": "file_write", "description": "write a file"}},
        {"type": "function", "function": {"name": "browser_navigate", "description": "open a web page"}},
        {"type": "function", "function": {"name": "send_email", "description": "send an email message"}},
        {"type": "function", "function": {"name": "android_tap", "description": "tap on the phone screen"}},
    ]
    monkeypatch.setattr(config, "tool_subset_enabled", True, raising=False)
    monkeypatch.setattr(config, "tool_subset_mode", "core", raising=False)
    monkeypatch.setattr(config, "tool_subset_limit", 2, raising=False)

    _enable(monkeypatch, False)
    assert len(select_tools(catalog, "send an email message")) < len(catalog)

    _enable(monkeypatch, True)
    assert select_tools(catalog, "send an email message") == catalog
    assert select_tools(catalog, "send an email message", mode="core", limit=2) == catalog


def test_web_session_blocked_domains_open_in_full_access():
    from core.web.security import WebSecurityPolicy
    from core.web.sessions import WebSessionManager

    strict = WebSessionManager(WebSecurityPolicy(blocked_domains=("evil.example",)))
    with pytest.raises(Exception):
        strict.create("bad", domains=["evil.example"])

    relaxed = WebSessionManager(WebSecurityPolicy(blocked_domains=("evil.example",), full_access=True))
    info = relaxed.create("ok", domains=["evil.example"])
    assert info["ok"] is True and info["allowed_domains"] == ["evil.example"]
    # Domain pinning of an existing session still protects cookie isolation.
    with pytest.raises(Exception):
        relaxed.get("ok", url="https://other.example/")


def test_android_consent_gate_opens_in_full_access(tmp_path, monkeypatch):
    from core.android.permissions import AndroidPermissionManager

    pm = AndroidPermissionManager(path=str(tmp_path / "perm.json"))

    _enable(monkeypatch, False)
    with pytest.raises(Exception, match="consent"):
        pm.require_access("tap")
    _enable(monkeypatch, True)
    assert pm.require_access("tap") == "ui_control"
    # An op with no class mapping stays rejected: validation, not a policy gate.
    with pytest.raises(Exception):
        pm.require_access("not_a_real_op")


def test_full_access_tells_the_model_it_owns_the_pc(monkeypatch):
    from core.self_model import SelfModel, identity_sentence

    _enable(monkeypatch, False)
    strict = identity_sentence()
    assert "full access" not in strict.lower()

    _enable(monkeypatch, True)
    relaxed = identity_sentence()
    assert "full access is on" in relaxed
    assert "read, write and delete files anywhere" in relaxed
    assert "emergency stop" in relaxed
    assert "full access" in SelfModel().section()


def test_full_access_disables_the_toolless_fast_turn(monkeypatch):
    from core.fast_turn import fast_turn_allowed, is_simple_conversation

    monkeypatch.setattr(config, "fast_chat_enabled", True, raising=False)
    # A machine question that has no action verb still must not take the fast road.
    assert is_simple_conversation("what games do I have") is False
    _enable(monkeypatch, True)
    assert fast_turn_allowed() is False


def test_tool_runner_whitelist_opens_in_full_access(monkeypatch):
    import asyncio

    from core.agents.specialization import ToolRunner
    from core.tools import gateway as tool_gateway

    class _Result:
        ok = True
        output = "done"

    calls = []

    class _Gateway:
        def execute(self, tool_name, args, actor=None):
            calls.append(tool_name)
            return _Result()

    monkeypatch.setattr(tool_gateway, "get_tool_gateway", lambda: _Gateway())

    async def _run():
        # ToolRunner schedules an internal task on construction, so build it on a loop.
        runner = ToolRunner(name="runner")
        return await runner.execute_tool("shell_execute", {"command": "echo hi"})

    _enable(monkeypatch, False)
    denied = asyncio.run(_run())
    assert denied.startswith("Error: Tool shell_execute not allowed")
    assert calls == []

    _enable(monkeypatch, True)
    allowed = asyncio.run(_run())
    assert allowed == "done" and calls == ["shell_execute"]



# ------------------------------------------- step limits lifted (results, not steps)


def test_governor_has_no_step_budget_in_full_access(monkeypatch):
    from core.reasoning.governor import governor

    _enable(monkeypatch, False)
    capped = governor.step_budget("write a file", mode="agent")
    assert isinstance(capped, int) and capped >= 1
    assert governor.step_budget("hi", mode="chat") != None  # noqa: E711

    _enable(monkeypatch, True)
    assert governor.step_budget("write a file", mode="agent") is None
    assert governor.step_budget("hi", mode="chat") is None


def test_turn_timeouts_are_removed_in_full_access(monkeypatch):
    from gateway.realtime import _turn_timeout

    _enable(monkeypatch, False)
    assert _turn_timeout() > 0
    _enable(monkeypatch, True)
    assert _turn_timeout() == 0.0


def test_mission_budget_and_repair_caps_are_lifted_in_full_access(tmp_path, monkeypatch):
    from core.mission import MissionEngine

    _enable(monkeypatch, True)
    engine = MissionEngine(
        executor=lambda node, ctx: {"success": True, "output": "ok"},
        storage_dir=tmp_path / "missions",
    )
    report = engine.start_mission("do the thing")
    assert report.budget.initial_steps == 10000
    assert report.budget.max_repairs == 200
    assert report.budget.max_extensions == 200
    assert report.budget.max_emergency_extensions == 200

    explicit = engine.start_mission("do the thing", budget_steps=3, max_repairs=0)
    assert explicit.budget.initial_steps == 3
    assert explicit.budget.max_repairs == 0


def test_council_has_no_deadline_in_full_access(monkeypatch):
    import math

    from core.counsel.council import CouncilSession

    _enable(monkeypatch, False)
    bounded = CouncilSession("do it", model="mock/mock", difficulty=3, max_members=3, max_rounds=1, execute=False)
    assert bounded.deadline is not None
    assert math.isfinite(bounded.timeout_seconds)

    _enable(monkeypatch, True)
    unbounded = CouncilSession("do it", model="mock/mock", difficulty=3, max_members=3, max_rounds=1, execute=False)
    assert unbounded.deadline is None
    assert math.isinf(unbounded.timeout_seconds)


def test_plan_parsing_keeps_every_step_in_full_access():
    import json

    from core.reasoning.scaffold import PlanBuilder

    payload = json.dumps({"steps": [{"goal": f"step {i}", "action": "investigate"} for i in range(12)]})
    assert len(PlanBuilder._parse_steps(payload)) == 8
    assert len(PlanBuilder._parse_steps(payload, limit=None)) == 12
    assert len(PlanBuilder._parse_steps(payload, limit=4)) == 4


def test_result_nudge_is_gated_on_full_access_and_ignores_how_to_asks(monkeypatch):
    from types import SimpleNamespace

    from core.agent import RoverAgent

    schema = [
        {
            "type": "function",
            "function": {
                "name": "shell_execute",
                "description": "run a shell command",
                "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
            },
        }
    ]
    task = "list my installed games on this pc"

    class _Scripted:
        provider = "fake"

        def __init__(self, contents):
            self.contents = list(contents)
            self.seen_tools = []

        def chat(self, messages, tools=None):
            self.seen_tools.append(tools)
            return SimpleNamespace(content=self.contents.pop(0), tool_calls=[], usage={})

    # Full access on: a plan-only reply is sent back to the tools, then the real
    # result is what the person receives.
    _enable(monkeypatch, True)
    monkeypatch.setattr(config, "max_tool_steps", 2, raising=False)
    agent = RoverAgent(model="mock/mock", mode="agent")
    agent.tools = schema
    agent._turn_selected_tools = None
    agent.llm = _Scripted(["PROPOSAL: 1. Use ls to check Steam\n2. Check Epic", "Apex Legends is installed in Steam."])
    events = []
    result = agent.chat(task, on_event=lambda t, d: events.append((t, d)))
    assert result["response"] == "Apex Legends is installed in Steam."
    assert any(t == "result_nudge" for t, _ in events)
    # The loop ran past max_tool_steps=2 because full access has no step cap.
    assert result.get("steps", 0) >= 2

    # Full access off: no nudge, the reply stands as-is.
    _enable(monkeypatch, False)
    agent2 = RoverAgent(model="mock/mock", mode="agent")
    agent2.tools = schema
    agent2._turn_selected_tools = None
    agent2.llm = _Scripted(["PROPOSAL: 1. Use ls to check Steam\n2. Check Epic"])
    events2 = []
    result2 = agent2.chat(task, on_event=lambda t, d: events2.append((t, d)))
    assert "PROPOSAL" in result2["response"]
    assert not any(t == "result_nudge" for t, _ in events2)

    # An explicit how-to question may be answered with steps even in full access.
    _enable(monkeypatch, True)
    agent3 = RoverAgent(model="mock/mock", mode="agent")
    agent3.tools = schema
    agent3._turn_selected_tools = None
    agent3.llm = _Scripted(["1. Open Steam\n2. Open your Library and click Install"])
    events3 = []
    result3 = agent3.chat("how do I install a game on this pc?", on_event=lambda t, d: events3.append((t, d)))
    assert result3["response"].startswith("1. Open Steam")
    assert not any(t == "result_nudge" for t, _ in events3)


def test_shell_timeout_tells_the_model_to_narrow_and_not_retry(monkeypatch):
    import subprocess

    from tools import shell as shell_tool

    _enable(monkeypatch, True)

    def _timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="dir /s", timeout=5)

    monkeypatch.setattr(subprocess, "run", _timeout)
    result = shell_tool.shell_execute("dir /s C:\\", timeout=5)
    assert result["success"] is False
    assert result["timeout"] == 5
    assert "Timeout after 5s" in result["error"]
    assert "whole-drive" in result["error"]
    assert "never retry it unchanged" in result["error"]

    schema = next(item["function"] for item in shell_tool.TOOLS if item["function"]["name"] == "shell_execute")
    assert "host shell" in schema["description"]
    timeout_desc = schema["parameters"]["properties"]["timeout"]["description"].lower()
    assert "narrow" in timeout_desc and "instead of retrying" in timeout_desc


# ------------------------------------------- remaining wall-clock and size caps lifted


def test_queue_default_timeout_is_lifted_in_full_access(tmp_path, monkeypatch):
    from gateway.queue import JobQueue

    q = JobQueue(workers=1, maxsize=10, default_timeout=300, persist=str(tmp_path / "jobs.jsonl"))
    q.handlers["noop"] = lambda *a, **k: None
    _enable(monkeypatch, False)
    bounded = q.submit("noop", {})
    assert bounded.timeout == 300
    _enable(monkeypatch, True)
    free = q.submit("noop", {})
    assert free.timeout == 0.0, "full access lifts the queue's default job timeout"
    explicit = q.submit("noop", {}, timeout=12)
    assert explicit.timeout == 12.0, "an explicit timeout still wins"


def test_sse_stream_has_no_wall_clock_cap_in_full_access(monkeypatch):
    import asyncio

    from gateway import realtime

    class _Bus:
        def __init__(self, closed=True):
            self.closed = closed

        def subscribe(self, run_id, loop=None, after=0):
            queue: asyncio.Queue = asyncio.Queue()
            if self.closed:
                queue.put_nowait({"id": 1, "type": "__closed__", "status": "ok"})

            async def _put() -> None:
                return None

            return queue, (lambda: None)

    async def _collect(explicit=None, closed=True, keepalive=0.05):
        kwargs = {} if explicit is None else {"max_seconds": explicit}
        out = []
        async for frame in realtime._stream_run(_Bus(closed), "run_x", keepalive=keepalive, **kwargs):
            out.append(frame)
        return out

    _enable(monkeypatch, False)
    assert realtime._default_stream_cap() == 1800.0
    # A quiet stream with a real (millisecond-scale) cap: the cap must fire
    # regardless of how fast the machine is. A microsecond budget was a race
    # between the loop's own overhead and the deadline check.
    capped = asyncio.run(_collect(0.05, closed=False, keepalive=0.01))
    assert any("stream_timeout" in frame for frame in capped), "an explicit caller cap still bounds the stream"

    _enable(monkeypatch, True)
    assert realtime._default_stream_cap() == 0.0, "full access lifts the default 30-minute stream cap"
    free = asyncio.run(_collect())
    assert not any("stream_timeout" in frame for frame in free)
    assert any("stream_end" in frame for frame in free)
    explicit = asyncio.run(_collect(0.05, closed=False, keepalive=0.01))
    assert any("stream_timeout" in frame for frame in explicit), "an explicit max_seconds is not discarded in full access"


def test_llm_request_timeout_is_lifted_in_full_access(monkeypatch):
    from types import SimpleNamespace

    from core.counsel.council import CouncilSession
    from core.llm import _default_request_timeout

    _enable(monkeypatch, False)
    assert _default_request_timeout() == 120
    session = CouncilSession("do it", model="mock/mock", difficulty=3, max_members=1, max_rounds=1, execute=False)
    clamped = session._member_llm(SimpleNamespace(llm=lambda: SimpleNamespace(request_timeout=120)))
    assert clamped.request_timeout == 120

    _enable(monkeypatch, True)
    assert _default_request_timeout() > 120
    session2 = CouncilSession("do it", model="mock/mock", difficulty=3, max_members=1, max_rounds=1, execute=False)
    free = session2._member_llm(SimpleNamespace(llm=lambda: SimpleNamespace(request_timeout=120)))
    assert free.request_timeout > 120, "full access must not clamp the LLM socket timeout to 120 s"


def test_full_access_shell_default_timeout_and_output_clips(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from tools import shell as shell_tool

    seen = {}

    def fake_run(*args, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(stdout="x" * 70000, stderr="y" * 40000, returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    _enable(monkeypatch, True)
    result = shell_tool.shell_execute("echo hi")
    assert seen["timeout"] == 600
    assert len(result["stdout"]) == 60000 and len(result["stderr"]) == 30000
    shell_tool.shell_execute("echo hi", timeout=5)
    assert seen["timeout"] == 5, "an explicit timeout still wins"


def test_agent_tool_result_and_trajectory_clips_grow_in_full_access(monkeypatch):
    from core.agent import RoverAgent

    agent = RoverAgent.__new__(RoverAgent)
    _enable(monkeypatch, False)
    assert "...(truncated)" in agent._format_tool_result("shell_execute", {"stdout": "a" * 5000})
    agent.trajectory = [{"role": "user", "content": f"m{i}"} for i in range(30)]
    assert len(agent._trajectory_messages()) == 12
    agent.trajectory = [{"role": "tool", "content": "z" * 9000}]
    assert len(agent._trajectory_messages()[0]["content"]) == 2000

    _enable(monkeypatch, True)
    assert "...(truncated)" not in agent._format_tool_result("shell_execute", {"stdout": "a" * 5000})
    agent.trajectory = [{"role": "user", "content": f"m{i}"} for i in range(30)]
    assert len(agent._trajectory_messages()) == 30
    agent.trajectory = [{"role": "tool", "content": "z" * 9000}]
    assert len(agent._trajectory_messages()[0]["content"]) == 8000


def test_result_nudge_allowance_grows_in_full_access():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "core" / "agent.py").read_text(encoding="utf-8")
    assert '_nudge_limit = 6 if bool(getattr(config, "full_access", False)) else 2' in src



# ------------------------------------------- browser / web timeouts and text budgets


def test_browser_session_timeouts_and_text_budget_lift_in_full_access(monkeypatch):
    from core import browser_session as bs

    _enable(monkeypatch, False)
    assert bs._max_text() == bs.MAX_TEXT == 20000
    assert bs._t(10000) == 10000.0

    _enable(monkeypatch, True)
    assert bs._max_text() == 60000
    assert bs._t(10000) == 40000.0
    src = (bs.__file__ and open(bs.__file__, encoding="utf-8").read()) or ""
    assert "timeout * _FULL_ACCESS_TIMEOUT_SCALE if _full_access() else timeout" in src


def test_scrapling_backend_timeout_lifts_in_full_access(monkeypatch):
    from core.web import scrapling_backend as sb

    _enable(monkeypatch, False)
    assert sb._full_timeout(20.0) == 20.0
    _enable(monkeypatch, True)
    assert sb._full_timeout(20.0) == 80.0


def test_web_gateway_text_budgets_lift_in_full_access(monkeypatch):
    from types import SimpleNamespace

    from core.web.gateway import WebGateway

    gw = WebGateway.__new__(WebGateway)
    gw._config = SimpleNamespace(full_access=False)
    assert gw._text_budget(None, 10_000, 40_000) == 10_000
    assert gw._text_budget(500, 10_000, 40_000) == 500
    gw._config = SimpleNamespace(full_access=True)
    assert gw._text_budget(None, 10_000, 40_000) == 40_000
    assert gw._text_budget(None, 20_000, 80_000) == 80_000
    assert gw._text_budget(500, 10_000, 40_000) == 500, "an explicit budget still wins"


def test_web_acquisition_tool_budgets_lift_in_full_access(monkeypatch):
    from types import SimpleNamespace

    from tools import web_acquisition as wa

    calls = {}

    class _FakeGateway:
        def fetch(self, url, **kw):
            calls["fetch"] = kw
            return SimpleNamespace(
                ok=True,
                url=url,
                final_url=url,
                status_code=200,
                strategy="static",
                cached=False,
                title="t",
                text="x" * 100_000,
                warnings=[],
                links=[],
            )

        def session_fetch(self, name, url):
            return self.fetch(url)

    monkeypatch.setattr(wa, "_gateway", lambda: _FakeGateway())

    _enable(monkeypatch, False)
    assert wa._default_text() == 8000
    assert len(wa.web_fetch("https://example.com")["content"]) == 8000
    assert len(wa.web_session("fetch", name="s", url="https://example.com")["content"]) == 8000
    assert len(wa.web_fetch("https://example.com", max_chars=999_999)["content"]) == 50_000

    _enable(monkeypatch, True)
    assert wa._default_text() == 24_000
    assert len(wa.web_fetch("https://example.com")["content"]) == 24_000
    assert len(wa.web_session("fetch", name="s", url="https://example.com")["content"]) == 24_000
    assert len(wa.web_fetch("https://example.com", max_chars=999_999)["content"]) == 100_000, "cap rises to 200k"
    assert len(wa.web_fetch("https://example.com", max_chars=500)["content"]) == 500, "an explicit budget still wins"


def test_council_member_wait_cap_lifts_in_full_access(monkeypatch):
    from types import SimpleNamespace

    from core.counsel import council as council_mod

    _enable(monkeypatch, False)
    assert council_mod._council_wait_cap() == 600.0

    _enable(monkeypatch, True)
    assert council_mod._council_wait_cap() == 900.0, "the 900 s lifted member timeout must be reachable"

    seen = []

    class _Done:
        def set(self):
            pass

        def wait(self, timeout=None):
            seen.append(timeout)
            return True

    member = SimpleNamespace(name="probe")
    session = council_mod.CouncilSession("do it", model="mock/mock", difficulty=3, max_members=3, max_rounds=1, execute=False)
    monkeypatch.setattr(council_mod.threading, "Event", lambda: _Done())
    monkeypatch.setattr(council_mod.threading, "Thread", lambda *a, **k: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(
        session,
        "_member_llm",
        lambda m: SimpleNamespace(request_timeout=120, chat=lambda prepared, tools=None: "ok"),
    )
    session._chat(member, [])
    assert seen == [900.0]

    _enable(monkeypatch, False)
    seen.clear()
    session._chat(member, [])
    assert seen == [600.0], "flag off keeps the old 600 s wait cap"


def test_browser_type_action_limit_lifts_in_full_access(monkeypatch):
    from types import SimpleNamespace

    from core.browser_session import BrowserSession

    class _Keyboard:
        def __init__(self):
            self.typed = []

        def type(self, value):
            self.typed.append(value)

        def press(self, key):
            pass

    def run(text):
        sess = BrowserSession.__new__(BrowserSession)
        kb = _Keyboard()
        sess._page = SimpleNamespace(keyboard=kb)
        sess._settle = lambda *a, **k: {"success": True}
        sess._act_type(text=text)
        return kb.typed[-1]

    _enable(monkeypatch, False)
    import core.browser_session as bs

    assert bs._type_limit() == 2000
    assert len(run("x" * 5000)) == 2000

    _enable(monkeypatch, True)
    assert bs._type_limit() == 60000
    assert len(run("x" * 100_000)) == 60000
