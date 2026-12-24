"""The dashboard must show the approval card instead of appearing stuck.

A model-chosen desktop action stops the turn on an approval card. The
companion room rendered that card; the dashboard ignored ``approval_required``,
so the turn sat silent for its whole approval wait and then died on the job
timeout - from the outside it just looked stuck. These tests boot the real
``gateway/static/nexus.js`` in Node against a minimal DOM stub and pin:

* ``approval_required`` renders one inline card in the transcript, deduped by
  request id (a reconnect replays the run from the start);
* ``approval_resolved`` settles that same card and the turn keeps going;
* ``connectRun`` subscribes to the approval events;
* a reload reattaches to an active run via presence, and refuses to reattach
  to an idle presence or an already-finished run.
"""

from __future__ import annotations

import shutil
import textwrap
from pathlib import Path

import pytest

from tests._node_harness import last_json_line, run_node

ROOT = Path(__file__).resolve().parents[1]
NEXUS_JS = ROOT / "gateway" / "static" / "nexus.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not available")

#: Just enough DOM to boot nexus.js the way tests/test_hrs6_quick_wins.py does.
DOM_STUB = r"""
function makeEl(tag) {
  const el = {
    tagName: (tag || "div").toUpperCase(),
    children: [], attrs: {}, dataset: {}, style: {}, textContent: "",
    className: "", innerHTML: "", tabIndex: 0, title: "", value: "",
    childElementCount: 0, parentNode: null, hidden: false,
    scrollTop: 0, scrollHeight: 0, checked: false, disabled: false,
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
      toggle(c, on) { if (on) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    appendChild(c) { this.children.push(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    prepend(c) { this.children.unshift(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    append(c) { this.children.push(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    insertBefore(c) { this.children.unshift(c); c.parentNode = this; this.childElementCount = this.children.length; return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); this.childElementCount = this.children.length; return c; },
    remove() { if (this.parentNode) this.parentNode.removeChild(this); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    hasAttribute(k) { return k in this.attrs; },
    addEventListener() {}, removeEventListener() {}, focus() {}, blur() {}, click() {},
    closest() { return null; }, contains() { return false; },
    querySelector() { return null; }, querySelectorAll() { return []; },
    getElementsByTagName() { return []; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; },
    insertAdjacentHTML() {}, scrollIntoView() {},
  };
  return el;
}
const REGISTRY = {};
global.REGISTRY = REGISTRY;
global.document = {
  createElement: (t) => makeEl(t),
  addEventListener: () => {},
  readyState: "complete",
  body: makeEl("body"),
  documentElement: makeEl("html"),
  querySelector: (sel) => (REGISTRY[sel] = REGISTRY[sel] || makeEl("div")),
  querySelectorAll: () => [],
  getElementById: (id) => (REGISTRY["#" + id] = REGISTRY["#" + id] || makeEl("div")),
};
global.window = global;
global.location = { search: "", pathname: "/control", hash: "", protocol: "http:", host: "localhost:8000" };
global.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
global.history = { replaceState: () => {} };
global.addEventListener = () => {};
global.WebSocket = function () { this.close = () => {}; this.send = () => {}; };
global.EventSource = function () { this.close = () => {}; this.addEventListener = () => {}; };
global.fetch = () => Promise.reject(new Error("offline (stub)"));
global.setInterval = () => 0;
global.clearInterval = () => {};
global.navigator = { mediaDevices: null, clipboard: null, getUserMedia: null, language: "en" };
global.matchMedia = () => ({ matches: false, addEventListener() {}, addListener() {} });
global.requestAnimationFrame = () => 0;
global.cancelAnimationFrame = () => {};
global.devicePixelRatio = 1;
global.Audio = function () { this.play = () => Promise.resolve(); this.pause = () => {}; };
global.speechSynthesis = { speak: () => {}, cancel: () => {} };
global.Headers = class { constructor() {} set() {} has() { return false; } get() { return null; } };
global.toast = () => {};
"""

