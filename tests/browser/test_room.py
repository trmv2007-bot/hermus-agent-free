"""The room: one screen for a person, proved in a browser at 1440 and 420.

Every assertion here is something a person would notice on the first screen:

* exactly one input line, the character, and one quiet control — and no
  telemetry panel of any kind;
* the Systems control still reaches every surface the product had before the
  room existed (the eleven tab panels named below, plus the undo journal), and
  a deep link lands on the panel it names;
* a typed message streams an answer into the conversation;
* a stream that dies still shows the stored answer (the job result outlives
  the socket);
* Stop is reachable while a turn is running;
* an approval arrives as one card in the conversation, not a modal;
* phone width holds without sideways scrolling, with the input above the fold;
* Ctrl+P opens the palette, Esc closes it, focus order follows the screen.

The model is a local OpenAI-compatible stub (``_room_model``): the gateway, the
run bus, the job result and the page are all real, and nothing is billed.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _real_home_guard import temp_home

try:  # pytest imports this file as `browser.test_room`
    from browser import _room_model
except ImportError:  # pragma: no cover - direct module import
    import _room_model  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.browser

#: Every surface that existed before the room. The room's Systems sheet and its
#: palette are built from the same list, so this enumeration is the contract:
#: if a panel is added or renamed, this test says so instead of the surface
#: quietly disappearing.
SURFACES = [
    ("overview", "Home"),
    ("jobs", "Running now"),
    ("missions", "Goals"),
    ("approvals", "Waiting for you"),
    ("safety", "Safety"),
    ("capabilities", "What it can do"),
    ("memory", "Memory"),
    ("presence", "Who Rover is"),
    ("computer", "Your computer"),
    ("agents", "Helpers"),
    ("systems", "Diagnostics"),
]

#: The Systems sheet holds two extra destinations with no tab of their own: the
#: undo journal, which lives inside Safety and answers on ``/api/v1/undo``, and
#: the control room's front door (``/control`` with no tab), so one pick from
#: the palette lands on the room instead of a tab.
EXTRA = [
    ("safety", "Undo history", "/control?tab=safety#undoJournal"),
    ("overview", "Control room", "/control"),
]

TELEMETRY_SELECTORS = [
    "#transcriptBody",
    ".kpi",
    ".kpi-row",
    "table",
    ".tabrail",
    '[role="tablist"]',
    ".feed",
    ".console-panels",
    "#consolePanels",
    ".jarvis-workspace",
    "canvas",
    ".dock-bar",
    "[class*='telemetry']",
]

BOOT_TIMEOUT_S = 180


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_ready(base: str) -> dict:
    import requests

    deadline = time.time() + BOOT_TIMEOUT_S
    last: dict = {}
    while time.time() < deadline:
        try:
            last = requests.get(base + "/readyz", timeout=5).json()
            warmup = last.get("warmup") or (last.get("details") or {}).get("warmup") or {}
            if last.get("status") == "ready" and warmup.get("state") == "warm":
                return last
        except Exception:  # noqa: BLE001 - still booting
            pass
        time.sleep(0.5)
    raise AssertionError(f"gateway never became ready: {last}")


@pytest.fixture(scope="module")
def local_model():
    """A local model on a port this suite owns, so the room talks to a real brain.

    An ephemeral port, never Ollama's 11434: a real daemon or a sibling test run
    holding that port must not decide whether these tests can run at all.
    """
    server = _room_model.serve()
    try:
        yield _room_model
    finally:
        _room_model.SLOW_MS = 0
        server.shutdown()


@pytest.fixture(scope="module")
def gateway(local_model, tmp_path_factory):
    """A real gateway on a free port, an isolated home, and a finished onboarding."""
    playwright = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
    try:
        with playwright.sync_playwright() as p:
            p.chromium.launch().close()
    except Exception as exc:  # noqa: BLE001 - no browser binary
        pytest.skip(f"chromium unavailable: {str(exc).splitlines()[0][:160]}")

    scratch = tmp_path_factory.mktemp("rover-room")
    home = temp_home(tmp_path_factory, scratch / "home")
    data = temp_home(tmp_path_factory, scratch / "data")
    home.mkdir(parents=True, exist_ok=True)
    # Pin the Room's default model to the local stub. A web session resolves its
    # model through the canonical ModelGateway every turn; with no saved
    # preference the gateway re-ranks its catalog as it probes and can switch the
    # default to a hosted model mid-run, which reaches the network from a test.
    data.mkdir(parents=True, exist_ok=True)
    (data / "model_preferences.json").write_text(
        json.dumps({"version": 1, "selections": {"default": f"ollama/{_room_model.MODEL_NAME}"}}),
        encoding="utf-8",
    )
    (home / "onboarding.json").write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Rover",
                "permissions": "ask",
                "brain": {
                    "kind": "local",
                    "provider": "ollama",
                    "name": _room_model.MODEL_NAME,
                    "model": f"ollama/{_room_model.MODEL_NAME}",
                    "source": "test",
                },
                "check": {"ok": True, "reason": "", "at": None, "model": _room_model.MODEL_NAME},
                "completed_at": None,
            }
        ),
        encoding="utf-8",
    )
    port = _free_port()
    env = dict(os.environ)
    env.update(
        {
            "ROVER_HOME": str(home),
            "ROVER_DATA_DIR": str(data),
            "ROVER_MODEL": f"ollama/{_room_model.MODEL_NAME}",
            "ROVER_OLLAMA_BASE_URL": _room_model.BASE,
            # The stub is the room's model; allow the local rung to pick it
            # even when the named pin is momentarily unresponsive.
            "ROVER_ALLOW_LOCAL_MODELS": "1",
            # Nothing in this suite may fall back to a keyless hosted provider:
            # the local stub is the only model it is allowed to reach.
            "ROVER_ALLOW_KEYLESS_BACKUP": "0",
            # The stub speaks the OpenAI-compatible SSE shape, not Ollama's
            # native one. Without this the product takes its native call (a
            # single JSON body) and "streaming" is a local re-chunking, which
            # would make the room's live rendering untestable.
            "ROVER_OLLAMA_NUM_CTX": "0",
            "ROVER_PROFILE": "fairy",
            "ROVER_NO_DOTENV": "1",
            "PYTHONPATH": str(ROOT),
        }
    )
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY", "GOOGLE_API_KEY", "ROVER_GATEWAY_TOKEN"):
        env.pop(key, None)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "rover.py"), "gateway", "start", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_ready(base)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="module")
def shots(tmp_path_factory):
    """Screenshots land beside the test run, or in ROOM_SHOTS for the deliverable."""
    wanted = os.environ.get("ROOM_SHOTS")
    target = Path(wanted) if wanted else tmp_path_factory.mktemp("room-shots")
    target.mkdir(parents=True, exist_ok=True)
    return target


class Room:
    """One page in the room, with the measurements the assertions need."""

    def __init__(self, browser, base: str, width: int):
        self.context = browser.new_context(viewport={"width": width, "height": 900})
        self.page = self.context.new_page()
        self.base = base
        self.width = width
        self.page.goto(base + "/companion", wait_until="load", timeout=60000)
        self.page.wait_for_timeout(1200)

    def close(self):
        self.context.close()

    def layout(self) -> dict:
        return self.page.evaluate(
            """() => {
                const vis = (el) => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
                };
                const box = (el) => { const r = el.getBoundingClientRect();
                    return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) }; };
                const inputs = [...document.querySelectorAll('input:not([type=hidden]), textarea')].filter(vis);
                const telemetry = [];
                for (const sel of __SELECTORS__) {
                    const n = document.querySelectorAll(sel).length;
                    if (n) telemetry.push(sel + ' x' + n);
                }
                return {
                    title: document.title,
                    url: location.pathname,
                    inputs: inputs.map((i) => ({ id: i.id, box: box(i), label: i.getAttribute('aria-label') })),
                    telemetry,
                    scrollW: document.documentElement.scrollWidth,
                    innerW: window.innerWidth,
                    innerH: window.innerHeight,
                    character: (() => { const c = document.querySelector('.being'); return c && vis(c) ? box(c) : null; })(),
                    systems: (() => { const s = document.querySelector('#systemsBtn'); return s && vis(s) ? { box: box(s), text: s.innerText.trim() } : null; })(),
                    visibleText: (document.body.innerText || '').trim(),
                };
            }""".replace("__SELECTORS__", json.dumps(TELEMETRY_SELECTORS))
        )

    def ask(self, text: str) -> None:
        self.page.fill("#say", text)
        self.page.press("#say", "Enter")

    def last_reply(self) -> str:
        return self.page.evaluate(
            "() => { const r = [...document.querySelectorAll('#thread .reply')]; return r.length ? r[r.length-1].innerText.trim() : ''; }"
        )

    def wait_for_answer(self, needle: str, timeout_ms: int = 20000) -> str:
        deadline = time.time() + timeout_ms / 1000.0
        text = ""
        while time.time() < deadline:
            text = self.last_reply()
            if needle in text:
                return text
            self.page.wait_for_timeout(120)
        return text


@pytest.fixture(scope="module")
def browser(gateway):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        instance = p.chromium.launch()
        try:
            yield instance
        finally:
            instance.close()


def room_at(browser, gateway, width: int) -> Room:
    return Room(browser, gateway, width)


class TestOneScreen:
    @pytest.mark.parametrize("width", [1440, 420])
    def test_one_input_one_character_one_door(self, browser, gateway, width, shots):
        room = room_at(browser, gateway, width)
        try:
            layout = room.layout()
            assert layout["url"] == "/companion", f"/ sent a finished install to {layout['url']}"
            assert len(layout["inputs"]) == 1, f"{len(layout['inputs'])} input lines on first paint"
            assert layout["inputs"][0]["id"] == "say"
            assert layout["telemetry"] == [], f"telemetry on the first screen: {layout['telemetry']}"
            assert layout["character"], "the character is not on the first screen"
            assert layout["systems"] and layout["systems"]["text"].lower() == "diagnostics"
            room.page.screenshot(path=str(shots / f"room-empty-{width}.png"))
        finally:
            room.close()

    @pytest.mark.parametrize("width", [1440, 420])
    def test_it_fits_the_width_without_scrolling_sideways(self, browser, gateway, width, shots):
        room = room_at(browser, gateway, width)
        try:
            layout = room.layout()
            assert layout["scrollW"] <= layout["innerW"] + 1, (
                f"the page is {layout['scrollW']}px wide in a {layout['innerW']}px window"
            )
            field = layout["inputs"][0]["box"]
            assert field["y"] + field["h"] <= layout["innerH"], "the input line is below the fold"
            assert layout["systems"]["box"]["y"] >= 0, "the Systems control is off-screen"
            room.ask("tell me something")
            answer = room.wait_for_answer(_room_model.ANSWER_TEXT, timeout_ms=25000)
            assert _room_model.ANSWER_TEXT in answer, f"no answer at {width}px: {answer[:200]!r}"
            after = room.layout()
            assert after["scrollW"] <= after["innerW"] + 1, "a full exchange pushed the page sideways"
            room.page.screenshot(path=str(shots / f"room-answer-{width}.png"))
        finally:
            room.close()

    @pytest.mark.parametrize("width", [1440, 420])
    def test_the_privacy_footer_is_readable_in_full(self, browser, gateway, width, shots):
        """A sentence that says the words left the machine is not cut in half.

        Two moments are measured: the footer the room sets by itself, and the
        longest line the product can put there (a model name plus the hosted
        sentence), which is the exact shape the cold trial found clipped.
        """
        room = room_at(browser, gateway, width)
        measure = """() => {
            const el = document.querySelector('#under');
            const cs = getComputedStyle(el);
            const line = parseFloat(cs.lineHeight) || 15;
            const r = el.getBoundingClientRect();
            return {
              text: (el.textContent || '').trim(),
              scrollW: el.scrollWidth, clientW: el.clientWidth,
              lines: Math.round((r.height / line) * 10) / 10,
              docW: document.documentElement.scrollWidth, winW: window.innerWidth,
              left: r.left, right: r.right, win: window.innerWidth
            };
        }"""
        try:
            room.ask("tell me something")
            room.wait_for_answer(_room_model.ANSWER_TEXT, timeout_ms=25000)
            # The footer is written when the turn settles, which is after the
            # last token: wait for that, then measure what a person would read.
            room.page.wait_for_function(
                "() => (document.querySelector('#under').textContent || '').trim().length > 0",
                timeout=15000,
            )
            seen = room.page.evaluate(measure)
            assert seen["text"], "the footer says nothing about the model"
            assert "\u2026" not in seen["text"], f"the footer is truncated: {seen['text']!r}"

            worst = "pooled/pooled-model \u00b7 words leave this machine through your pooled gateway"
            room.page.evaluate("(t) => { document.querySelector('#under').textContent = t; }", worst)
            room.page.wait_for_timeout(120)
            measured = room.page.evaluate(measure)
            assert measured["text"] == worst
            assert "\u2026" not in measured["text"]
            assert measured["scrollW"] <= measured["clientW"] + 1, (
                f"the footer is {measured['scrollW']}px wide in {measured['clientW']}px at {width}px"
            )
            assert measured["lines"] <= 2, f"the footer takes {measured['lines']} lines at {width}px"
            assert measured["docW"] <= measured["winW"] + 1, "the footer pushed the page sideways"
            assert measured["left"] >= 0 and measured["right"] <= measured["win"] + 1
            room.page.screenshot(path=str(shots / f"room-footer-{width}.png"))
        finally:
            room.close()


class TestFirstContact:
    """The first "what can you help me with?" is the product's answer, not the model's.

    The cold trial's first answer was a twenty-line tool inventory ending
    "Everything stays local unless you explicitly use a remote model/API" while
    the footer said the words left through the pooled gateway. The card is now
    four measured facts and the resolver's own sentence, and the model is not
    called at all.
    """

    @pytest.mark.parametrize("width", [1440, 420])
    def test_the_first_answer_is_four_facts_and_the_route(self, browser, gateway, width, shots):
        room = room_at(browser, gateway, width)
        try:
            before = len(_room_model.REQUESTS)
            room.ask("Hello. What can you help me with?")
            room.page.wait_for_selector("#thread .first-look", timeout=60000)
            room.page.wait_for_function(
                """() => document.querySelectorAll('#thread .first-look-row').length === 4
                    && (document.querySelector('#thread .first-look-privacy') || {}).textContent.trim().length > 0""",
                timeout=60000,
            )
            card = room.page.inner_text("#thread .first-look")
            rows = room.page.evaluate(
                "() => [...document.querySelectorAll('#thread .first-look-row')].map((row) => row.innerText.trim())"
            )
            privacy = room.page.inner_text("#thread .first-look-privacy").strip()
            footer = room.page.inner_text("#under").strip()
            assert len(rows) == 4, f"{len(rows)} capability rows on first contact: {rows}"
            assert rows[0].upper().startswith("ANSWER") and "on this machine" in rows[0], rows
            assert privacy == "Answers stay on this machine.", privacy
            assert footer == "answers stay on this machine", footer
            assert len(_room_model.REQUESTS) == before, "the first answer called a model"
            for jargon in ("SQLite", "skill_use", "embeddings", "stays local"):
                assert jargon not in card, f"the first answer still says {jargon!r}: {card[:300]}"
            layout = room.layout()
            assert layout["scrollW"] <= layout["innerW"] + 1, (
                f"the first answer is {layout['scrollW']}px wide in a {layout['innerW']}px window"
            )
            room.page.screenshot(path=str(shots / f"first-contact-{width}.png"))
        finally:
            room.close()

    @pytest.mark.parametrize("width", [1440, 420])
    def test_everything_opens_every_family_with_its_fix(self, browser, gateway, width, shots):
        room = room_at(browser, gateway, width)
        try:
            room.ask("what can you do?")
            room.page.wait_for_selector("#thread .first-look-more summary", timeout=60000)
            assert room.page.inner_text("#thread .first-look-more summary").strip().upper() == "EVERYTHING"
            room.page.click("#thread .first-look-more summary")
            room.page.wait_for_selector("#thread .first-look-all", timeout=60000)
            inventory = room.page.inner_text("#thread .first-look-all")
            assert "tools registered on this machine" in inventory
            assert "Full inventory" in inventory
            room.page.wait_for_selector("#thread .first-look-cap", timeout=60000)
            caps = room.page.evaluate(
                "() => [...document.querySelectorAll('#thread .first-look-cap')].map((row) => row.innerText.trim())"
            )
            names = " | ".join(caps).lower()
            for family in (
                "files",
                "commands",
                "web and research",
                "memory and skills",
                "missions and subagents",
                "browser automation",
                "desktop control",
                "voice transcription",
            ):
                assert family in names, f"{family} disappeared from Everything: {names}"
            # The list is the doctor's answer, never a promise: an unavailable
            # family carries the command that fixes it.
            unavailable = room.page.evaluate(
                "() => [...document.querySelectorAll('#thread .first-look-cap[data-state=\"off\"]')].map((row) => row.innerText.trim())"
            )
            for row in unavailable:
                assert "—" in row or "not available" in row.lower(), row
            layout = room.layout()
            assert layout["scrollW"] <= layout["innerW"] + 1, "Everything pushed the page sideways"
            room.page.screenshot(path=str(shots / f"first-contact-everything-{width}.png"))
        finally:
            room.close()


class TestTheConversationIsThePage:
    def test_a_typed_message_streams_an_answer(self, browser, gateway):
        room = room_at(browser, gateway, 1440)
        try:
            room.ask("tell me something")
            text = room.wait_for_answer(_room_model.ANSWER_TEXT)
            assert _room_model.ANSWER_TEXT in text, f"the answer never arrived: {text[:200]!r}"
            assert room.page.evaluate("() => document.querySelectorAll('#thread .exchange').length") == 1
            assert room.page.evaluate("() => document.querySelector('#thread .said').innerText").strip()
        finally:
            room.close()

    def test_stop_is_reachable_while_a_turn_runs(self, browser, gateway):
        _room_model.SLOW_MS = 4000
        room = room_at(browser, gateway, 1440)
        try:
            room.ask("say something slow")
            room.page.wait_for_timeout(700)
            mode = room.page.evaluate(
                """() => { const b = document.querySelector('#go');
                    return { mode: b.dataset.mode, text: b.innerText.trim(), visible: b.getBoundingClientRect().height > 0 }; }"""
            )
            assert mode["visible"], "the stop button is not reachable mid-turn"
            assert mode["mode"] == "stop" and mode["text"].lower() == "stop", mode
            room.page.click("#go")
            room.page.wait_for_timeout(1200)
            state = room.page.evaluate(
                "() => ({ mode: document.querySelector('#go').dataset.mode, reply: (document.querySelector('#thread .reply') || {}).innerText })"
            )
            assert state["mode"] == "send", "the line did not come back after Stop"
            assert "Stopped" in (state["reply"] or "") or "took" in (state["reply"] or ""), state
        finally:
            _room_model.SLOW_MS = 0
            room.close()

    def test_a_failed_stream_falls_back_to_the_stored_result(self, browser, gateway):
        """G7's lesson: the run stream is a live channel, not the record."""
        room = room_at(browser, gateway, 1440)

        def trim_to_nothing(route):
            response = route.fetch()
            headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
            route.fulfill(status=response.status, headers=headers, body='event: run_finished\ndata: {"status":"finished"}\n\n')

        room.page.route("**/stream/command", trim_to_nothing)
        try:
            room.ask("tell me something")
            text = room.wait_for_answer(_room_model.ANSWER_TEXT, timeout_ms=30000)
            assert _room_model.ANSWER_TEXT in text, f"the stored answer was not recovered: {text[:200]!r}"
        finally:
            room.close()

    def test_an_approval_is_one_inline_card_not_a_modal(self, browser, gateway):
        room = room_at(browser, gateway, 1440)
        posted: list[str] = []
        room.page.on("request", lambda req: posted.append(req.url) if "/permissions/pending/resolve" in req.url else None)
        room.page.route(
            "**/permissions/pending/resolve",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "success": True,
                        "id": "approval_test",
                        "retry": {"success": True, "result": {"ok": True, "output": "renamed 14 files"}},
                    }
                ),
            ),
        )

        def stream_an_approval(route):
            body = (
                'event: approval_required\ndata: {"data":{"tool":"write_file","approval_request":'
                '{"id":"approval_test","title":"Approve write_file","tool":"write_file",'
                '"suggested_purpose":"It wants to rename 14 screenshots on your Desktop.",'
                '"suggested_resources":["C:\\\\Users\\\\rishi\\\\Desktop"]}}}\n\n'
                'event: run_finished\ndata: {"status":"finished"}\n\n'
            )
            route.fulfill(status=200, content_type="text/event-stream", body=body)

        room.page.route("**/stream/command", stream_an_approval)
        try:
            room.ask("rename my screenshots")
            room.page.wait_for_selector("#thread .card-inline", timeout=15000)
            in_thread = room.page.evaluate("() => !!document.querySelector('#thread .card-inline')")
            assert in_thread, "the approval is not inside the conversation"
            assert (
                room.page.evaluate("() => document.querySelectorAll('dialog[open], [role=dialog][aria-hidden=false]').length")
                == 0
            ), "the approval opened a modal"
            assert "rename 14 screenshots" in room.page.inner_text("#thread .card-inline")
            room.page.click("#thread .card-inline button:has-text('Approve')")
            room.page.wait_for_timeout(600)
            assert any("/permissions/pending/resolve" in u for u in posted), "Approve never reached the approval endpoint"
            assert room.page.evaluate("() => document.querySelector('#thread .card-inline').dataset.resolved") == "true"
        finally:
            room.close()


