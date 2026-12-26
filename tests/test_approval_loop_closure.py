"""Closing the approval loop: route-level computer_task retry, honest expiry, bulk scoping.

Roadmap item 2 (rover-info/06-priorities.md):

* an approved ``computer_task`` card used to retry through the ToolGateway, which
  only knew the permission-guard name and answered TOOL_NOT_FOUND / "check
  DISCOVER_MODULES"; the retry now starts the same work the matching computer
  route would and consumes the one-use grant;
* pending approvals now say when they expire and expired ones stop claiming to
  be waiting (approve is refused, a fresh request is created instead of
  deduping onto a dead card, bundles report how many requests still wait);
* the bundle bulk buttons only target bundles with requests still waiting and
  are disabled when nothing is actionable.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from datetime import datetime, timedelta, timezone

import pytest
from test_human_round4 import ROOM_JS, run_node

from core.approval import ApprovalStore, is_expired, request_expiry
from core.computer import approval_retry as retry_helper
from core.config import config
from core.permissions import permission_manager
from gateway.routes_computer import _permission_guard
from gateway.routes_subsystems import permissions_pending


def _age_request(store: ApprovalStore, request_id: str, hours: float = 25.0) -> None:
    """Rewrite one request's created_at so it falls outside the TTL."""
    data = json.loads(store.requests_path.read_text(encoding="utf-8"))
    old = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    for item in data["requests"]:
        if item["id"] == request_id:
            item["created_at"] = old
    store.requests_path.write_text(json.dumps(data), encoding="utf-8")


class _FakeAgent:
    def __init__(self, events: dict):
        self.events = events

    def run(self, task, task_id=None, dry_run=True, **kwargs):
        self.events.setdefault("calls", []).append(("run", task, task_id, dry_run))
        self.events["started"].set()
        return {"ok": True}

    def resume(self, task_id, dry_run=True, **kwargs):
        self.events.setdefault("calls", []).append(("resume", task_id, dry_run))
        self.events["started"].set()
        return {"ok": True}


# ---------------------------------------------------------------------------
# Dry-run probes never leave a pending approval card or burn a grant
# ---------------------------------------------------------------------------
def test_dry_run_guard_previews_without_creating_a_card():
    assert _permission_guard("computer_task", {"task": "open notepad", "dry_run": True}) is None
    assert permission_manager.approvals.pending() == []
    info = permission_manager.check("computer_task", args={"task": "open notepad", "dry_run": True}, preview=True)
    assert info["decision"] == "ask"
    assert "approval_request" not in info
    assert permission_manager.approvals.pending() == []


def test_dry_run_preview_does_not_consume_an_approval_grant(monkeypatch):
    events = {"started": threading.Event()}
    monkeypatch.setattr("core.computer.ComputerAgent", lambda: _FakeAgent(events))

    info = permission_manager.check("computer_task", args={"task": "open notepad", "dry_run": False})
    request = info["approval_request"]
    resolved = permission_manager.approval_resolve(request["id"], "approve", ttl_minutes=30, max_uses=1)
    assert resolved["success"] is True and resolved["grant"]

    assert _permission_guard("computer_task", {"task": "open notepad", "dry_run": True}) is None
    grants = permission_manager.approvals.list()
    assert len(grants) == 1 and grants[0]["uses"] == 0, "a preview must not spend the person's grant"
    assert "calls" not in events

    retried = permission_manager.approval_retry(request["id"])
    assert retried["success"] is True
    assert events["started"].wait(5)
    assert events["calls"] == [("run", "open notepad", retried["result"]["task_id"], False)]


