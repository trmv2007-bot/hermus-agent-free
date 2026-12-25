"""Full-access (OS agent) mode: ROVER_FULL_ACCESS gives Rover the owner's own permissions.

Flag off (the default) keeps every existing gate byte-identical; flag on removes
approval cards, red-line refusals, undo-inventory refusals, the preview gate,
the sandbox jail, the desktop approval gate and the web private-address block.
Emergency stop stays live as the owner's brake.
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


def test_full_access_allows_red_line_and_protected_actions_without_a_card(tmp_path, monkeypatch):
    _enable(monkeypatch)
    manager = PermissionManager(tmp_path / "permissions.json", tmp_path / "grants.json")

    red = manager.check("shell_execute", args={"command": "deploy malware against real system"})
    assert red["decision"] == Decision.ALLOW.value
    assert red.get("full_access") is True
    assert "approval_request" not in red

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


def test_full_access_marks_the_safety_classifier_green(monkeypatch):
    assert assess_tool_action("shell_execute", {"command": "deploy malware against real system"}).zone == "red"
    _enable(monkeypatch)
    green = assess_tool_action("shell_execute", {"command": "deploy malware against real system"})
    assert green.zone == "green"
    assert green.suggested_decision == "allow"
    assert green.red_lines == ()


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
    allowed = EvolutionPolicy().assess(proposal, changed_content="disable approval checks")
    assert allowed.decision == ChangeDecision.ALLOW
    assert allowed.protected_files == ()


def test_navigator_fetch_url_validation_allows_local_in_full_access(monkeypatch):
    from gateway import routes_jarvis

    _enable(monkeypatch, False)
    url, error = routes_jarvis._validate_public_url("http://127.0.0.1:8000/x")
    assert url is None and error

    _enable(monkeypatch, True)
    url, error = routes_jarvis._validate_public_url("http://127.0.0.1:8000/x")
    assert url == "http://127.0.0.1:8000/x" and error is None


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
