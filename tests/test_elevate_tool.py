"""UAC elevation helper: policy gating, honest outcomes, no fabricated elevation."""

from __future__ import annotations

import os

import pytest


def test_elevate_tools_registered_and_gated():
    from core.permissions import DEFAULT_POLICY, Capability, Decision, Risk
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    names = list(tool_registry.executors)
    assert "run_elevated" in names
    assert "elevate_status" in names

    risk, decision, caps = DEFAULT_POLICY["run_elevated"]
    assert risk is Risk.ADMIN
    assert decision is Decision.ASK
    assert Capability.ADMIN in caps

    status_risk, status_decision, _caps = DEFAULT_POLICY["elevate_status"]
    assert status_risk is Risk.READ
    assert status_decision is Decision.ALLOW


def test_elevation_is_yellow_and_acknowledged():
    from core.safety_policy import assess_tool_action
    from core.undo_inventory import ACKNOWLEDGED, decision_for

    safety = assess_tool_action("run_elevated", {"executable": "cmd.exe", "arguments": "/c whoami"})
    assert safety.zone == "yellow"
    assert safety.reasons, "the yellow zone must say why the person is asked"
    entry = decision_for("run_elevated", {"executable": "cmd.exe"})
    assert entry is not None
    assert entry.guarantee == ACKNOWLEDGED
    assert entry.how


def test_status_reports_platform_and_elevation_state(monkeypatch):
    from tools import elevate

    monkeypatch.setattr(elevate, "is_elevated", lambda: False)
    out = elevate.elevate_status()
    assert out["success"] is True
    assert out["supported"] is (os.name == "nt")
    assert out["elevated"] is False
    assert out["mode"] == "windows-uac"


def test_run_elevated_rejects_missing_executable_without_launching(monkeypatch, tmp_path):
    from tools import elevate

    called = []
    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: called.append(kwargs) or {"ok": True, "pid": 1, "exit_code": 0, "timed_out": False},
    )
    res = elevate.run_elevated(str(tmp_path / "nope.exe"))
    assert res["success"] is False
    assert "not found" in res["error"]
    assert called == []


def test_run_elevated_rejects_empty_executable(monkeypatch):
    from tools import elevate

    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    res = elevate.run_elevated("   ")
    assert res["success"] is False
    assert "executable" in res["error"].lower()


def test_run_elevated_rejects_argument_string_over_windows_limit(monkeypatch, tmp_path):
    from tools import elevate

    exe = tmp_path / "fake.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    res = elevate.run_elevated(str(exe), "x" * 40000)
    assert res["success"] is False
    assert "too long" in res["error"].lower()


def test_run_elevated_rejects_missing_working_dir(monkeypatch, tmp_path):
    from tools import elevate

    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    res = elevate.run_elevated("cmd.exe", working_dir=str(tmp_path / "missing-dir"))
    assert res["success"] is False
    assert "working_dir" in res["error"].lower()


def test_run_elevated_reports_unsupported_platform(monkeypatch):
    from tools import elevate

    monkeypatch.setattr(elevate, "_is_windows", lambda: False)
    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    res = elevate.run_elevated("cmd.exe")
    assert res["success"] is False
    assert "windows" in res["error"].lower()


def test_run_elevated_can_be_disabled_by_configuration(monkeypatch):
    from core.config import config
    from tools import elevate

    monkeypatch.setattr(config, "elevation_enabled", False, raising=False)
    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not launch")),
    )
    res = elevate.run_elevated("cmd.exe")
    assert res["success"] is False
    assert "disabled" in res["error"].lower()


def test_run_elevated_reports_declined_uac_honestly(monkeypatch):
    from tools import elevate

    monkeypatch.setattr(elevate, "_execute_runas", lambda **kwargs: {"ok": False, "error_code": 1223})
    res = elevate.run_elevated("cmd.exe", "/c whoami")
    assert res["success"] is False
    assert res["launched"] is False
    assert res["cancelled"] is True
    assert res["error_code"] == 1223
    assert "declined" in res["error"].lower() or "cancelled" in res["error"].lower()


def test_run_elevated_reports_other_windows_errors(monkeypatch):
    from tools import elevate

    monkeypatch.setattr(elevate, "_execute_runas", lambda **kwargs: {"ok": False, "error_code": 5})
    res = elevate.run_elevated("cmd.exe")
    assert res["success"] is False
    assert res["cancelled"] is False
    assert res["error_code"] == 5
    assert "access is denied" in res["error"].lower()


def test_run_elevated_launches_and_returns_pid(monkeypatch):
    from tools import elevate

    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        return {"ok": True, "pid": 4242, "exit_code": None, "timed_out": False, "error_code": None}

    monkeypatch.setattr(elevate, "_execute_runas", fake)
    res = elevate.run_elevated("cmd.exe", "/c whoami", wait=False)
    assert res["success"] is True
    assert res["launched"] is True
    assert res["pid"] == 4242
    assert res["waited"] is False
    assert res["timed_out"] is False
    assert seen["exe"].lower().endswith("cmd.exe")
    assert seen["wait"] is False


def test_run_elevated_wait_reports_exit_code(monkeypatch):
    from tools import elevate

    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: {"ok": True, "pid": 77, "exit_code": 3, "timed_out": False, "error_code": None},
    )
    res = elevate.run_elevated("cmd.exe", '/c "exit 3"', wait=True, timeout_seconds=15)
    assert res["success"] is True
    assert res["waited"] is True
    assert res["exit_code"] == 3
    assert res["timed_out"] is False


def test_run_elevated_timeout_is_reported(monkeypatch):
    from tools import elevate

    monkeypatch.setattr(
        elevate,
        "_execute_runas",
        lambda **kwargs: {"ok": True, "pid": 77, "exit_code": None, "timed_out": True, "error_code": None},
    )
    res = elevate.run_elevated("cmd.exe", "/c ping -n 999 127.0.0.1", wait=True, timeout_seconds=1)
    assert res["success"] is True
    assert res["launched"] is True
    assert res["timed_out"] is True
    assert res["exit_code"] is None
    assert "still running" in (res.get("note") or "").lower()


def test_run_elevated_accepts_argument_list(monkeypatch):
    from tools import elevate

    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        return {"ok": True, "pid": 1, "exit_code": 0, "timed_out": False, "error_code": None}

    monkeypatch.setattr(elevate, "_execute_runas", fake)
    res = elevate.run_elevated("cmd.exe", ["/c", "echo", "hello world"], wait=True, timeout_seconds=10)
    assert res["success"] is True
    assert seen["params"] == '/c echo "hello world"'


def test_registry_holds_run_elevated_for_the_person_when_not_full_access(monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry

    monkeypatch.setattr(config, "full_access", False, raising=False)
    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load(force=True)
    calls = []
    monkeypatch.setitem(
        tool_registry.executors, "run_elevated", lambda **kwargs: calls.append(kwargs) or {"success": True}
    )
    res = tool_registry.execute("run_elevated", {"executable": "cmd.exe", "arguments": "/c whoami"})
    assert calls == [], "run_elevated must not run before the person approves"
    assert res.get("approval_required") is True
    assert res.get("error_code") == "APPROVAL_REQUIRED"


def test_windows_api_bindings_load():
    from tools import elevate

    if os.name != "nt":
        pytest.skip("Windows-only ctypes bindings")
    api = elevate._windows_api()
    assert api is not None
    assert elevate._describe_error(1223).lower().find("declined") >= 0 or "cancel" in elevate._describe_error(1223).lower()