# ---------------------------------------------------------------------------
# Approved computer_task retries start real work once
# ---------------------------------------------------------------------------
def test_approved_computer_task_retry_starts_run_once_and_consumes_grant(monkeypatch):
    events = {"started": threading.Event()}
    monkeypatch.setattr("core.computer.ComputerAgent", lambda: _FakeAgent(events))

    args = {"task": "open notepad and type hello", "task_id": None, "dry_run": False}
    info = permission_manager.check("computer_task", args=args)
    assert info["decision"] == "ask"
    request = info["approval_request"]
    assert request["tool"] == "computer_task"
    resolved = permission_manager.approval_resolve(request["id"], "approve", ttl_minutes=30, max_uses=1)
    assert resolved["success"] is True

    retried = permission_manager.approval_retry(request["id"])
    assert retried["success"] is True, retried
    payload = retried["result"]
    assert payload["started"] is True
    assert payload["action"] == "run"
    assert payload["task_id"]
    assert events["started"].wait(5)
    assert events["calls"] == [("run", "open notepad and type hello", payload["task_id"], False)]
    assert retried["request"]["retry_state"] == "done"
    assert permission_manager.approvals.get_request(request["id"]).retry_state == "done"
    # Single-use grant consumed; nothing left active.
    assert permission_manager.approvals.list() == []

    # One approval authorizes one retry: a second click must not start it again.
    again = permission_manager.approval_retry(request["id"])
    assert again["already_retried"] is True
    assert again["success"] is True
    assert len(events["calls"]) == 1
    assert again["request"]["retry_state"] == "done"


def test_approved_computer_task_retry_without_grant_is_refused(monkeypatch):
    events = {"started": threading.Event()}
    monkeypatch.setattr("core.computer.ComputerAgent", lambda: _FakeAgent(events))

    info = permission_manager.check(
        "computer_task", args={"task": "open notepad and type hello", "task_id": None, "dry_run": False}
    )
    request = info["approval_request"]
    resolved = permission_manager.approval_resolve(request["id"], "approve", ttl_minutes=30, max_uses=1)
    assert resolved["success"] is True
    permission_manager.approvals.revoke(resolved["grant"]["id"])

    retried = permission_manager.approval_retry(request["id"])
    assert retried["success"] is False
    assert retried["result"]["error_code"] == "APPROVAL_REQUIRED"
    assert "calls" not in events
    assert retried["request"]["retry_state"] == "error"


def test_approved_computer_task_resume_retry_calls_resume(monkeypatch):
    events = {"started": threading.Event()}
    monkeypatch.setattr("core.computer.ComputerAgent", lambda: _FakeAgent(events))

    class _FakeStore:
        def load(self, task_id):
            return {"id": task_id, "goal": "resume me"} if task_id == "task_123" else None

    monkeypatch.setattr("core.computer.TaskStore", _FakeStore)

    args = {"action": "resume", "task": "resume task", "task_id": "task_123", "dry_run": False}
    info = permission_manager.check("computer_task", args=args)
    request = info["approval_request"]
    assert permission_manager.approval_resolve(request["id"], "approve", ttl_minutes=30, max_uses=1)["success"] is True

    retried = permission_manager.approval_retry(request["id"])
    assert retried["success"] is True, retried
    assert retried["result"]["action"] == "resume"
    assert events["started"].wait(5)
    assert events["calls"] == [("resume", "task_123", False)]

    missing = retry_helper.start_approved_computer_task({"action": "resume", "task_id": "nope"})
    assert missing["ok"] is False and missing["error_code"] == "TASK_NOT_FOUND"


def test_delegate_and_benchmark_retry_branches(monkeypatch):
    delegated = {}
    done = threading.Event()

    class _FakeDelegator:
        def plan(self, task):
            return {"task": task}

        def execute(self, plan, wait=True, timeout_per_unit=180.0, dry_run=False):
            delegated.update({"plan": plan, "wait": wait, "timeout": timeout_per_unit, "dry_run": dry_run})
            done.set()
            return {"ok": True}

    monkeypatch.setattr("core.computer.MultiAgentDelegator", _FakeDelegator)
    out = retry_helper.start_approved_computer_task({"action": "delegate", "task": "tidy downloads", "dry_run": True})
    assert out["ok"] is True and out["action"] == "delegate" and out["started"] is True
    assert done.wait(5)
    assert delegated["plan"] == {"task": "tidy downloads"}
    assert delegated["dry_run"] is True and delegated["wait"] is True

    benched = {}
    bench_done = threading.Event()

    def _fake_benchmark(**kwargs):
        benched.update(kwargs)
        bench_done.set()

    monkeypatch.setattr("core.computer.benchmark.run_benchmark", _fake_benchmark)
    out = retry_helper.start_approved_computer_task(
        {"action": "benchmark", "task": "computer benchmark", "dry_run": True, "max_tasks": 2, "max_difficulty": 2}
    )
    assert out["ok"] is True and out["action"] == "benchmark"
    assert bench_done.wait(5)
    assert benched["dry_run"] is True
    assert benched["max_tasks"] == 2 and benched["max_difficulty"] == 2

    assert retry_helper.start_approved_computer_task({"action": "run", "task": ""})["error_code"] == "INVALID_ARGS"
    assert retry_helper.start_approved_computer_task({"action": "resume"})["error_code"] == "INVALID_ARGS"
    assert retry_helper.start_approved_computer_task({"action": "dance"})["error_code"] == "UNKNOWN_ACTION"


