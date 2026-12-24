"""Goals tab UI for roadmap item 14: goal report + "Rover learned".

Static contract for the shipped control room: the two cards sit in the Goals
tab after the list and before "Check the goal", every goal row offers a plain
Evidence action, the learned panel reads ``GET /api/v1/learned`` and decides
proposals only through the existing Personal Space approve/dismiss routes, and
the new UI owns no timer, adds no input, no tab, and no asset file. Behaviour
of the renderers is exercised in ``tests/js/learned.test.js``; the backend is
covered by ``tests/test_learned_report.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "gateway" / "control.html").read_text(encoding="utf-8")
ROOM_JS = (ROOT / "gateway" / "static" / "control-room.js").read_text(encoding="utf-8")
CSS = (ROOT / "gateway" / "static" / "rover.css").read_text(encoding="utf-8")


def _report_block() -> str:
    start = ROOM_JS.index("/* Goal report (evidence-backed, item 14)")
    end = ROOM_JS.index("function missionPreflight(){", start)
    return ROOM_JS[start:end]


def _learned_block() -> str:
    start = ROOM_JS.index('/* "Rover learned" (item 14)')
    end = ROOM_JS.index("function missionPreflight(){", start)
    return ROOM_JS[start:end]


def _css_block() -> str:
    start = CSS.index("/* ============ goals: evidence-backed report")
    return CSS[start:]


def test_goals_tab_carries_report_then_learned_cards_in_order():
    missions_at = HTML.index('id="tab-missions"')
    table_at = HTML.index('<table id="missions">')
    report_at = HTML.index('id="missionReportCard"')
    learned_at = HTML.index('id="learnedCard"')
    check_at = HTML.index("<h2>Check the goal</h2>")
    approvals_at = HTML.index('id="tab-approvals"')
    assert missions_at < table_at < report_at < learned_at < check_at < approvals_at

    # The report card is hidden until an Evidence action opens it.
    assert re.search(r'id="missionReportCard"[^>]*hidden', HTML)
    for element_id in (
        "missionReportBody", "missionReportClose",
        "learnedRefresh", "learnedCounts", "learnedLessons", "learnedSkills",
        "learnedProposals", "learnedNote",
    ):
        assert f'id="{element_id}"' in HTML, element_id

    assert "<h2>Goal report</h2>" in HTML
    assert "<h2>Rover learned</h2>" in HTML
    for heading in ("Lessons", "Skills", "Proposals"):
        assert f'<h3 class="learned-subhead">{heading}</h3>' in HTML
    assert ">Close</button>" in HTML and ">Refresh</button>" in HTML
    assert "Choose Evidence on a goal to see what was checked." in HTML

    # No tab, input, script, or stylesheet was added for this feature.
    block = HTML[report_at:check_at]
    assert not re.search(r'role="tab"', block)
    assert not re.search(r"<input\b", block)
    assert not re.search(r"<script\b|<link\b", block)
    assert len(re.findall(r'role="tab"', HTML)) == 11
    # 31 after roadmap item 10 removed the Home hero ask box (one #command input).
    assert len(re.findall(r"<input\b", HTML)) == 31


def test_every_goal_row_offers_evidence_and_report_loads_on_click():
    assert 'data-mission-report="${esc(m.mission_id)}">Evidence</button>' in ROOM_JS
    assert 'body.querySelectorAll("button[data-mission-report]")' in ROOM_JS
    assert "loadMissionReport(b.dataset.missionReport)" in ROOM_JS
    assert 'getJSON("/missions/" + encodeURIComponent(id) + "/report")' in ROOM_JS
    assert "function loadMissionReport(" in ROOM_JS
    assert "function renderMissionReport(" in ROOM_JS
    assert "function missionEvidenceHtml(" in ROOM_JS
    assert "function evidenceOutcomeWord(" in ROOM_JS
    assert '$("#missionReportClose")?.addEventListener("click", closeMissionReport)' in ROOM_JS
    assert "No report found for that goal. It may not exist on this PC." in ROOM_JS
    assert "Could not load the goal report: " in ROOM_JS


def test_report_copy_is_honest_and_plain():
    block = _report_block()
    assert 'const verdict = verified ? "Verified" : "Not confirmed done";' in block
    assert 'const verified = n.verified === true;' in block
    assert "is-verified" in block and "is-unconfirmed" in block
    for wording in (
        "No evidence has been recorded for this goal yet.",
        " evidence items - ",
        " checks - ",
        " files - ",
        " runs",
        "present", "missing", "met", "not met", "succeeded", "did not succeed", "passed", "not passed",
    ):
        assert wording in block, wording
    assert 'class="pill' not in block and 'class="tag' not in block


def test_learned_panel_reads_once_per_open_and_approves_only_existing_routes():
    assert 'getJSON("/api/v1/learned?limit=20")' in ROOM_JS
    assert 'else if (name === "missions") { refreshMissions(); refreshLearned(); }' in ROOM_JS
    assert '$("#learnedRefresh")?.addEventListener("click", refreshLearned)' in ROOM_JS
    assert "function renderLearned(" in ROOM_JS
    assert "function refreshLearned(" in ROOM_JS
    assert "function decideProposal(" in ROOM_JS
    assert "function proposalPathFor(" in ROOM_JS
    assert '$("#learnedProposals")?.addEventListener("click"' in ROOM_JS
    assert "const LEARNED_LESSON_PREVIEW = 8;" in ROOM_JS
    assert '"Show all " + all' in ROOM_JS
    assert '"Show fewer"' in ROOM_JS
    assert "data-learned-decision=\"approve\"" in ROOM_JS
    assert "data-learned-decision=\"dismiss\"" in ROOM_JS
    assert ">Approve</button>" in ROOM_JS and ">Dismiss</button>" in ROOM_JS

    block = _learned_block()
    # Existing Personal Space routes only, relative and same-origin, no body.
    assert '"/personal-space/proposals/"' in block
    assert '"/approve"' in block and '"/dismiss"' in block
    assert r"/^\/personal-space\/proposals\/[^/?#]+\/(approve|dismiss)$/" in block
    assert 'requestJSON(path, { method: "POST", headers: learnedJsonHeaders() })' in block
    assert '"X-Rover-Token": GW_TOKEN' in block
    assert "body:" not in block
    assert "personal-space/run" not in block

    for wording in (
        "What Rover learned is unavailable right now: ",
        "Loading what Rover learned.",
        "Lessons could not be loaded.",
        "Skills could not be loaded.",
        "Proposals could not be loaded.",
        "That proposal is no longer in the list. Refresh to see the current ones.",
        "Could not ",
        "Proposal approved and queued.",
        "Proposal dismissed.",
        "No lessons recorded yet. They appear here after Rover finishes work and reflects on it.",
        "No skills recorded yet. A skill appears here only after a real run proves it works.",
        "No proposals yet. Rover only suggests things it could do in its own time.",
        "waiting for you",
    ):
        assert wording in block, wording


def test_learned_renderer_escapes_all_text_and_style_stays_plain_paper():
    block = _learned_block()
    for escape in (
        "esc(text || \"Untitled lesson\")",
        "esc(bits.join(\" - \"))",
        "esc(String((s && (s.title || s.name)) || \"Untitled skill\"))",
        "esc(String((p && p.title) || \"Untitled proposal\"))",
        "esc(summary)",
        "esc(id)",
    ):
        assert escape in block, escape

    css = _css_block()
    for selector in (
        ".goal-report-head {", ".goal-report-verdict {", ".goal-report-verdict.is-verified {",
        ".goal-report-verdict.is-unconfirmed {", ".goal-report-status {", ".goal-evidence-list {",
        ".goal-evidence-row {", ".goal-evidence-head {", ".goal-evidence-detail {",
        ".learned-subhead {", ".learned-item {", ".learned-text {", ".learned-summary {",
        ".learned-meta {", ".learned-more {",
    ):
        assert selector in css, selector
    assert not re.search(r"text-transform\s*:\s*uppercase", css)
    assert not re.search(r"border-radius\s*:\s*999", css)
    assert not re.search(r"@keyframes|animation\s*:|box-shadow\s*:|text-shadow\s*:", css)
    # Headings and verdicts stay sentence case.
    assert "<h2>Goal report</h2>" in HTML and "<h2>Rover learned</h2>" in HTML


def test_no_new_timer_or_asset_in_the_control_room():
    assert ROOM_JS.count("setInterval(") == 0
    for block in (_report_block(), _learned_block()):
        assert "setInterval(" not in block
        assert "setTimeout(" not in block
    # JS lives in control-room.js and CSS in rover.css; no extra asset was added.
    block = HTML[HTML.index('id="missionReportCard"'):HTML.index("<h2>Check the goal</h2>")]
    assert not re.search(r"<script\b|<link\b", block)
    assert "function refreshLearned(" in ROOM_JS
    assert "function loadMissionReport(" in ROOM_JS