#: Applied AFTER nexus.js boots (inside the test body): the shared stub has no
#: selector engine, and the approval card reads its own children back by
#: [data-approval-id], .note and .approval-actions.
PATCH_BODY = r"""
const nx = window.RoverNexus;
const body = REGISTRY["#transcriptBody"];
body.querySelector = function (sel) {
  if (sel === ".note") return this.children.find((c) => String(c.className || "").includes("note")) || null;
  return null;
};
body.querySelectorAll = function (sel) {
  if (sel === "[data-approval-id]") return this.children.filter((c) => c.dataset && c.dataset.approvalId);
  return [];
};
const ev = (data) => ({ data: JSON.stringify({ data: data }) });
"""


def run(body: str) -> dict:
    wrapped = (
        "(async () => {\n"
        + textwrap.dedent(body)
        + "\n})().then((r) => console.log(JSON.stringify(r)),"
        + " (e) => { console.error(e && e.stack || e); process.exit(1); });"
    )
    harness = DOM_STUB + "\n" + NEXUS_JS.read_text(encoding="utf-8") + "\n" + wrapped
    proc = run_node(harness, cwd=ROOT, timeout=60)
    assert proc.returncode == 0, f"node failed for nexus.js:\n{proc.stderr}"
    return last_json_line(proc.stdout)


def test_approval_required_renders_one_inline_card_in_transcript():
    out = run(
        PATCH_BODY
        + """
        nx.state.busy = true;
        nx.__test.handleRunEvent("approval_required", ev({
          step: 1,
          tool: "computer_action",
          approval_request: {
            id: "approval_card1", tool: "computer_action",
            title: "Approve computer_action", summary: "Open notepad",
            suggested_resources: ["notepad"],
          },
        }));
        const cards = body.querySelectorAll("[data-approval-id]");
        const card = cards[0] || { dataset: {}, innerHTML: "", className: "" };
        return {
          cards: cards.length,
          id: card.dataset.approvalId || null,
          isMessage: String(card.className || "").includes("msg"),
          hasTitle: card.innerHTML.includes("Approve computer_action"),
          hasSummary: card.innerHTML.includes("Open notepad"),
          hasApprove: card.innerHTML.includes('data-approval-act="approve"'),
          hasDeny: card.innerHTML.includes('data-approval-act="deny"'),
          mission: REGISTRY["#missionStatus"].textContent,
          detail: REGISTRY["#missionDetail"].textContent,
        };
        """
    )
    assert out["cards"] == 1
    assert out["id"] == "approval_card1"
    assert out["isMessage"] is True
    assert out["hasTitle"] and out["hasSummary"]
    assert out["hasApprove"] and out["hasDeny"], "the card must offer Approve and Deny"
    assert out["mission"] == "WAITING"
    assert "approval" in out["detail"]


def test_replayed_approval_required_does_not_duplicate_the_card():
    out = run(
        PATCH_BODY
        + """
        const req = { approval_request: { id: "approval_dup", tool: "computer_action", title: "Approve computer_action" } };
        nx.__test.handleRunEvent("approval_required", ev(req));
        nx.__test.handleRunEvent("approval_required", ev(req));
        nx.__test.handleRunEvent("approval_required", ev(req));
        return { cards: body.querySelectorAll("[data-approval-id]").length };
        """
    )
    assert out["cards"] == 1, "a replayed run must reuse the one card for that request"


def test_approval_resolved_settles_the_same_card_and_keeps_working():
    out = run(
        PATCH_BODY
        + """
        nx.__test.handleRunEvent("approval_required", ev({
          approval_request: { id: "approval_settle", tool: "computer_action", title: "Approve computer_action" },
        }));
        nx.__test.handleRunEvent("approval_resolved", ev({
          approval_id: "approval_settle", tool: "computer_action", decision: "approve",
        }));
        const card = body.querySelectorAll("[data-approval-id]")[0] || { dataset: {} };
        return {
          resolved: card.dataset.resolved === "true",
          mission: REGISTRY["#missionStatus"].textContent,
          detail: REGISTRY["#missionDetail"].textContent,
        };
        """
    )
    assert out["resolved"] is True
    assert out["mission"] == "WORKING"
    assert "approval recorded" in out["detail"]