class TestSystemsStillReachesEverything:
    """The sheet answers what the room can do; the palette stays the index of
    every surface. Nothing the product had may become unreachable because the
    sheet stopped being a link list."""

    def test_the_palette_still_names_every_surface_the_product_had(self, browser, gateway):
        room = room_at(browser, gateway, 1440)
        try:
            room.page.keyboard.press("Control+p")
            room.page.wait_for_timeout(300)
            hrefs = room.page.evaluate(
                "() => [...document.querySelectorAll('#palette .palette-item')].map(a => a.getAttribute('href'))"
            )
            for tab, name in SURFACES:
                assert any(f"tab={tab}" in h for h in hrefs), f"{name} (/control?tab={tab}) has no door"
            for tab, name, href in EXTRA:
                assert href in hrefs, f"{name} has no door"
        finally:
            room.close()

    def test_the_sheet_answers_instead_of_listing_the_grid(self, browser, gateway, shots):
        room = room_at(browser, gateway, 1440)
        try:
            room.page.click("#systemsBtn")
            room.page.wait_for_timeout(300)
            assert room.page.evaluate("() => document.querySelector('#systems').open === true"), (
                "the Systems control opened nothing"
            )
            room.page.wait_for_selector("#systemsRows:not([hidden])", timeout=30000)
            rows = room.page.evaluate("() => document.querySelectorAll('#systemsRows .sheet-row').length")
            assert rows == 4, f"Systems lists {rows} rows instead of four answers"
            assert (
                room.page.evaluate("() => document.querySelectorAll('#systems #consolePanels, #systems .console-card').length")
                == 0
            ), "the panel grid rendered inside the Systems sheet"
            href = room.page.evaluate("() => document.querySelector('.sheet-diagnostics-link').getAttribute('href')")
            assert href == "/control?tab=systems", "Diagnostics no longer reaches the console"
            room.page.screenshot(path=str(shots / "systems-sheet-1440.png"))
        finally:
            room.close()

    @pytest.mark.parametrize("width", [1440, 420])
    def test_diagnostics_is_a_right_side_panel_that_keeps_close_in_reach(self, browser, gateway, width):
        """The Diagnostics panel slides in from the right edge at full height.

        Close lives in the pinned header and the control-room link in the pinned
        footer, so scrolling the body to the end - the case where the old centred
        dialog pushed Close off the screen - never hides either. Esc and a click
        on the dimmed room both put the room back as it was.
        """
        room = room_at(browser, gateway, width)
        try:
            page = room.page
            assert page.get_attribute("#controlRoomLink", "href") == "/control"
            page.click("#systemsBtn")
            page.wait_for_selector("#systemsRows:not([hidden])", timeout=30000)
            page.wait_for_timeout(300)
            box = page.evaluate(
                """() => { const s = document.querySelector('#systems').getBoundingClientRect();
                    return { left: s.left, right: s.right, top: s.top, bottom: s.bottom,
                             vw: window.innerWidth, vh: window.innerHeight }; }"""
            )
            assert abs(box["right"] - box["vw"]) <= 1, f"the panel is not docked to the right edge: {box}"
            assert box["left"] > 0 or width <= 420, f"the panel covers the whole screen at {width}px: {box}"
            assert box["top"] <= 1 and box["bottom"] >= box["vh"] - 1, f"the panel is not full height: {box}"

            page.evaluate("() => { const b = document.querySelector('#systemsBody'); b.scrollTop = b.scrollHeight; }")
            page.wait_for_timeout(150)
            close = page.evaluate(
                """() => { const r = document.querySelector('#systemsClose').getBoundingClientRect();
                    return { top: r.top, bottom: r.bottom, vh: window.innerHeight }; }"""
            )
            assert close["top"] >= 0 and close["bottom"] <= close["vh"] + 1, f"Close scrolled out of reach: {close}"
            link = page.evaluate(
                """() => { const a = document.querySelector('#sheetControlLink');
                    const r = a.getBoundingClientRect();
                    return { href: a.getAttribute('href'), top: r.top, bottom: r.bottom, vh: window.innerHeight }; }"""
            )
            assert link["href"] == "/control"
            assert link["top"] >= 0 and link["bottom"] <= link["vh"] + 1, f"the footer link scrolled away: {link}"

            if box["left"] > 0:
                # A click on the dimmed room (well left of the panel) closes it.
                page.mouse.click(12, 200)
                closed_by = "the backdrop click"
            else:
                # Phone: rover.css makes the sheet fill the screen, so there is
                # no dimmed room to click; the pinned Close button is the way back.
                page.click("#systemsClose")
                closed_by = "the pinned Close button"
            page.wait_for_timeout(250)
            assert page.evaluate("() => document.querySelector('#systems').open === false"), (
                f"{closed_by} did not close the panel"
            )
            assert page.evaluate("() => document.activeElement.id") == "systemsBtn"
        finally:
            room.close()

    def test_the_undo_journal_still_answers(self, gateway):
        import requests

        body = requests.get(gateway + "/api/v1/undo?limit=5", timeout=20).json()
        assert body.get("success") is True
        assert isinstance(body.get("entries"), list)
        page = requests.get(gateway + "/control?tab=safety", timeout=20)
        assert page.status_code == 200
        assert 'id="undoJournal"' in page.text, "the undo journal has no home in the control room"

    def test_every_tab_panel_still_exists_on_the_control_room(self, gateway):
        import requests

        html = requests.get(gateway + "/control", timeout=20).text
        for tab, name in SURFACES:
            assert f'data-tab="{tab}"' in html, f"the {name} tab is gone from /control"
            assert f'id="tab-{tab}"' in html, f"the {name} panel is gone from /control"
        # The door back to the room, so the deep surface is not a trap.
        assert 'id="roomLink"' in html

    def test_a_deep_link_lands_on_the_panel_it_names(self, browser, gateway):
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        try:
            page.goto(gateway + "/control?tab=safety#undoJournal", wait_until="load", timeout=60000)
            page.wait_for_timeout(1200)
            selected = page.evaluate(
                "() => (document.querySelector('nav [role=tab][aria-selected=true]') || {}).dataset?.tab || ''"
            )
            assert selected == "safety", f"deep link selected {selected!r}"
            assert page.evaluate("() => document.querySelector('#tab-safety').hidden === false")
        finally:
            context.close()


