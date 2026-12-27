"""Needs-you attention and approvals: real pending store, exact targets, live events."""

from __future__ import annotations

from pathlib import Path

from core.contracts import EventEnvelope
from core.events.bus import EventBus
from core.presence import PresenceManager
from core.presence_kernel import PresenceKernel
from core.run_events import RunBus
from core.world_model import WorldModel

ROOT = Path(__file__).resolve().parent.parent


class _Executive:
    def active_goals(self, *, limit=10):
        return []

    def recent_events(self, *, limit=10):
        return []


class _Awareness:
    def status(self, *, max_age_seconds=60.0):
        return {"fresh": True, "age_seconds": 1, "fact_count": 0, "event_count": 0}


def _kernel(tmp_path):
    return PresenceKernel(
        presence=PresenceManager(tmp_path / "presence.json"),
        executive=_Executive(),
        world=WorldModel(),
        awareness=_Awareness(),
        bus=EventBus(),
        runs=RunBus(),
    )


def _rows(kernel):
    return {row["id"]: row for row in kernel.attention()}


def test_attention_counts_only_live_approvals_and_targets_the_approvals_tab(tmp_path, monkeypatch):
    from core.permissions import permission_manager

    rows = [
        {"id": "req_live", "status": "pending", "expired": False, "tool": "shell_execute"},
        {"id": "req_old", "status": "pending", "expired": True, "tool": "shell_execute"},
        {"id": "req_done", "status": "approved", "expired": False, "tool": "shell_execute"},
    ]
    monkeypatch.setattr(permission_manager, "approval_pending", lambda include_resolved=False: rows)
    attention = _rows(_kernel(tmp_path))
    assert "approvals" in attention
    item = attention["approvals"]
    assert item["title"] == "1 approval request(s) waiting"
    assert item["target"] == "approvals"
    assert item["ids"] == ["req_live"]

    monkeypatch.setattr(permission_manager, "approval_pending", lambda include_resolved=False: rows[1:])
    assert "approvals" not in _rows(_kernel(tmp_path))


def test_attention_carries_compact_approval_requests_for_inline_resolve(tmp_path, monkeypatch):
    from core.permissions import permission_manager

    rows = [
        {"id": "req_1", "status": "pending", "expired": False, "tool": "shell_execute",
         "title": "Run shell command", "summary": "rm -rf build"},
        {"id": "req_2", "status": "pending", "expired": False, "tool": "browser_open",
         "title": "Open site", "summary": "example.com", "args": {"secret": "never-sent"}},
        {"id": "req_old", "status": "pending", "expired": True, "tool": "shell_execute",
         "title": "Old", "summary": "expired"},
    ]
    monkeypatch.setattr(permission_manager, "approval_pending", lambda include_resolved=False: rows)
    item = _rows(_kernel(tmp_path))["approvals"]
    reqs = item["requests"]
    assert [r["id"] for r in reqs] == ["req_1", "req_2"]
    assert reqs[0] == {
        "id": "req_1",
        "title": "Run shell command",
        "tool": "shell_execute",
        "summary": "rm -rf build",
    }
    assert reqs[1]["summary"] == "example.com"
    # Only the compact keys travel on the kernel payload; raw args stay in the store.
    assert all(set(r) == {"id", "title", "tool", "summary"} for r in reqs)
    assert "never-sent" not in str(item)


def test_attention_caps_inline_approval_requests_at_twenty(tmp_path, monkeypatch):
    from core.permissions import permission_manager

    rows = [
        {"id": f"req_{i}", "status": "pending", "expired": False, "tool": "shell_execute",
         "title": f"Ask {i}", "summary": "run"}
        for i in range(25)
    ]
    monkeypatch.setattr(permission_manager, "approval_pending", lambda include_resolved=False: rows)
    item = _rows(_kernel(tmp_path))["approvals"]
    assert item["title"] == "25 approval request(s) waiting"
    assert len(item["ids"]) == 20
    assert len(item["requests"]) == 20
    assert item["requests"][0]["id"] == "req_0"
    assert item["requests"][-1]["id"] == "req_19"


def test_attention_targets_safety_and_goals(tmp_path, monkeypatch):
    from core import presence as presence_mod
    from core.emergency_stop import get_emergency_stop
    from core.permissions import permission_manager

    monkeypatch.setattr(permission_manager, "approval_pending", lambda include_resolved=False: [])
    monkeypatch.setattr(get_emergency_stop(), "active", lambda: True)

    kernel = _kernel(tmp_path)
    monkeypatch.setattr(kernel.presence, "check_ins_due", lambda user_id="default": [{"title": "ship it"}])
    attention = _rows(kernel)
    assert attention["emergency-stop"]["target"] == "safety"
    assert attention["goal-checkin"]["target"] == "missions"
    assert presence_mod is not None


def test_approval_events_reach_the_dashboard_bus(tmp_path):
    from core.approval import ApprovalStore
    from core.dashboard_events import dashboard_event_bus

    seen = []
    unsubscribe = dashboard_event_bus.subscribe(seen.append)
    try:
        store = ApprovalStore(tmp_path / "approval_grants.json")
        store._publish(
            "permission.approval.requested",
            {"id": "req_1", "request": {"tool": "shell_execute"}},
            status="pending",
        )
    finally:
        unsubscribe()
    matching = [e for e in seen if e.get("type") == "permission.approval.requested"]
    assert matching, "approval events must be mirrored onto the dashboard bus"
    assert matching[0]["data"]["id"] == "req_1"
    assert matching[0]["data"]["status"] == "pending"
    assert matching[0]["data"]["tool"] == "shell_execute"


def test_permissions_console_section_reads_the_real_manager_api(monkeypatch):
    from core import console
    from core.permissions import permission_manager

    rows = [
        {"id": "a", "status": "pending", "expired": False},
        {"id": "b", "status": "pending", "expired": True},
    ]
    monkeypatch.setattr(permission_manager, "approval_pending", lambda include_resolved=False: rows)
    monkeypatch.setattr(permission_manager, "recent", lambda limit=20: [{"tool": "shell_execute"}])
    out = console._p_permissions()
    assert [p["id"] for p in out["pending"]] == ["a"]
    assert out["log"] == [{"tool": "shell_execute"}]


def test_needs_you_buttons_jump_to_the_right_tab_and_keep_real_alerts():
    nexus = (ROOT / "gateway" / "static" / "nexus.js").read_text(encoding="utf-8")
    html = (ROOT / "gateway" / "control.html").read_text(encoding="utf-8")
    css = (ROOT / "gateway" / "static" / "rover.css").read_text(encoding="utf-8")
    assert "function attentionAction(item)" in nexus
    assert "target:'approvals'" in nexus and "label:'Review'" in nexus
    assert "data-goto=\"'+esc(act.target)+'\"" in nexus
    assert "canDismiss=source!=='permissions' && source!=='safety'" in nexus
    assert "item.ids.join(',')" in nexus
    assert "aria-live=\"polite\"" in html
    assert "list-style: none" in css