def test_run_finished_marks_an_unanswered_card_as_orphaned():
    out = run(
        PATCH_BODY
        + """
        nx.__test.handleRunEvent("approval_required", ev({
          approval_request: { id: "approval_orphan", tool: "computer_action", title: "Approve computer_action" },
        }));
        nx.__test.handleRunEvent("run_finished", ev({ status: "finished", duration_ms: 120 }));
        const card = body.querySelectorAll("[data-approval-id]")[0];
        return {
          resolved: card.dataset.resolved || null,
          orphanLines: card.children.filter((c) => String(c.className || "").includes("approval-orphan")).length,
          busy: nx.state.busy,
        };
        """
    )
    assert out["resolved"] is None, "the card stays answerable after the run stops waiting"
    assert out["orphanLines"] == 1, "the person is told the run is no longer waiting"
    assert out["busy"] is False


def test_connect_run_subscribes_to_approval_events():
    out = run(
        PATCH_BODY
        + """
        const types = [];
        global.EventSource = function () { this.close = () => {}; this.addEventListener = (t) => types.push(t); };
        nx.__test.connectRun("run_types");
        if (nx.state.streamWatchdog) clearTimeout(nx.state.streamWatchdog);
        return {
          required: types.includes("approval_required"),
          resolved: types.includes("approval_resolved"),
          finished: types.includes("run_finished"),
        };
        """
    )
    assert out == {"required": True, "resolved": True, "finished": True}


def test_resume_active_run_reattaches_only_to_a_live_run():
    out = run(
        PATCH_BODY
        + """
        function fakeBus(presence, run) {
          return {
            every: () => null,
            get: async (path) => {
              if (path === "/presence") return { ok: true, status: 200, data: { presence: presence } };
              if (path.startsWith("/api/nexus/runs/")) return { ok: true, status: 200, data: { run: run, events: [] } };
              return { ok: true, status: 200, data: {} };
            },
          };
        }
        const types = [];
        global.EventSource = function () { types.length = 0; this.close = () => {}; this.addEventListener = (t) => types.push(t); };
        window.RoverBus = fakeBus({ state: "idle", run_id: "run_idle" }, { status: "running" });
        const idle = await nx.__test.resumeActiveRun();
        window.RoverBus = fakeBus({ state: "waiting_approval", run_id: "run_done", last_goal: "open notepad" }, { status: "finished" });
        const finished = await nx.__test.resumeActiveRun();
        window.RoverBus = fakeBus({ state: "waiting_approval", run_id: "run_live", last_goal: "open notepad" }, { status: "running" });
        const live = await nx.__test.resumeActiveRun();
        if (nx.state.streamWatchdog) clearTimeout(nx.state.streamWatchdog);
        return {
          idle: idle,
          finished: finished,
          live: live,
          mission: nx.state.mission,
          busy: nx.state.busy,
          subscribedApproval: types.includes("approval_required"),
        };
        """
    )
    assert out["idle"] is False, "an idle presence is not a run to reattach to"
    assert out["finished"] is False, "a finished run must not be replayed as if it were live"
    assert out["live"] is True
    assert out["mission"] == "run_live"
    assert out["busy"] is True
    assert out["subscribedApproval"] is True

def test_hud_leaves_the_approval_card_label_alone_and_speaks_as_rover():
    """hud.js re-voiced every assistant row as FAIRY after nexus.js wrote it,
    which stamped a persona name over the approval card's "Needs your
    approval" label. It must skip approval cards and use the product name."""
    root = Path(__file__).resolve().parents[1]
    hud = (root / "gateway" / "static" / "hud.js").read_text(encoding="utf-8")
    html = (root / "gateway" / "control.html").read_text(encoding="utf-8")
    assert 'classList.contains("approval-card")' in hud
    assert 'who.textContent = "FAIRY"' not in hud
    assert 'who.textContent = "ROVER"' in hud
    assert "<div class=\"msg-who\">ROVER</div>" in hud
    # Roadmap item 10 moved the live transcript to the Room; control.html no
    # longer carries the hero transcript header. The old fairy wording stays
    # gone, and the HUD still speaks as ROVER (pins above).
    assert "fairy · live channel" not in html
    assert "rover · live channel" not in html
    assert 'id="transcript"' not in html
