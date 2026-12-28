"""The first hour, proved in a browser: a typed question gets its answer.

This is the regression test for the defect that made ROVER feel dead — a
person typed a question into the Control Room and never saw an answer, because
one synchronous handler froze the gateway while fourteen pollers queued behind
Chrome's six sockets per host.

It boots a real gateway (isolated ``ROVER_HOME``, a local OpenAI-compatible
model stub, no network, no paid API), drives the real Room page at
``/companion`` with Playwright, and asserts what a person feels:

1. the answer to a typed question appears in the conversation;
2. after ten idle seconds no request is still open after a second;
3. the first screen finishes its own work and leaves the turn a socket;
4. the page sends nothing while it sits idle (the Room does not poll), and
   a page load never triggers the doctor or the engine probe.

The two durations that used to be here — five seconds for an answer, 300ms per
first-screen request — measured the machine. On this PC, under a sibling
thread's GPU benchmark, ``/api/v1/console/state`` took 364ms while the server
had answered it in milliseconds, and the same bars fail identically on the
previous ``main``. The defect they were written for is a shape, not a duration:
fourteen pollers held Chrome's six sockets, so the command queued behind them
for 49.8 seconds. The shape is asserted directly — how many requests are open
when the command is submitted — and the measured milliseconds are printed to
the log on every run, so the number is still visible to a person without the
suite deciding pass or fail by it.

What changed with the Room (``/companion``): the legacy Control Room dashboard
(and its ``#command`` / ``#transcriptBody .msg.rover`` markup) is gone. The
Room's conversation is ``#thread .exchange`` with the answer in
``#thread .exchange .reply``, the input is ``#say`` inside ``#line`` (Enter or
``#go`` submits), and a typed turn is ``POST /stream/command`` streamed back
into that reply. Its live rail holds one long-lived WebSocket
(``/dashboard/events``, plus one inside the embedded browser frame); those
connections are the room's own event stream, not queued HTTP work, so the
open-request and in-flight counts exclude WebSocket handshakes while still
counting every open HTTP request.

The model is the local OpenAI-compatible stub used by ``test_room.py``
(``_room_model``): ``mock/mock`` is treated by the Room as a *stub* (it shows
"no model is reachable" and never sends a model call), so pinning
``ollama/room-test:1b`` to this suite's own stub is what makes the typed turn
travel the real agent loop, over loopback only, with nothing billed.

Chromium is optional. Without Playwright or a browser these tests skip with that
reason instead of failing the suite — CI's main job installs neither.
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

try:  # pytest imports this file as `browser.test_first_answer`
    from browser import _room_model
except ImportError:  # pragma: no cover - direct module import
    import _room_model  # type: ignore[no-redef]

from _real_home_guard import temp_home

ROOT = Path(__file__).resolve().parent.parent.parent

pytestmark = pytest.mark.browser

#: A turn has to reach the conversation. This is a liveness bound — the same
#: 120 seconds that bounds a cold gateway boot below — not a claim about how
#: fast this PC is; the measured value is printed and asserted only against it.
ANSWER_BOUND_S = 120

#: One first-screen request may not sit longer than this. Ten seconds against a
#: loopback server is a wedge, not a loaded machine: the request that failed the
#: old 300ms bar took 364ms and the server had answered it in a few
#: milliseconds. The bound is generous on purpose and states what it means.
FIRST_SCREEN_BOUND_S = 10
#: The window after navigation that belongs to the first screen; after it, the
#: idle stream and the command's own traffic are expected.
FIRST_SCREEN_WINDOW_S = 3.0

#: How many requests may still be open when the question is submitted. The room
#: legitimately has one in flight (its own state refresh); a crowd is the defect.
INFLIGHT_AT_SUBMIT = 2

BOOT_TIMEOUT_S = 120

#: The Room is three clients on one page: the Room itself, the live rail, and
#: the embedded browser frame. Measured on this checkout in the first 3s:
#: 33 main-frame requests (document + 3 stylesheets + 2 fonts + 2 scripts + the
#: Room's own load reads + the rail's one refresh of 6 routes + its initial
#: activity read) and 9 from the embedded /browse frame = 42 total for 26
#: distinct routes. The legacy storm was 50+ from 14 pollers, which would add
#: at least 14 more requests every second to this window (42+ extra in 3s);
#: 60 therefore still fails a poller storm while fitting the real page.
STORM_REQUEST_BOUND = 60

#: Requests allowed during the 10s idle window between the first screen and the
#: typed question. The Room has no polling at rest (measured: 0); the legacy
#: fourteen pollers hammered the gateway through this whole window.
IDLE_REQUEST_BOUND = 2

#: A plain question that is NOT a first-contact greeting (the Room answers
#: "hi" / "what can you do?" from its own capability card without calling a
#: model). This one must travel the real turn: POST /stream/command -> model.
QUESTION = "What is two plus two?"

#: CDP request type for a WebSocket handshake. A WebSocket never fires
#: loadingFinished while it is open, so it must not be mistaken for a request
#: left hanging: it is the room's expected event stream.
WS_TYPE = "WebSocket"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_until_warm(base: str) -> dict:
    import requests

    deadline = time.time() + BOOT_TIMEOUT_S
    last: dict = {}
    while time.time() < deadline:
        try:
            body = requests.get(base + "/readyz", timeout=5).json()
            last = body
            warmup = body.get("warmup") or (body.get("details") or {}).get("warmup") or {}
            if body.get("status") == "ready" and warmup.get("state") == "warm":
                return body
        except Exception:  # noqa: BLE001 - the gateway is still booting
            pass
        time.sleep(0.5)
    raise AssertionError(f"gateway never reported a warm first screen: {last}")


@pytest.fixture(scope="module")
def local_model():
    """A local model on a port this suite owns, so the Room talks to a real brain.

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
    """A real gateway on a free port, with nothing of the person's on disk."""
    playwright = pytest.importorskip("playwright.sync_api", reason="playwright not installed")
    try:
        with playwright.sync_playwright() as p:
            p.chromium.launch().close()
    except Exception as exc:  # noqa: BLE001 - no browser binary on this runner
        pytest.skip(f"chromium unavailable: {str(exc).splitlines()[0][:160]}")

    scratch = tmp_path_factory.mktemp("rover-first-hour")
    home = temp_home(tmp_path_factory, scratch / "home")
    data = temp_home(tmp_path_factory, scratch / "data")
    home.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    # Pin the Room's default model to the local stub. A web session resolves its
    # model through the canonical ModelGateway every turn; with no saved
    # preference the gateway re-ranks its catalog as it probes and can switch the
    # default to a hosted model mid-run, which reaches the network from a test.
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
            # native one.
            "ROVER_OLLAMA_NUM_CTX": "0",
            "ROVER_PROFILE": "fairy",
            "ROVER_NO_DOTENV": "1",
            "PYTHONPATH": str(ROOT),
        }
    )
    for key in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GROQ_API_KEY",
        "GOOGLE_API_KEY",
        "ROVER_GATEWAY_TOKEN",
    ):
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
        _wait_until_warm(base)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="module")