# ---------------------------------------------------------------------------
# Unknown / unregistered tools get a plain answer, not gateway jargon
# ---------------------------------------------------------------------------
def test_unknown_tool_retry_says_nothing_ran_without_discover_modules_jargon():
    store = permission_manager.approvals
    created = store.create_request("totally_unknown_tool_xyz", {"a": 1}, {"zone": "yellow", "red_lines": []})
    request = created["request"]
    assert permission_manager.approval_resolve(request["id"], "approve", ttl_minutes=30, max_uses=1)["success"]

    retried = permission_manager.approval_retry(request["id"])
    assert retried["success"] is False
    payload = retried["result"]
    assert payload["error_code"] == "TOOL_NOT_FOUND"
    assert "DISCOVER_MODULES" not in payload["error_message"]
    assert "nothing was executed" in payload["error_message"]
    assert retried["request"]["retry_state"] == "error"


# ---------------------------------------------------------------------------
# Expiry is visible and honest
# ---------------------------------------------------------------------------
def test_expired_request_is_annotated_and_cannot_be_approved(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    request = store.create_request(
        "computer_task", {"task": "old work", "dry_run": False}, {"zone": "yellow", "red_lines": []}
    )["request"]
    _age_request(store, request["id"], hours=25)

    pending = store.pending()
    assert len(pending) == 1
    row = pending[0]
    assert row["expired"] is True
    assert row["expires_at"]
    assert row["expires_in_seconds"] == 0

    refused = store.resolve_request(request["id"], "approve", ttl_minutes=30)
    assert refused["success"] is False
    assert refused["expired"] is True
    assert "expired" in refused["error"] and "nothing was approved" in refused["error"]
    assert store.list() == [], "an expired request must not mint a grant"
    assert store.pending()[0]["status"] == "pending", "refusing an approve leaves the card for the person to dismiss"

    dismissed = store.resolve_request(request["id"], "deny")
    assert dismissed["success"] is True
    assert dismissed["request"]["status"] == "denied"
    assert store.pending() == []


def test_fresh_request_is_not_expired_and_expiry_uses_ttl(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    request = store.create_request(
        "computer_task", {"task": "fresh work", "dry_run": False}, {"zone": "yellow", "red_lines": []}
    )["request"]
    row = store.pending()[0]
    assert row["expired"] is False
    assert row["expires_in_seconds"] > 0
    assert is_expired(request) is False

    created = datetime.now(timezone.utc).isoformat()
    short = request_expiry({"created_at": created, "status": "pending"}, ttl_minutes=1)
    assert short["expired"] is False and 0 < short["expires_in_seconds"] <= 60
    assert config.approval_request_ttl_minutes == 1440
    assert type(config).model_fields["approval_request_ttl_minutes"].validation_alias == (
        "ROVER_APPROVAL_REQUEST_TTL_MINUTES"
    )


def test_new_request_after_expiry_is_not_deduped_onto_the_dead_card(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    args = {"task": "repeatable work", "dry_run": False}
    safety = {"zone": "yellow", "red_lines": []}
    first = store.create_request("computer_task", args, safety)
    assert first["deduped"] is False

    same = store.create_request("computer_task", args, safety)
    assert same["deduped"] is True and same["request"]["id"] == first["request"]["id"]

    _age_request(store, first["request"]["id"], hours=25)
    fresh = store.create_request("computer_task", args, safety)
    assert fresh["deduped"] is False
    assert fresh["request"]["id"] != first["request"]["id"]
    assert fresh["request"]["expired"] is False


def test_bundles_report_waiting_and_expired_counts(tmp_path):
    store = ApprovalStore(tmp_path / "approval_grants.json")
    fresh = store.create_request("computer_task", {"task": "fresh", "dry_run": False}, {"zone": "yellow", "red_lines": []})["request"]
    stale = store.create_request("computer_task", {"task": "stale", "dry_run": False}, {"zone": "yellow", "red_lines": []})["request"]
    _age_request(store, stale["id"], hours=25)

    bundle = store.create_bundle("mixed", [fresh["id"], stale["id"]])["bundle"]
    row = store.bundles()[0]
    assert row["id"] == bundle["id"]
    assert row["pending_count"] == 1
    assert row["expired_count"] == 1
    assert row["expired"] is False

    # A bundle where everything expired is shown as expired and approving it
    # mints nothing and no longer pretends to be waiting.
    stale2 = store.create_request("computer_task", {"task": "stale two", "dry_run": False}, {"zone": "yellow", "red_lines": []})["request"]
    _age_request(store, stale2["id"], hours=25)
    dead_bundle = store.create_bundle("dead", [stale2["id"]])["bundle"]
    dead_row = next(b for b in store.bundles() if b["id"] == dead_bundle["id"])
    assert dead_row["pending_count"] == 0 and dead_row["expired_count"] == 1 and dead_row["expired"] is True

    refused = store.resolve_bundle(dead_bundle["id"], "approve", ttl_minutes=30, max_uses=1)
    assert refused["success"] is False
    assert refused["bundle"]["status"] == "expired"
    assert store.list() == []
    assert dead_bundle["id"] not in [b["id"] for b in store.bundles()]


def test_pending_route_counts_active_and_expired_separately():
    store = permission_manager.approvals
    fresh = store.create_request("computer_task", {"task": "live one", "dry_run": False}, {"zone": "yellow", "red_lines": []})["request"]
    stale = store.create_request("computer_task", {"task": "old one", "dry_run": False}, {"zone": "yellow", "red_lines": []})["request"]
    _age_request(store, stale["id"], hours=25)

    payload = asyncio.run(permissions_pending(include_resolved=False))
    assert payload["count"] == 1
    assert payload["expired_count"] == 1
    rows = {p["id"]: p for p in payload["pending"]}
    assert rows[fresh["id"]]["expired"] is False
    assert rows[fresh["id"]]["expires_at"]
    assert rows[stale["id"]]["expired"] is True
    assert rows[stale["id"]]["expires_in_seconds"] == 0


# ---------------------------------------------------------------------------
# Control-room UI: expiry labels, no approve on expired, scoped bulk buttons
# ---------------------------------------------------------------------------
def test_control_room_marks_expired_approvals_and_scopes_bundle_bulk_actions():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    out = run_node(
        [ROOM_JS],
        r"""
      const now = Date.now();
      const live = {
        id: 'approval_live', tool: 'computer_task', safety: { red_lines: [2] },
        suggested_resources: ['keyboard'], suggested_purpose: 'open notepad',
        created_at: new Date(now - 60000).toISOString(), status: 'pending',
        expires_at: new Date(now + 2 * 3600 * 1000).toISOString(), expired: false, expires_in_seconds: 7200,
      };
      const dead = {
        id: 'approval_old', tool: 'computer_task', safety: { red_lines: [] },
        suggested_resources: [], suggested_purpose: 'old task',
        created_at: new Date(now - 25 * 3600 * 1000).toISOString(), status: 'pending',
        expires_at: new Date(now - 3600 * 1000).toISOString(), expired: true, expires_in_seconds: 0,
      };
      const bundles = [
        { id: 'bundle_live', mission_id: 'm1', title: 'live bundle', request_ids: ['approval_live', 'approval_old'], pending_count: 1, expired_count: 1, expired: false },
        { id: 'bundle_dead', mission_id: 'm1', title: 'dead bundle', request_ids: ['approval_old'], pending_count: 0, expired_count: 1, expired: true },
      ];
      const posts = [];
      let resolveMode = 'expired';
      global.fetch = async (url, opts) => {
        const u = String(url);
        let payload = {};
        if (u === '/red-lines/policy') payload = { rules: [] };
        else if (u === '/permissions/bundles') payload = { bundles };
        else if (u === '/permissions/pending') payload = { pending: [live, dead], count: 1, expired_count: 1 };
        else if (u === '/permissions/approvals') payload = { approvals: [] };
        else if (u === '/capabilities/ledger') payload = { markdown: '' };
        else if (u === '/capabilities/registry') payload = { capabilities: [] };
        else if (u === '/api/v1/undo?limit=25') payload = { entries: [], undoable: 0 };
        else if (u === '/permissions/pending/resolve' && opts && opts.method === 'POST') {
          posts.push(JSON.parse(opts.body));
          payload = resolveMode === 'expired'
            ? { success: false, expired: true, id: 'approval_old', error: 'approval request expired; nothing was approved - create a fresh request if it is still needed' }
            : { success: true, grant: { id: 'grant_1' }, retry: { success: false, result: { ok: false, error_code: 'APPROVAL_REQUIRED', error_message: 'still blocked' } } };
        }
        const txt = JSON.stringify(payload);
        return { ok: true, status: 200, headers: { get() { return null; } }, text: async () => txt, json: async () => JSON.parse(txt) };
      };

      await refreshSafety();
      const pendingBody = document.querySelector('#pendingApprovals tbody').innerHTML;
      const feed = document.querySelector('#approvals').innerHTML;
      const pill = document.querySelector('#pendingCount').textContent;
      const bundlesBody = document.querySelector('#approvalBundles tbody').innerHTML;
      const bulk = document.querySelector('#bundleApproveAll');
      const bulkTitle = bulk.title;
      const bulkDisabled = bulk.disabled;
      const bulkWired = typeof bulk.onclick;

      // Only bundles with requests still waiting are bulk-actionable.
      wireBundleBulkButtons([bundles[1]]);
      const deadOnlyDisabled = document.querySelector('#bundleApproveAll').disabled === true
        && document.querySelector('#bundleDenyAll').disabled === true
        && document.querySelector('#bundleApproveAll').onclick == null;
      wireBundleBulkButtons([]);
      await resolveBundlesBulk('approve');
      const postsAfterEmptyBulk = posts.length;

      // An expired approve refused by the gateway shows the real reason.
      resolveMode = 'expired';
      resolvePending('approval_old', 'approve');
      await new Promise((r) => setTimeout(r, 80));
      const grantOutExpired = document.querySelector('#grantOut').innerHTML;

      // A retry that ran but failed shows its error instead of a bare "false".
      resolveMode = 'retry';
      resolvePending('approval_live', 'approve');
      await new Promise((r) => setTimeout(r, 80));
      const grantOutRetry = document.querySelector('#grantOut').innerHTML;

      return JSON.stringify({
        hasExpiresIn: pendingBody.includes('expires in 2h'),
        hasExpiredLabel: pendingBody.includes('expired'),
        liveApprove: pendingBody.includes('data-pending-act="approve" data-pending-id="approval_live"'),
        deadApprove: pendingBody.includes('data-pending-act="approve" data-pending-id="approval_old"'),
        deadDismiss: pendingBody.includes('data-pending-act="deny" data-pending-id="approval_old"') && pendingBody.includes('>dismiss<'),
        feedWaiting: feed.includes('1 pending approval waiting for your yes'),
        feedExpired: feed.includes('1 expired approval - no longer waiting'),
        pill,
        bundleWaitingLabel: bundlesBody.includes('1 still waiting'),
        bundleExpiredLabel: bundlesBody.includes('— expired'),
        liveBundleEnabled: bundlesBody.includes('data-bundle-id="bundle_live">approve request'),
        deadBundleDisabled: bundlesBody.includes('data-bundle-id="bundle_dead" disabled>approve request'),
        bulkTitle, bulkDisabled, bulkWired, deadOnlyDisabled, postsAfterEmptyBulk,
        grantOutExpired, grantOutRetry,
      });
    """,
    )
    assert out["hasExpiresIn"], "a pending card must say when it expires"
    assert out["liveApprove"] is True
    assert out["deadApprove"] is False, "an expired card must not offer approve"
    assert out["deadDismiss"] is True, "an expired card can only be dismissed"
    assert out["feedWaiting"] is True
    assert out["feedExpired"] is True
    assert out["pill"] == "approvals: 1 · 1 expired"
    assert out["bundleWaitingLabel"] is True
    assert out["bundleExpiredLabel"] is True
    assert out["liveBundleEnabled"] is True
    assert out["deadBundleDisabled"] is True
    assert out["bulkDisabled"] is False
    assert out["bulkWired"] == "function"
    assert "1 request waiting" in out["bulkTitle"] and "Approve all" in out["bulkTitle"]
    assert out["deadOnlyDisabled"] is True
    assert out["postsAfterEmptyBulk"] == 0
    assert "nothing was approved" in out["grantOutExpired"]
    assert "retry" in out["grantOutRetry"] and "false" in out["grantOutRetry"] and "still blocked" in out["grantOutRetry"]


# ---------------------------------------------------------------------------
# Control-room UI: decision cards, always-grant confirmation
# ---------------------------------------------------------------------------
def test_control_room_decision_cards_and_always_grant_confirmation():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    out = run_node(
        [ROOM_JS],
        r"""
      const now = Date.now();
      const live = {
        id: 'approval_live', tool: 'computer_task', safety: { red_lines: [2] },
        suggested_resources: ['keyboard'], suggested_purpose: 'open notepad',
        created_at: new Date(now - 60000).toISOString(), status: 'pending',
        expires_at: new Date(now + 2 * 3600 * 1000).toISOString(), expired: false, expires_in_seconds: 7200,
      };
      const dead = {
        id: 'approval_old', tool: 'computer_task', safety: { red_lines: [] },
        suggested_resources: [], suggested_purpose: 'old task',
        created_at: new Date(now - 25 * 3600 * 1000).toISOString(), status: 'pending',
        expires_at: new Date(now - 3600 * 1000).toISOString(), expired: true, expires_in_seconds: 0,
      };
      const posts = [];
      global.fetch = async (url, opts) => {
        const u = String(url);
        let payload = {};
        if (u === '/red-lines/policy') payload = { rules: [] };
        else if (u === '/permissions/bundles') payload = { bundles: [] };
        else if (u === '/permissions/pending') payload = { pending: [live, dead], count: 1, expired_count: 1 };
        else if (u === '/permissions/approvals') payload = { approvals: [] };
        else if (u === '/capabilities/ledger') payload = { markdown: '' };
        else if (u === '/capabilities/registry') payload = { capabilities: [] };
        else if (u === '/api/v1/undo?limit=25') payload = { entries: [], undoable: 0 };
        else if (u === '/permissions/pending/resolve' && opts && opts.method === 'POST') {
          posts.push(JSON.parse(opts.body));
          payload = { success: true, grant: { id: 'grant_1' }, retry: { success: true } };
        }
        const txt = JSON.stringify(payload);
        return { ok: true, status: 200, headers: { get() { return null; } }, text: async () => txt, json: async () => JSON.parse(txt) };
      };

      await refreshSafety();
      const pendingBody = document.querySelector('#pendingApprovals tbody').innerHTML;
      const liveCard = pendingBody.slice(pendingBody.indexOf('data-decision-id="approval_live"'));
      const liveSlice = liveCard.slice(0, liveCard.indexOf('</article>'));
      const deadCard = pendingBody.slice(pendingBody.indexOf('data-decision-id="approval_old"'));
      const deadSlice = deadCard.slice(0, deadCard.indexOf('</article>'));
      const deadAt = pendingBody.indexOf('data-decision-id="approval_old"');
      const deadTr = pendingBody.slice(pendingBody.lastIndexOf('<tr', deadAt), deadAt);
      const feed = document.querySelector('#approvals').innerHTML;

      // The always prompt names the tool, the confirmed scope and where to revoke.
      const promptText = alwaysGrantPrompt(live);
      const promptFallback = alwaysGrantPrompt({ tool: 'browser', suggested_resources: [] });
      const promptNoList = alwaysGrantPrompt({ tool: 'browser' });

      // Declining the confirm sends nothing; accepting sends grant_mode=always.
      const asks = [];
      const postsBefore = posts.length;
      window.confirm = (q) => { asks.push(q); return false; };
      if (confirmAlwaysGrant(live)) resolvePending('approval_live', 'approve', 'always');
      await new Promise((r) => setTimeout(r, 40));
      const postsAfterDecline = posts.length - postsBefore;
      const asksAfterDecline = asks.length;

      window.confirm = (q) => { asks.push(q); return true; };
      const accepted = confirmAlwaysGrant(live);
      if (accepted) resolvePending('approval_live', 'approve', 'always');
      await new Promise((r) => setTimeout(r, 80));
      const alwaysPost = posts[posts.length - 1] || null;
      const asksAfterAccept = asks.length;

      delete window.confirm;
      const noDialog = confirmAlwaysGrant(live);

      return JSON.stringify({
        liveHasCard: pendingBody.includes('<article class="decision-card" data-decision-id="approval_live"'),
        liveHasTitle: liveSlice.includes('decision-title') && liveSlice.includes('Approve computer_task'),
        liveHasWhat: liveSlice.includes('decision-what') && liveSlice.includes('open notepad'),
        liveHasMeta: liveSlice.includes('decision-meta') && liveSlice.includes('computer_task')
          && liveSlice.includes('keyboard') && liveSlice.includes('red lines')
          && liveSlice.includes('>2<') && liveSlice.includes('approval_live'),
        liveHasActions: liveSlice.includes('decision-actions'),
        liveModes: ['once', 'hour', 'always'].every((m) => liveSlice.includes('data-pending-mode="' + m + '"')),
        liveDeny: liveSlice.includes('data-pending-act="deny" data-pending-id="approval_live"'),
        deadRowExpired: deadSlice.length > 0 && deadTr.includes('row-expired') && deadTr.includes('decision-row'),
        deadNoApprove: !deadSlice.includes('data-pending-act="approve"') && deadSlice.includes('>dismiss<'),
        feedCardHint: feed.includes('on its card above'),
        liveRowIsDecision: pendingBody.includes('<tr class="decision-row">') && pendingBody.includes('colspan="8"'),
        promptText, promptFallback, promptNoList,
        asksAfterDecline, postsAfterDecline, accepted, asksAfterAccept, alwaysPost, noDialog,
      });
    """,
    )
    assert out["liveHasCard"], "a pending approval renders as a decision card"
    assert out["liveHasTitle"], "the card has a title"
    assert out["liveHasWhat"], "the card says what will happen"
    assert out["liveHasMeta"], "the card lists tool, scope, red lines and the reference"
    assert out["liveHasActions"], "the card carries its own action row"
    assert out["liveModes"], "the live card offers allow once, 1 hour and always"
    assert out["liveDeny"], "the live card offers deny"
    assert out["liveRowIsDecision"], "the card stays inside the 8-column table row"
    assert out["deadRowExpired"], "an expired approval row is marked row-expired"
    assert out["deadNoApprove"], "an expired card offers dismiss only"
    assert out["feedCardHint"], "the feed points at the cards above"
    assert "computer_task" in out["promptText"] and "keyboard" in out["promptText"]
    assert "Approvals tab" in out["promptText"] and "revoke" in out["promptText"]
    assert "every action of browser" in out["promptFallback"]
    assert "every action of browser" in out["promptNoList"]
    assert out["asksAfterDecline"] == 1 and out["postsAfterDecline"] == 0, "declining confirm sends nothing"
    assert out["accepted"] is True and out["asksAfterAccept"] == 2
    assert out["alwaysPost"] == {"id": "approval_live", "decision": "approve", "retry": True, "grant_mode": "always"}
    assert out["noDialog"] is True, "without a confirm dialog available the click proceeds (harness fallback)"