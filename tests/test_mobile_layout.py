"""Mobile tab rail + readable tables at 390px (roadmap item 15, UI audit item 14).

Static contract for the shipped control room.  Before this change the 11 tab
buttons sat on one 929px scroller with 36px targets and no snap, a chosen tab
could stay clipped off-screen, and the 8-column tables were squeezed into
362px.  Now the rail snaps, has 44px touch targets at <=720px, selectTab parks
the chosen tab inside the rail, and every wide table sits in a focusable
``.table-wrap`` that scrolls sideways on a phone while desktop stays identical.
Behaviour of selectTab is exercised in ``tests/js/mobile-rail.test.js``; live
layout was measured in headless Edge at 390x844 and 1366x900.
"""

from __future__ import annotations

import re
from pathlib import Path

from _control_room_source import _ASSETS

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "gateway" / "control.html").read_text(encoding="utf-8")
CSS = (ROOT / "gateway" / "static" / "rover.css").read_text(encoding="utf-8")
ROOM_JS = (ROOT / "gateway" / "static" / "control-room.js").read_text(encoding="utf-8")
USAGE_JS = (ROOT / "gateway" / "static" / "usage-report.js").read_text(encoding="utf-8")

TABS = (
    "overview", "approvals", "missions", "jobs", "agents", "computer", "presence",
    "memory", "capabilities", "safety", "systems",
)
WRAPPED_TABLES = (
    "jobs", "missions", "approvalBundles", "pendingApprovals", "approvalGrants",
    "redLines", "undoEntries", "compTasks",
)
PHONE_MARKER = "/* ============ phone: tab rail touch targets + sideways tables"
MEMORY_MARKER = "/* ============ memory: what Rover remembers about you"


def _phone_css() -> str:
    start = CSS.index(PHONE_MARKER)
    end = CSS.index(MEMORY_MARKER, start)
    return CSS[start:end]


def _select_tab() -> str:
    start = ROOM_JS.index("function selectTab(name, opts) {")
    depth = 0
    for i in range(ROOM_JS.index("{", start), len(ROOM_JS)):
        if ROOM_JS[i] == "{":
            depth += 1
        elif ROOM_JS[i] == "}":
            depth -= 1
            if depth == 0:
                return ROOM_JS[start:i + 1]
    raise AssertionError("unbalanced selectTab")


def test_all_eleven_tabs_remain_real_buttons_with_their_ids():
    assert len(re.findall(r'role="tab"', HTML)) == 11
    for name in TABS:
        pattern = (
            rf'<button id="tabbtn-{name}"\s+role="tab"\s+aria-controls="tab-{name}"'
            rf'[^>]*data-tab="{name}"[^>]*>[^<]+</button>'
        )
        assert re.search(pattern, HTML), name
        assert f'<section id="tab-{name}"' in HTML, name
    nav = HTML[HTML.index('<nav class="tabrail"'):HTML.index("</nav>", HTML.index('<nav class="tabrail"'))]
    assert "<select" not in nav, "the rail is still buttons, not a dropdown"
    assert nav.count('role="tab"') == 11


def test_phone_rail_css_scrolls_snaps_and_sizes_touch_targets():
    wide = CSS[CSS.index("@media (max-width: 1080px) {"):CSS.index("@media (max-width: 760px) {")]
    for rule in (
        "overflow-x: auto;",
        "flex-wrap: nowrap;",
        "scroll-snap-type: x proximity;",
        "-webkit-overflow-scrolling: touch;",
        "overscroll-behavior-x: contain;",
        "mask-image: linear-gradient(90deg",
    ):
        assert rule in wide, rule

    phone = _phone_css()
    assert "@media (max-width: 720px) {" in phone
    assert "flex: 0 0 auto;" in phone
    assert "min-height: 44px;" in phone
    assert "scroll-snap-align: start;" in phone
    assert "padding: 6px 34px 6px 10px;" in phone, "tail padding clears the edge fade"
    assert "scrollbar-width: thin;" in phone, "thin scrollbar hints at more tabs"
    assert "::-webkit-scrollbar { display: block; height: 3px; }" in phone

    # Desktop keeps its own sidebar rules; the 44px touch sizing never leaks out.
    desktop = CSS[:CSS.index("@media (max-width: 1080px) {")]
    assert ".tabrail {\n  width: 200px;" in desktop
    assert "min-height: 44px" not in desktop
    assert "scroll-snap-type" not in desktop