class TestKeyboardFirst:
    def test_ctrl_p_opens_the_palette_and_esc_closes_it(self, browser, gateway):
        room = room_at(browser, gateway, 1440)
        try:
            room.page.keyboard.press("Control+p")
            room.page.wait_for_timeout(300)
            assert room.page.evaluate("() => document.querySelector('#palette').classList.contains('open')")
            items = room.page.evaluate(
                "() => [...document.querySelectorAll('#palette .palette-item')].map(a => a.innerText.trim())"
            )
            assert len(items) == len(SURFACES) + len(EXTRA) + 2, f"the palette lists {len(items)} destinations"
            for _tab, name in SURFACES:
                assert any(name in item for item in items), f"{name} is missing from the palette"
            for action in ("Save transcript", "New conversation"):
                assert any(action in item for item in items), f"{action} is missing from the palette"
            room.page.keyboard.press("Escape")
            room.page.wait_for_timeout(250)
            assert room.page.evaluate("() => !document.querySelector('#palette').classList.contains('open')"), (
                "Esc did not close the palette"
            )
            focused = room.page.evaluate("() => document.activeElement.id")
            assert focused in ("systemsBtn", "say"), f"focus went to {focused!r} after closing the palette"
        finally:
            room.close()

    def test_esc_closes_the_systems_sheet(self, browser, gateway):
        room = room_at(browser, gateway, 1440)
        try:
            room.page.click("#systemsBtn")
            room.page.wait_for_timeout(250)
            assert room.page.evaluate("() => document.querySelector('#systems').open === true")
            room.page.keyboard.press("Escape")
            room.page.wait_for_timeout(250)
            assert room.page.evaluate("() => document.querySelector('#systems').open === false")
        finally:
            room.close()

    #: The order a person meets the controls: top to bottom, then left to right
    #: along the dock. The skip link first (it jumps the chrome), then the
    #: header's two quiet doors - the control room link, then the Diagnostics
    #: panel button - then the microphone and the live-call button (which sit
    #: to the left of the input line on screen, so they come before it), then
    #: the input and Send. Nothing before the live rail sets tabindex, so that
    #: part is the DOM order exactly. The live rail follows the dock: its
    #: recent activity list is an explicit
    #: keyboard stop (tabindex="0") so a keyboard can scroll older rows even
    #: before the list overflows, then its three links (open the browser, the
    #: approvals, the goals). Its embedded browser iframe is a view, not a
    #: stop: it is marked tabindex="-1" on purpose, because Tab walking into a
    #: second page inside the room would trap the walk.
    FOCUS_ORDER = ["skipToInput", "themeToggle", "controlRoomLink", "systemsBtn", "mic", "call", "say", "go",
                   "liveFeed", "openBrowserLink", "liveApprovalsLink", "liveGoalsLink"]

    def test_tab_order_follows_the_screen(self, browser, gateway):
        """Tab from the top of the page; the walk is exactly ``FOCUS_ORDER``.

        The walk runs until it closes the cycle back at the skip link, so a
        control inserted anywhere — before the microphone, or after Send — fails
        here instead of hiding behind a prefix comparison.

        A microphone that cannot open keeps its place in the order rather than
        skipping out of it. It stays focusable because its label and title are
        how it says what is missing ("voice needs …", the one command that
        installs it), and because the room's keyboard shape should not change
        with what this particular machine happens to have installed. The check
        below proves the disabled path still explains itself.
        """
        room = room_at(browser, gateway, 1440)
        try:
            page = room.page
            page.evaluate("() => document.activeElement && document.activeElement.blur()")
            # Chrome resumes tabbing from whatever last held focus (the input,
            # by autofocus), so walk forward to the top of the page first.
            for _ in range(16):
                page.keyboard.press("Tab")
                if page.evaluate("() => (document.activeElement && document.activeElement.id) || ''") == "skipToInput":
                    break
            else:
                pytest.fail("the skip link never came up: the top of the page is not first in the tab order")

            walked = ["skipToInput"]
            for _ in range(12):
                page.keyboard.press("Tab")
                active = page.evaluate("() => { const a = document.activeElement; return a ? (a.id || a.tagName) : 'none'; }")
                if active == "skipToInput":
                    break
                if active != "BODY":
                    walked.append(active)
            assert walked == self.FOCUS_ORDER, f"the tab walk is {walked}"

            mic = page.evaluate(
                "() => { const m = document.querySelector('#mic');"
                " return { disabled: m.getAttribute('aria-disabled'), title: (m.title || '').trim() }; }"
            )
            if mic["disabled"] == "true":
                assert mic["title"], "a microphone that cannot open must say why, not just refuse"
                page.focus("#mic")
                page.keyboard.press("Space")
                page.wait_for_timeout(150)
                said = page.evaluate("() => (document.querySelector('#under').innerText || '').trim()")
                assert "voice needs" in said, f"a disabled microphone answered {said!r} instead of naming the gap"
        finally:
            room.close()

    def test_every_control_shows_a_focus_ring(self, browser, gateway):
        room = room_at(browser, gateway, 1440)
        try:
            room.page.evaluate("() => document.activeElement && document.activeElement.blur()")
            for target in ("systemsBtn", "say", "go"):
                reached = False
                # A full cycle is 11 controls plus the browser's own BODY stop;
                # the live rail sits between Send and the top, so 8 was too few.
                for _ in range(16):
                    room.page.keyboard.press("Tab")
                    if room.page.evaluate("() => document.activeElement.id") == target:
                        reached = True
                        break
                assert reached, f"{target} cannot be reached with Tab"
                if target == "say":
                    # The input sits inside the line; the line is what lights up.
                    ring = room.page.evaluate(
                        """() => { const cs = getComputedStyle(document.querySelector('.line'));
                            return { shadow: cs.boxShadow, border: cs.borderTopColor }; }"""
                    )
                    assert ring["shadow"] and ring["shadow"] != "none", "the input line shows no focus indication"
                    continue
                outline = room.page.evaluate(
                    """(sel) => { const cs = getComputedStyle(document.getElementById(sel));
                        return { style: cs.outlineStyle, width: parseFloat(cs.outlineWidth) || 0 }; }""",
                    target,
                )
                assert outline["style"] != "none" and outline["width"] > 0, f"{target} has no focus ring: {outline}"
        finally:
            room.close()


