"""Home keeps the daily essentials; everything else sits behind one door.

Roadmap item 10 (one front door): Home had 9 cards plus a second ask-Rover
box, duplicating the Room. Now Home is Needs you / Goal / Activity plus a
quiet line (Room link, compact model, Diagnostics). Models, Right now,
Timeline, This PC and the quick-surface dock moved to Diagnostics; Personal
Space moved to Who Rover is. Ids and wiring stay intact; no asset is added.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "gateway/control.html").read_text(encoding="utf-8")
NEXUS = (ROOT / "gateway/static/nexus.js").read_text(encoding="utf-8")
ROVER_CSS = (ROOT / "gateway/static/rover.css").read_text(encoding="utf-8")


def _slice(start_marker, end_marker):
    start = HTML.index(start_marker)
    end = HTML.index(end_marker, start)
    return HTML[start:end]


OVERVIEW = _slice('id="tab-overview"', "<!-- ============ JOBS")
SYSTEMS = _slice('id="tab-systems"', "</main>")
PRESENCE = _slice('id="tab-presence"', "<!-- ============ COMPUTER")


def test_hard_pins_are_unchanged():
    assert len(re.findall(r'role="tab"', HTML)) == 11
    assert HTML.count('tabindex="0"') == 2
    assert len(re.findall(r'role="region"', HTML)) == 8
    assert HTML.count("</table>") == 8
    assert HTML.count('<link rel="stylesheet"') == 4
    assert len(re.findall(r"<input\b", HTML)) == 31  # 32 before the Home hero box went away
    assert "setInterval(" not in NEXUS


def test_home_is_three_essentials_and_one_quiet_line():
    assert len(re.findall(r'class="card(?:\s[^"]*)?"', OVERVIEW)) == 3, "Home is exactly Needs you, Goal and Activity"
    for heading in ("<h2>Needs you</h2>", "<h2>Goal</h2>", "<h2>Activity</h2>"):
        assert heading in OVERVIEW, heading
    for hook in ("attentionStatus", "attention", "missionPulse", "missionStatus", "missionDetail",
                 "missionProgress", "activity", "coreName", "coreSub", "coreState", "coreNow", "coreDetail"):
        assert f'id="{hook}"' in OVERVIEW, hook
    # the one line: Room link, plain model, Diagnostics shortcuts
    assert '<a class="room-link" href="/companion">Talk to Rover in the Room</a>' in OVERVIEW
    assert '<span class="model-line">Model: <span id="homeModel">checking\u2026</span></span>' in OVERVIEW
    assert OVERVIEW.count('data-goto="systems"') == 2, "Change and Diagnostics both open the Systems door"
    assert OVERVIEW.index("Needs you") < OVERVIEW.index("Goal") < OVERVIEW.index("Activity")


def test_home_hosts_no_second_ask_box_or_moved_card():
    # removed from /control outright: the hero ask box, its transcript and the
    # unwired Diagnose button. Talking happens in the Room (/companion).
    for gone in ("command", "voiceButton", "send", "transcript", "transcriptClear", "transcriptBody",
                 "roverCore", "healthDiagnose"):
        assert f'id="{gone}"' not in HTML, f"{gone} is no longer on /control"
    assert "roverCore" not in HTML and "healthDiagnose" not in HTML
    # moved cards are not on Home (they live in Diagnostics / Presence; see below)
    for moved in ("healthValue", "nowContext", "tmFeed", "modelFleet", "personalSpaceOpen"):
        assert f'id="{moved}"' not in OVERVIEW, f"{moved} moved off Home"
    for gone in ('data-open=', 'class="dock"', 'class="hero', "<canvas", "suggestions"):
        assert gone not in OVERVIEW, f"{gone} left Home"


def test_moved_cards_live_under_diagnostics_and_presence_once():
    systems_ids = [
        "healthValue", "capabilities", "modelRefresh", "modelSave", "modelRole", "modelSelect",
        "modelMeta", "modelFleet", "nowModel", "nowQueue", "nowAgents", "nowContext", "harnessTurn",
        "harnessContext", "tmSearch", "tmClear", "tmFeed", "personalSpaceOpenDock",
    ]
    for control_id in systems_ids:
        assert f'id="{control_id}"' in SYSTEMS, control_id
        assert HTML.count(f'id="{control_id}"') == 1, f"{control_id} exists once"
    for token in ('data-open="Focus"', 'data-open="Learning"', 'data-open="Routines"',
                  'details class="card more-card"', "systems-moved"):
        assert token in SYSTEMS, token
    # the moved cards sit after the existing Diagnostics content and before the auth note
    assert SYSTEMS.index("systems-moved") < SYSTEMS.index("auth-note")
    assert HTML.index('id="tab-systems"') < HTML.index('id="usageReport"') < HTML.index('id="consolePanels"')

    presence_ids = ["personalSpaceStatus", "personalSpaceHeadline", "personalSpaceDetail",
                    "personalSpaceProposal", "personalSpaceOpen"]
    for control_id in presence_ids:
        assert f'id="{control_id}"' in PRESENCE, control_id
        assert HTML.count(f'id="{control_id}"') == 1, f"{control_id} exists once"
    assert "PERSONAL SPACE" in PRESENCE, "existing surface pin keeps its anchor"
    assert PRESENCE.rindex("personal-space-card") > PRESENCE.rindex("presence-grid")
    assert PRESENCE.rindex("personal-space-card") < PRESENCE.rindex("</section>")


def test_home_model_line_is_plain_and_wired():
    assert "const homeModel=$('#homeModel');" in NEXUS
    assert "homeModel.textContent = select.value==='auto'" in NEXUS
    assert "'Auto, best available'" in NEXUS and "'none reachable'" in NEXUS
    assert "if(homeModel) homeModel.textContent='unavailable';" in NEXUS
    assert "#homeModel" in ROVER_CSS
    assert ".today-links" in ROVER_CSS
    assert "details.card > summary" in ROVER_CSS


def test_new_css_stays_plain():
    start = ROVER_CSS.index("/* one front door: a quiet line under the header")
    tail = 'details.card[open] > summary::after { content: "Hide"; }'
    end = ROVER_CSS.index(tail, start) + len(tail)
    block = ROVER_CSS[start:end]
    assert "text-transform: uppercase" not in block
    assert "border-radius: 999px" not in block
    assert "@keyframes" not in block and "animation:" not in block
