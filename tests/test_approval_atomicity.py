"""Approval grants and retries are atomic: one use, one execution.

Two threads used to read the same grants/requests file, both see a one-use
grant unused (or a retry unclaimed) and both act on it. These tests pin the
single-use and single-retry guarantees under real thread races.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from core.agent import RoverAgent
from core.approval import ApprovalStore
from core.permissions import PermissionManager

SAFETY = {"zone": "yellow", "red_lines": []}
ARGS = {"task": "open notepad"}


def _approved_request(store: ApprovalStore, max_uses: int = 1) -> str:
    created = store.create_request("computer_task", ARGS, SAFETY)
    assert created["success"] is True
    request_id = created["request"]["id"]
    resolved = store.resolve_request(request_id, "approve", ttl_minutes=30, max_uses=max_uses)
    assert resolved["success"] is True and resolved["grant"]
    return request_id


def _race(count: int, fn) -> list:
    barrier = threading.Barrier(count)
    out: list = [None] * count

    def run(index: int) -> None:
        barrier.wait()
        out[index] = fn()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return out


def test_a_one_use_grant_is_spent_by_exactly_one_of_many_racing_checks(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    _approved_request(store, max_uses=1)
    results = _race(12, lambda: store.allowed("computer_task", dict(ARGS), dict(SAFETY), consume=True))
    winners = [r for r in results if r]
    assert len(winners) == 1, f"a one-use grant matched {len(winners)} calls"
    grants = store.list(include_inactive=True)
    assert len(grants) == 1 and grants[0]["uses"] == 1
    assert store.allowed("computer_task", dict(ARGS), dict(SAFETY), consume=True) is None


def test_two_stores_over_the_same_files_share_the_same_race_guard(tmp_path):
    path = tmp_path / "approval_grants.json"
    first = ApprovalStore(path)
    second = ApprovalStore(path)
    _approved_request(first, max_uses=1)
    calls = [first, second] * 5
    barrier = threading.Barrier(10)
    winners: list = []
    lock = threading.Lock()

    def check(store):
        barrier.wait()
        got = store.allowed("computer_task", dict(ARGS), dict(SAFETY), consume=True)
        if got:
            with lock:
                winners.append(got)

    threads = [threading.Thread(target=check, args=(calls[i],)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(winners) == 1, "two store instances over one file must not both spend the grant"
    assert first.list(include_inactive=True)[0]["uses"] == 1


def test_claim_retry_has_exactly_one_winner(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    request_id = _approved_request(store)
    claims = _race(10, lambda: store.claim_retry(request_id))
    winners = [c for c in claims if c.get("claimed")]
    assert len(winners) == 1, "two callers claimed the same approved retry"
    others = [c for c in claims if not c.get("claimed")]
    assert others and all(c.get("error") == "this approval is already retrying" for c in others)
    assert store.get_request(request_id).retry_state == "running"


def test_concurrent_approval_retry_calls_execute_the_action_once(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    request_id = _approved_request(store)

    class _Manager:
        approvals = store

        def __init__(self) -> None:
            self.calls = 0
            self.lock = threading.Lock()

        def _retry_computer_task(self, req):
            with self.lock:
                self.calls += 1
            time.sleep(0.05)
            return {"ok": True, "started": True}

    manager = _Manager()
    results = _race(8, lambda: PermissionManager.approval_retry(manager, request_id))
    assert manager.calls == 1, f"the approved action ran {manager.calls} times"
    assert sum(1 for r in results if r.get("success")) == 1
    assert store.get_request(request_id).retry_state == "done"
    again = PermissionManager.approval_retry(manager, request_id)
    assert again["already_retried"] is True and again["success"] is True
    assert manager.calls == 1


def _bare_agent(executed: list):
    agent = RoverAgent.__new__(RoverAgent)
    agent._execute_tool = lambda name, args: executed.append((name, dict(args))) or {"ok": True}
    return agent


def test_an_approved_retry_that_already_ran_is_never_executed_again():
    executed: list = []
    agent = _bare_agent(executed)
    ran = {"state": "approved", "request": {"id": "a", "retry_state": "done"}, "retry": None}
    result = agent._approved_tool_result(ran, "run_shell", {"command": "echo hi"})
    assert executed == [], "the loop must not run a call the resolve endpoint already retried"
    assert result["already_ran"] is True and result["error_code"] == "APPROVED_RESULT_UNAVAILABLE"

    failed = {
        "state": "approved",
        "request": {"id": "a", "retry_state": "error", "retry_error": "access denied"},
        "retry": None,
    }
    result = agent._approved_tool_result(failed, "run_shell", {"command": "echo hi"})
    assert executed == [] and "access denied" in result["error"]
    assert result["error_code"] == "APPROVED_RETRY_FAILED"


def test_cli_approval_without_any_retry_still_runs_the_exact_call_once():
    executed: list = []
    agent = _bare_agent(executed)
    cli = {"state": "approved", "request": {"id": "a", "retry_state": "none"}, "retry": None}
    result = agent._approved_tool_result(cli, "run_shell", {"command": "echo hi"})
    assert executed == [("run_shell", {"command": "echo hi"})]
    assert result == {"ok": True}


def test_direct_approval_path_claims_atomically_and_runs_once_under_a_race(tmp_path, monkeypatch):
    from core import permissions as permissions_mod

    store = ApprovalStore(tmp_path / "approval_grants.json")
    request_id = _approved_request(store, max_uses=5)
    executed: list = []
    lock = threading.Lock()

    def execute(name, args):
        with lock:
            executed.append((name, dict(args)))
        time.sleep(0.05)
        return {"ok": True, "ran": name}

    agent = RoverAgent.__new__(RoverAgent)
    agent._execute_tool = execute
    monkeypatch.setattr(permissions_mod, "permission_manager", SimpleNamespace(approvals=store))
    outcome = {"state": "approved", "request": {"id": request_id, "retry_state": "none"}, "retry": None}
    results = _race(8, lambda: agent._approved_tool_result(outcome, "run_shell", {"command": "echo hi"}))
    assert len(executed) == 1, f"the approved action ran {len(executed)} times"
    assert sum(1 for r in results if isinstance(r, dict) and r.get("ok") is True) == 1
    others = [r for r in results if not (isinstance(r, dict) and r.get("ok") is True)]
    assert others and all(isinstance(r, dict) and r.get("already_ran") is True for r in others)
    assert store.get_request(request_id).retry_state == "done"

    # A later retry (CLI or button) must not run it again even though the
    # multi-use grant still has uses left.
    class _Manager:
        approvals = store

        def __init__(self):
            self.calls = 0

        def _retry_computer_task(self, req):
            self.calls += 1
            return {"ok": True}

    manager = _Manager()
    again = PermissionManager.approval_retry(manager, request_id)
    assert manager.calls == 0, "the recorded retry outcome must stop a second execution"
    assert again["already_retried"] is True
    assert len(executed) == 1
    assert store.get_request(request_id).retry_state == "done"


def test_direct_approval_path_records_a_failed_execution(tmp_path, monkeypatch):
    from core import permissions as permissions_mod

    store = ApprovalStore(tmp_path / "approval_grants.json")
    request_id = _approved_request(store, max_uses=3)
    agent = RoverAgent.__new__(RoverAgent)
    agent._execute_tool = lambda name, args: {"success": False, "error": "disk is full"}
    monkeypatch.setattr(permissions_mod, "permission_manager", SimpleNamespace(approvals=store))
    outcome = {"state": "approved", "request": {"id": request_id, "retry_state": "none"}, "retry": None}
    result = agent._approved_tool_result(outcome, "run_shell", {"command": "x"})
    assert result == {"success": False, "error": "disk is full"}
    req = store.get_request(request_id)
    assert req.retry_state == "error" and "disk is full" in req.retry_error
    second = agent._approved_tool_result(outcome, "run_shell", {"command": "x"})
    assert second.get("already_ran") is True and second.get("error_code") == "APPROVED_RETRY_FAILED"


def test_direct_approval_path_with_a_live_store_but_unknown_request_stays_legacy(tmp_path, monkeypatch):
    from core import permissions as permissions_mod

    store = ApprovalStore(tmp_path / "approval_grants.json")
    executed: list = []
    agent = _bare_agent(executed)
    monkeypatch.setattr(permissions_mod, "permission_manager", SimpleNamespace(approvals=store))
    cli = {"state": "approved", "request": {"id": "not-in-store", "retry_state": "none"}, "retry": None}
    result = agent._approved_tool_result(cli, "run_shell", {"command": "echo hi"})
    assert executed == [("run_shell", {"command": "echo hi"})]
    assert result == {"ok": True}


def test_a_stored_retry_result_is_returned_without_re_running():
    executed: list = []
    agent = _bare_agent(executed)
    outcome = {
        "state": "approved",
        "request": {"id": "a", "retry_state": "done"},
        "retry": {"ok": True, "output": {"success": True, "n": 1}},
    }
    assert agent._approved_tool_result(outcome, "run_shell", {}) == {"success": True, "n": 1}
    assert executed == []


def test_a_malformed_claim_result_fails_closed_instead_of_running_unclaimed(monkeypatch):
    from core import permissions as permissions_mod

    for bogus in (None, "oops", 0, True, []):
        executed: list = []
        agent = _bare_agent(executed)

        class _Store:
            def claim_retry(self, request_id):
                return bogus

        monkeypatch.setattr(permissions_mod, "permission_manager", SimpleNamespace(approvals=_Store()))
        outcome = {"state": "approved", "request": {"id": "req-1", "retry_state": "none"}, "retry": None}
        result = agent._approved_tool_result(outcome, "run_shell", {"command": "echo hi"})
        assert executed == [], f"a {type(bogus).__name__} claim result must not fall through to execution"
        assert result["error_code"] == "APPROVED_CLAIM_FAILED", result
        assert result["approved"] is True

    # The legacy fall-through is only for a store that says the request is unknown.
    executed = []
    agent = _bare_agent(executed)

    class _UnknownStore:
        def claim_retry(self, request_id):
            return {"claimed": False, "already_retried": False, "error": "approval request not found", "request": None}

    monkeypatch.setattr(permissions_mod, "permission_manager", SimpleNamespace(approvals=_UnknownStore()))
    outcome = {"state": "approved", "request": {"id": "req-2", "retry_state": "none"}, "retry": None}
    result = agent._approved_tool_result(outcome, "run_shell", {"command": "echo hi"})
    assert executed == [("run_shell", {"command": "echo hi"})] and result == {"ok": True}