def test_the_room_hears_you_before_the_model_answers(browser, gateway):
    """The room shows it heard the person while the model is still thinking.

    The stub waits 1.5 s before its first token. In that window the reply line
    must already say one calm word, timed from the Enter keypress in the page —
    not from a Python round-trip, so the number is the one a person's eye sees.
    """
    _room_model.FIRST_MS = 1500
    room = room_at(browser, gateway, 1440)
    room.page.evaluate(
        """() => {
            window.__roomProbe = {t0: 0, ack: null, ack_text: '', last: '', last_at: null};
            document.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && e.target && e.target.id === 'say' && !window.__roomProbe.t0) {
                    window.__roomProbe.t0 = performance.now();
                }
            }, true);
            const scan = () => {
                const reply = document.querySelector('#thread .exchange:last-child .reply');
                if (!reply) return;
                const text = reply.textContent || '';
                const at = performance.now() - (window.__roomProbe.t0 || performance.now());
                if (text && window.__roomProbe.ack === null) {
                    window.__roomProbe.ack = Math.round(at);
                    window.__roomProbe.ack_text = text;
                }
                if (text !== window.__roomProbe.last) {
                    window.__roomProbe.last = text;
                    window.__roomProbe.last_at = Math.round(at);
                }
            };
            new MutationObserver(scan).observe(document.querySelector('#thread'), {
                childList: true, subtree: true, characterData: true
            });
        }"""
    )
    try:
        room.ask("what is 17 times 23")
        room.page.wait_for_function("() => window.__roomProbe.ack !== null", timeout=1500)
        heard = room.page.evaluate("() => window.__roomProbe")
        assert heard["ack"] is not None and heard["ack"] < 300, f"the room took {heard['ack']} ms to show it heard"
        assert heard["ack_text"].strip() == "On it.", heard
        assert heard["ack"] < 1500, "the acknowledgement waited for the model instead of preceding it"
        text = room.wait_for_answer(_room_model.ANSWER_TEXT, timeout_ms=30000)
        assert _room_model.ANSWER_TEXT in text, f"the answer never completed: {text[:200]!r}"
        final = room.page.evaluate(
            """() => { const r = document.querySelector('#thread .exchange:last-child .reply');
                 return { text: r.textContent, streaming: r.dataset.streaming, ack: r.dataset.ack || '' }; }"""
        )
        assert final["streaming"] == "false"
        assert final["ack"] != "true", "the acknowledgement was never replaced by the answer"
        assert final["text"].startswith(_room_model.ANSWER_TEXT[:18])
    finally:
        _room_model.FIRST_MS = 0
        room.close()