def test_every_wide_static_table_sits_in_a_named_scroll_region():
    for table_id in WRAPPED_TABLES:
        at = HTML.index(f'<table id="{table_id}">')
        before = HTML[max(0, at - 400):at]
        open_at = before.rindex('<div class="table-wrap"')
        tag = before[open_at:before.index(">", open_at) + 1]
        assert 'role="region"' in tag, table_id
        assert re.search(r'aria-label="[A-Z][^"]+"', tag), table_id
        assert "</div>" not in before[open_at:], f"{table_id} wrap opens right before the table"
        close = HTML.index("</table>", at)
        tail = HTML[close + len("</table>"):close + len("</table>") + 30]
        assert tail.startswith("\n          </div>"), f"{table_id} wrap closes right after the table"
    assert len(re.findall(r'<div class="table-wrap"', HTML)) == len(WRAPPED_TABLES)
    # The wraps add no tab stops: exactly two deliberately tabbable elements
    # stay in the page (the selected tab and the status badge), as pinned by
    # tests/test_control_room_ux.py::test_markup_is_a_real_tablist.
    assert HTML.count('tabindex="0"') == 2
    assert not re.search(r'<div class="table-wrap"[^>]*tabindex', HTML)
    assert HTML.count('role="region"') == len(WRAPPED_TABLES)
    # No table was dropped or duplicated by the wrapping edit.
    for table_id in WRAPPED_TABLES:
        assert HTML.count(f'<table id="{table_id}">') == 1, table_id
    assert HTML.count("</table>") == len(WRAPPED_TABLES)


def test_table_scroll_rules_apply_only_at_phone_width_and_stay_plain():
    phone = _phone_css()
    assert ".table-wrap {" in phone
    assert "overflow-x: auto;" in phone
    assert "overflow-y: hidden;" in phone
    assert "overscroll-behavior-x: contain;" in phone
    assert ".table-wrap > table { min-width: 600px; }" in phone
    assert ".table-wrap > table td[colspan] { text-align: left; }" in phone
    for token in ("#jobs", "#missions", "#approvalBundles", "#pendingApprovals",
                  "#approvalGrants", "#redLines", "#undoEntries", "#compTasks"):
        assert f"table{token}" in phone, token
    assert "table.usage-table" in phone

    # Minimum widths live strictly after the 720px media query opens.
    assert phone.index(".table-wrap > table { min-width: 600px; }") > phone.index("@media (max-width: 720px) {")
    # Nothing added earlier in the file forces desktop tables to overflow.
    head = CSS[:CSS.index("@media (max-width: 1080px) {")]
    assert not re.search(r"table[^{]*\{[^}]*min-width", head)
    # Tone: no uppercase, no pill shapes, no glow or motion in the new section.
    assert not re.search(r"text-transform\s*:\s*uppercase", phone)
    assert not re.search(r"border-radius\s*:\s*999", phone)
    assert not re.search(r"@keyframes|animation\s*:|-webkit-animation", phone)
    assert "box-shadow" not in phone and "text-shadow" not in phone
    # The usage-report slice the report tests pin is untouched by the new CSS.
    report = CSS[CSS.index(".usage-report {"):CSS.index("/* ============ phone:")]
    assert ".usage-report .usage-table {" in report
    assert "table-wrap" not in report


def test_select_tab_brings_the_chosen_tab_into_view_without_timers():
    block = _select_tab()
    assert 'activeBtn.scrollIntoView({ block: "nearest", inline: "nearest" })' in block
    assert 'typeof activeBtn.scrollIntoView === "function"' in block
    assert 'activeBtn.closest ? activeBtn.closest(".tabrail") : null' in block
    assert "rail.scrollWidth > rail.clientWidth + 1" in block
    assert "rail.scrollLeft = rail.scrollLeft + (br.left - rr.left) - 10;" in block
    assert "setInterval(" not in block and "setTimeout(" not in block
    assert ROOM_JS.count("setInterval(") == 0
    assert USAGE_JS.count("setInterval(") == 0
    # The aria/roving-tabindex behaviour around it is unchanged.
    assert 'b.setAttribute("aria-selected", on ? "true" : "false")' in block
    assert "b.tabIndex = on ? 0 : -1" in block
    assert 't.hidden = !on' in block


def test_usage_report_wraps_generated_tables_and_no_asset_was_added():
    assert 'const wrap = el("div", "table-wrap");' in USAGE_JS
    assert "wrap.appendChild(node);" in USAGE_JS
    assert "return wrap;" in USAGE_JS
    assert USAGE_JS.count("table-wrap") == 1
    # The 13-asset manifest stays exactly as pinned; no new static file.
    assert _ASSETS == (
        "gateway/control.html",
        "gateway/static/nexus.css",
        "gateway/static/control.css",
        "gateway/static/hud.css",
        "gateway/static/scheduler.js",
        "gateway/static/control-client.js",
        "gateway/static/nexus.js",
        "gateway/static/control-room.js",
        "gateway/static/control-core.js",
        "gateway/static/control-agents.js",
        "gateway/static/console.js",
        "gateway/static/personal-space.js",
        "gateway/static/hud.js",
    )
    assert len(_ASSETS) == 13
    assert len(re.findall(r'<link rel="stylesheet"', HTML)) == 4
    assert len(re.findall(r"<script", HTML)) >= 10