def trace(gateway, tmp_path_factory, local_model):
    """One instrumented Room load per module: request timings, then a question."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        cdp = context.new_cdp_session(page)
        cdp.send("Network.enable")

        origin = time.time()
        # requestId -> (started_at, url, request_type, method, frame_id)
        started: dict[str, tuple[float, str, str, str, str]] = {}
        records: list[dict] = []
        ws_ids: set[str] = set()
        main_frame: list[str] = []

        def on_ws_created(params: dict) -> None:
            ws_ids.add(params["requestId"])

        def on_sent(params: dict) -> None:
            req = params.get("request") or {}
            url = req.get("url", "")
            rid = params["requestId"]
            kind = params.get("type", "")
            frame_id = params.get("frameId", "")
            if rid in ws_ids or url.startswith("ws://") or url.startswith("wss://"):
                kind = WS_TYPE
            if kind == "Document" and url.rstrip("/").endswith("/companion") and not main_frame:
                main_frame.append(frame_id)
            started[rid] = (time.time() - origin, url, kind, req.get("method", "GET"), frame_id)

        def on_done(params: dict) -> None:
            began = started.pop(params["requestId"], None)
            if began is not None:
                records.append(
                    {
                        "at": began[0],
                        "ms": (time.time() - origin - began[0]) * 1000,
                        "url": began[1].replace(gateway, ""),
                        "type": began[2],
                        "method": began[3],
                        "frame": "main" if not main_frame or began[4] == main_frame[0] else "child",
                    }
                )

        cdp.on("Network.webSocketCreated", on_ws_created)
        cdp.on("Network.requestWillBeSent", on_sent)
        cdp.on("Network.loadingFinished", on_done)
        cdp.on("Network.loadingFailed", on_done)

        page.goto(gateway + "/companion", wait_until="load", timeout=60000)
        page.wait_for_timeout(10000)
        idle_at = time.time() - origin
        # A WebSocket handshake is deliberately long-lived (the room's live
        # rail and the embedded browser frame each hold one); anything else
        # still open after ten idle seconds is a hanging HTTP request.
        stuck = {
            rid: at[1]
            for rid, at in started.items()
            if at[2] != WS_TYPE and idle_at - at[0] > 1.0
        }
        first_screen = [record["ms"] for record in records if record["at"] <= FIRST_SCREEN_WINDOW_S]

        baseline = page.evaluate("() => document.querySelectorAll('#thread .exchange').length")
        model_requests_before = len(_room_model.REQUESTS)
        page.fill("#say", QUESTION)
        typed_at = time.time()
        page.press("#say", "Enter")
        submitted_at = typed_at - origin
        answer = ""
        while (time.time() - typed_at) < ANSWER_BOUND_S:
            page.wait_for_timeout(100)
            answer = page.evaluate(
                """(baseline) => {
                    const rows = [...document.querySelectorAll('#thread .exchange')];
                    if (rows.length <= baseline) return '';
                    const reply = rows[rows.length - 1].querySelector('.reply');
                    return reply ? (reply.innerText || '').trim() : '';
                }""",
                baseline,
            )
            if answer and len(answer) > 16:
                break
        answer_ms = (time.time() - typed_at) * 1000

        # The reply text can land a tick before the turn's SSE stream closes;
        # let POST /stream/command finish so it is in the record.
        post_deadline = time.time() + 10
        while time.time() < post_deadline and not any(
            r["method"] == "POST" and r["url"] == "/stream/command" and r["at"] >= submitted_at for r in records
        ):
            page.wait_for_timeout(100)

        # A request that began before the question was submitted and was still
        # open afterwards is one the turn had to queue behind. That count, not a
        # stopwatch, is what the old 300ms bar was really looking for. Count both
        # the HTTP requests that finished later and any still open at the end;
        # WebSocket handshakes are the room's event stream, not queued work.
        inflight_at_submit = sum(
            1
            for record in records
            if record["type"] != WS_TYPE and record["at"] <= submitted_at < record["at"] + record["ms"] / 1000.0
        ) + sum(
            1 for at in started.values() if at[2] != WS_TYPE and at[0] <= submitted_at
        )
        slowest = max(
            (record for record in records if record["at"] <= FIRST_SCREEN_WINDOW_S), key=lambda r: r["ms"], default=None
        )
        idle_requests = [r["url"] for r in records if FIRST_SCREEN_WINDOW_S < r["at"] <= submitted_at]
        first_screen_records = [r for r in records if r["at"] <= FIRST_SCREEN_WINDOW_S]
        main_first_screen = [r for r in first_screen_records if r["frame"] == "main"]
        child_first_screen = [r for r in first_screen_records if r["frame"] == "child"]
        turn_posts = [
            r for r in records if r["method"] == "POST" and r["url"] == "/stream/command" and r["at"] >= submitted_at
        ]
        # Shown by `pytest -s`, and by pytest's captured-output block on a
        # failure: the number a stopwatch would have judged is still reported.
        if slowest:
            print(
                f"\n[first answer] answer {answer_ms:.0f}ms (bound {ANSWER_BOUND_S}s); "
                f"first screen: slowest {slowest['ms']:.0f}ms {slowest['url']!r}, "
                f"{len(first_screen)} request(s) ({len(main_first_screen)} room, {len(child_first_screen)} embedded frame), "
                f"{len({r['url'].split('?')[0] for r in records})} distinct route(s); "
                f"{inflight_at_submit} request(s) in flight when the question was submitted; "
                f"{len(idle_requests)} request(s) during the 10s idle window: {idle_requests}"
            )
            print(f"[first answer] first-screen main-frame urls: {[r['url'] for r in main_first_screen]}")
            print(f"[first answer] first-screen child-frame urls: {[r['url'] for r in child_first_screen]}")
        else:
            print(f"\n[first answer] answer {answer_ms:.0f}ms; no first-screen requests observed")

        shot = os.environ.get("FIRST_ANSWER_SHOT")
        page.screenshot(path=str(Path(shot) if shot else tmp_path_factory.mktemp("shot") / "first-answer.png"))
        browser.close()

    return {
        "records": records,
        "first_screen": first_screen,
        "stuck": stuck,
        "answer": answer,
        "answer_ms": answer_ms,
        "slowest_first_screen": slowest,
        "inflight_at_submit": inflight_at_submit,
        "model_requests_before": model_requests_before,
        "model_requests": list(_room_model.REQUESTS),
        "idle_requests": idle_requests,
        "first_screen_main": main_first_screen,
        "first_screen_child": child_first_screen,
        "turn_posts": turn_posts,
    }


class TestFirstAnswer:
    def test_a_typed_question_is_answered_in_the_conversation(self, trace, local_model):
        """The turn has to land in the conversation. Nothing here is a speed claim.

        The old bar was five seconds and it failed on this PC at 5.2s while the
        product was answering in half a second, because a sibling thread's
        benchmark had the GPU. A stopwatch on a shared machine measures the
        machine. What a person needs is the answer, so this waits on that
        condition with a wide bound and reports what it actually measured.
        """
        assert trace["answer"], (
            f"waited {ANSWER_BOUND_S}s for a new #thread .exchange .reply after submitting "
            f"{QUESTION!r} and the conversation stayed empty"
        )
        # The answer is the local stub's, streamed through the real turn — not
        # a canned first-contact card or an error line.
        assert local_model.ANSWER_TEXT in trace["answer"], (
            f"the reply is not the local model's answer: {trace['answer'][:200]!r}"
        )
        assert trace["turn_posts"], (
            "the typed question did not open a turn on POST /stream/command; it was answered by a shortcut"
        )
        turn_requests = trace["model_requests"][trace["model_requests_before"] :]
        assert turn_requests, "the typed question never reached the local model stub"
        assert trace["answer_ms"] < ANSWER_BOUND_S * 1000, (
            f"waited {trace['answer_ms'] / 1000:.1f}s (bound {ANSWER_BOUND_S}s) for an answer and got: {trace['answer'][:200]!r}"
        )

    def test_nothing_is_left_hanging_after_ten_idle_seconds(self, trace):
        assert not trace["stuck"], f"{len(trace['stuck'])} request(s) still open after 10s idle: {trace['stuck']}"

    def test_the_first_screen_comes_back_and_leaves_the_turn_a_socket(self, trace):
        """The screen finishes its own work, and the turn does not queue behind it.

        This carried a 300ms bar per request. That is a measurement of the
        machine: ``/api/v1/console/state`` took 364ms here while the server had
        answered it in milliseconds. What the bar was written for is a shape —
        fourteen pollers holding Chrome's six sockets, the command waiting
        behind them for 49.8 seconds — so the shape is asserted instead.
        """
        assert trace["first_screen"], "no first-screen requests were observed"
        slowest = trace["slowest_first_screen"]
        assert slowest["ms"] < FIRST_SCREEN_BOUND_S * 1000, (
            f"one first-screen request took {slowest['ms'] / 1000:.1f}s ({slowest['url']}); "
            f"{FIRST_SCREEN_BOUND_S}s against a loopback server is a wedge, not a slow machine"
        )
        assert trace["inflight_at_submit"] <= INFLIGHT_AT_SUBMIT, (
            f"{trace['inflight_at_submit']} request(s) were still open when the question was submitted: "
            f"the turn queues behind them, which is the 49.8s defect this file exists for"
        )

    def test_the_first_screen_is_one_bundle_not_a_storm(self, trace):
        # A storm is what the old page did: 50+ from fourteen pollers. Only the
        # first-screen window counts for the bundle: the count is product assets
        # and must not include the turn's own requests, or adding one script to
        # the room reads as a storm. The old bound of 30 fitted the legacy
        # dashboard; the current Room loads three clients (Room, live rail,
        # embedded /browse frame) = 42 requests (33 room + 9 frame) in this
        # window, so the bound is STORM_REQUEST_BOUND (60) — still far below
        # what 14 pollers would produce here — and the sharper no-polling check
        # is the idle window below.
        first_screen = [record for record in trace["records"] if record["at"] <= FIRST_SCREEN_WINDOW_S]
        assert len(first_screen) < STORM_REQUEST_BOUND, (
            f"{len(first_screen)} first-screen requests is a storm: {[r['url'] for r in first_screen]}"
        )

    def test_the_room_does_not_poll_while_idle(self, trace):
        # The defect this file guards against was fourteen pollers hammering the
        # gateway. The Room asks for one thing on load and then only answers what
        # the person types (one WebSocket carries live events). Through the 10
        # idle seconds between the first screen and the question, measured: 0
        # HTTP requests. A reintroduced poller fails here first.
        assert len(trace["idle_requests"]) <= IDLE_REQUEST_BOUND, (
            f"{len(trace['idle_requests'])} request(s) were sent while the page sat idle for 10s: "
            f"{trace['idle_requests']}"
        )

    def test_diagnostics_were_not_requested(self, trace, gateway):
        """A page load must never trigger the doctor or the engine probe."""
        import requests

        requested = [record["url"] for record in trace["records"]] + [at[1].replace(gateway, "") for at in trace["stuck"].values()]
        probe_hits = [url for url in requested if url.startswith("/doctor") or url.startswith("/engine") or "/doctor/" in url or "/engine/" in url]
        assert not probe_hits, f"the Room's page load requested diagnostics: {probe_hits}"

        # The routes are still there, behind the door.
        assert requests.get(gateway + "/doctor/status", timeout=90).status_code == 200
