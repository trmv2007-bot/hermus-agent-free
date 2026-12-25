"""Safety gates: yellow ASK waits for its card, gate fails closed, denylist wins,
approval cards describe the action, scoped grants stay anchored, and web search
never fabricates results."""

from __future__ import annotations

import asyncio
import threading

import pytest

from core.approval import ApprovalGrant, ApprovalStore, _args_match_resources, _summarize, _suggest_resources, args_digest
from core.config import config
from core.permissions import permission_manager
from core.tool_registry import tool_registry


def test_yellow_ask_blocks_under_default_allow_and_approval_retry_runs_once(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ask_policy", "allow")
    # A folder whose name reads as private data -> yellow zone (line 3), while
    # still living inside the test's own temp directory.
    target = tmp_path / "downloads" / "old.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("keep me", encoding="utf-8")

    result = tool_registry.execute("delete_file", {"path": str(target)})
    assert result.get("error_code") == "APPROVAL_REQUIRED", result
    assert result.get("approval_required") is True
    assert target.exists(), "a yellow ASK must not run alongside its approval card"

    pending = [p for p in permission_manager.approvals.pending() if p.get("tool") == "delete_file"]
    assert len(pending) == 1
    request_id = pending[0]["id"]

    resolved = permission_manager.approval_resolve(request_id, "approve", ttl_minutes=30, max_uses=1)
    assert resolved["success"] is True and resolved["grant"]

    retried = permission_manager.approval_retry(request_id)
    assert retried["success"] is True, retried
    assert not target.exists()
    assert permission_manager.approvals.get_request(request_id).retry_state == "done"


def test_permission_check_exception_refuses_instead_of_running(monkeypatch):
    called: list[int] = []

    def boom(*args, **kwargs):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(permission_manager, "check", boom)
    tool_registry.executors["echo_probe"] = lambda **kwargs: (called.append(1), {"ok": True})[1]
    try:
        out = tool_registry.execute("echo_probe", {"x": 1})
    finally:
        tool_registry.executors.pop("echo_probe", None)
    assert out.get("error_code") == "PERMISSION_CHECK_FAILED"
    assert "disk gone" in out.get("error_message", "")
    assert called == [], "a gate that cannot answer must not let the tool run"


def test_denylist_wins_over_allowlist_and_per_tool_override():
    permission_manager.overrides = {
        "tools": {"web_search": "allow"},
        "agents": {"agent1": {"web_search": "allow"}},
        "allowlist": ["web_search"],
        "denylist": ["web_search"],
    }
    info = permission_manager.check("web_search", agent="agent1", args={"query": "x"})
    assert info["decision"] == "deny"


def test_secret_bearing_approval_is_retryable_and_summary_masks_the_secret(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    secret = "sk-supersecret123456"
    made = store.create_request(
        "shell_execute",
        {"command": f"curl -H 'x-api-key: {secret}' https://api.example.com/v1"},
        {"zone": "yellow", "red_lines": [3]},
    )
    req = made["request"]
    raw_args = {"command": f"curl -H 'x-api-key: {secret}' https://api.example.com/v1"}
    assert secret not in req["summary"]
    assert "<redacted>" in req["summary"]
    assert "https://api.example.com/v1" in req["summary"]
    assert req["args_digest"] == args_digest(raw_args)

    resolved = store.resolve_request(req["id"], "approve", grant_mode="once")
    assert resolved["success"] is True
    grant = ApprovalGrant.from_dict(resolved["grant"])
    assert grant.args_digest_redacted == args_digest(req["args_redacted"])
    safety = {"zone": "yellow", "red_lines": [3]}
    matched, why = grant.matches("shell_execute", req["args_redacted"], safety)
    assert matched, why
    matched, why = grant.matches("shell_execute", raw_args, safety)
    assert matched, why
    other = {"command": f"curl -H 'x-api-key: sk-different987' https://api.example.com/v1"}
    matched, _why = grant.matches("shell_execute", other, safety)
    assert not matched


@pytest.mark.parametrize(
    "tool,args,expected",
    [
        ("delete_file", {"path": "~/Downloads/old.txt"}, "Delete ~/Downloads/old.txt"),
        ("move_file", {"path": "a.txt", "destination": "b.txt"}, "Move a.txt to b.txt"),
        ("overwrite_file", {"path": "notes.md", "content": "hi"}, 'Write "hi" to notes.md'),
        ("http_request", {"method": "post", "url": "https://example.com/x"}, "POST https://example.com/x"),
        ("web_crawl", {"urls": "https://example.com"}, "Crawl https://example.com"),
        ("install_package", {"package": "requests"}, "Install requests"),
        ("sandbox_run", {"command": "pytest -q"}, "Run: pytest -q"),
        ("network_scan", {"target": "192.168.1.10"}, "Scan 192.168.1.10"),
    ],
)
def test_summaries_are_concrete_for_every_ask_tool(tool, args, expected):
    assert _summarize(tool, args) == expected


def test_resource_scope_is_anchored_and_never_suggests_ip_prefixes():
    assert _suggest_resources({"command": "ping 10.0.0.5"}) == []
    assert _suggest_resources({"path": "~/Downloads/old.txt"}) == ["~/Downloads", "~/"]
    assert _args_match_resources({"path": "~/Downloads/old.txt"}, ["~/Downloads"]) is True
    assert _args_match_resources({"path": "~/Downloads2/old.txt"}, ["~/Downloads"]) is False
    assert _args_match_resources({"path": "~/Downloads/old.txt"}, ["~/Documents"]) is False
    assert _args_match_resources({"command": "rm -rf ~/Documents/x"}, ["~/Downloads"]) is False
    assert _args_match_resources({"command": "echo version10.2"}, ["10."]) is False
    assert _args_match_resources({"command": "cat ~/Downloads/report.csv"}, ["~/Downloads"]) is True


def test_delegate_retry_defaults_to_dry_run(monkeypatch):
    from core.computer import approval_retry as retry_helper

    done = threading.Event()
    captured: dict = {}

    class _FakeDelegator:
        def plan(self, task):
            return {"task": task}

        def execute(self, plan, wait=True, timeout_per_unit=180.0, dry_run=False):
            captured["dry_run"] = dry_run
            done.set()
            return {"ok": True}

    monkeypatch.setattr("core.computer.MultiAgentDelegator", _FakeDelegator)
    out = retry_helper.start_approved_computer_task({"action": "delegate", "task": "tidy downloads"})
    assert out["ok"] is True and out["dry_run"] is True
    assert done.wait(5)
    assert captured["dry_run"] is True


def test_web_search_without_backend_raises_and_returns_no_placeholder(monkeypatch):
    from tools import web_search as ws

    monkeypatch.setattr(ws, "DDG_AVAILABLE", False)
    with pytest.raises(RuntimeError, match="not installed"):
        ws.web_search("anything at all")
    out = ws.execute("anything at all")
    assert out["success"] is False
    assert out["results"] == []
    assert out["error_code"] == "WEB_SEARCH_FAILED"


def test_web_search_failure_is_not_cached(monkeypatch):
    from tools import web_search as ws

    calls: list[int] = []

    class _BoomDdgs:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def text(self, *args, **kwargs):
            calls.append(1)
            raise RuntimeError("network down")

    monkeypatch.setattr(ws, "DDG_AVAILABLE", True)
    monkeypatch.setattr(ws, "DDGS", _BoomDdgs)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="web search failed"):
            ws.web_search("unique failure probe query 42", max_results=1)
    assert len(calls) == 2, "failures must not be cached"


def test_benchmark_guard_ignores_a_preview_flag_in_the_payload(monkeypatch):
    from core.computer import benchmark as bench
    from gateway import routes_computer as rc

    captured: dict = {}

    def fake_guard(tool, args):
        captured["guard"] = (tool, dict(args))
        return None

    class _Result:
        def to_dict(self):
            return {"ok": True, "dry_run": False}

    def fake_benchmark(**kwargs):
        captured["bench"] = dict(kwargs)
        return _Result()

    monkeypatch.setattr(rc, "require_local_pointer", lambda request: None)
    monkeypatch.setattr(rc, "_permission_guard", fake_guard)
    monkeypatch.setattr(bench, "run_benchmark", fake_benchmark)

    asyncio.run(
        rc.computer_benchmark_run(
            object(), {"dry_run": False, "preview": True, "plan_only": True, "max_tasks": 2, "max_difficulty": 1}
        )
    )
    tool, args = captured["guard"]
    assert tool == "computer_task"
    assert args["dry_run"] is False
    assert "preview" not in args and "plan_only" not in args
    assert captured["bench"]["dry_run"] is False
