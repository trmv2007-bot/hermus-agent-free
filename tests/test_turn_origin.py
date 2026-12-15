"""A turn that came from the network cannot make the rover click.

#161 refused the *routes* that press, move or drag when the caller's peer is not
this machine. It left the other half open: a chat turn creates its tool calls
inside the gateway process, so a stranger who reaches the room and types "click
the Start button" makes the model emit a click with no idea who asked.

These tests prove the turn carries its origin and the pointer tools refuse on it.
They talk to a real socket bound on ``0.0.0.0`` and reach it over this machine's
LAN address, so the peer the gateway sees is a genuine non-loopback address, not
a test client's fiction. No pointer is ever moved: the controller's pointer
methods are replaced by a recorder that proves whether they were entered at all,
and the desktop approval gate is opened because these tests measure the origin,
not the approval card.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from core.agent import RoverAgent
from core.computer.controller import ComputerActionController
from core.config import config
from core.llm import LLMResponse
from core.permissions import permission_manager
from core.turn_origin import TurnOrigin, carry_origin, pointer_refusal, turn_from, turn_origin
from gateway.middleware import TurnOriginMiddleware

CLICK = {"action": "click", "args": {"x": 400, "y": 300}}


def _lan_address() -> str:
    """This machine's address on the network, without sending a packet."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 53))
        return str(sock.getsockname()[0])
    finally:
        sock.close()


def _last_tool_text(messages) -> str:
    """What the loop fed back after the tool call — the text a model answers from."""
    for message in reversed(list(messages or [])):
        content = str((message or {}).get("content") or "") if isinstance(message, dict) else ""
        if " returned:" in content:
            return content[:1500]
    return ""


class _ModelThatAsksToClick:
    """First step: a pointer tool call. Second: report what the tool said."""

    provider = "fake"
    model_name = "fake"
    last_tools_disabled_reason = None

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse("", tool_calls=[{"name": "computer_action", "arguments": dict(CLICK)}])
        return LLMResponse(_last_tool_text(messages) or "no tool result")


class _ModelThatOnlyTalks:
    provider = "fake"
    model_name = "fake"
    last_tools_disabled_reason = None

    def chat(self, messages, tools=None, **kwargs):
        return LLMResponse("It is 3:40 PM on this PC.")


def _agent(model) -> RoverAgent:
    agent = RoverAgent(model="ollama/fake", mode="agent")
    agent.llm = model
    agent.max_steps = 4
    return agent


@pytest.fixture()
def pointer(monkeypatch) -> list[str]:
    """Stand in front of every pointer call and record it instead of making it."""
    entered: list[str] = []

    def record(action: str):
        def _call(self, *args, **kwargs):
            entered.append(action)
            return {"ok": True, "action": action, "backend": "recorder"}

        return _call

    monkeypatch.setattr(
        ComputerActionController, "backend_capability", lambda self: {"available": True, "reason": "", "backend": "recorder"}
    )
    for name in ("move_mouse", "click", "double_click", "right_click", "scroll"):
        monkeypatch.setattr(ComputerActionController, name, record(name))
    return entered


@pytest.fixture()
def desktop_approved(monkeypatch):
    """Open the desktop approval gate: these tests are about the turn's origin."""
    monkeypatch.setattr(
        permission_manager,
        "check",
        lambda tool_name, agent=None, args=None: {"decision": "allow", "risk": "gui", "default": "allow", "immutable": False},
    )
    monkeypatch.setattr(config, "think_enabled", False)
    monkeypatch.setattr(config, "router2_enabled", False)


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(TurnOriginMiddleware)

    @app.get("/origin")
    async def origin() -> dict:
        return turn_origin().as_dict()

    @app.post("/turn")
    async def turn(payload: dict) -> dict:
        text = str(payload.get("text") or "")
        model = _ModelThatAsksToClick() if payload.get("click") else _ModelThatOnlyTalks()
        # The same `asyncio.to_thread` hop the inline /command turn takes: the
        # turn runs on a worker thread and must still see the request's origin.
        result = await asyncio.to_thread(_run_turn, _agent(model), text)
        return {"response": str(result.get("response") or ""), "origin": turn_origin().as_dict()}

    return app


def _run_turn(agent: RoverAgent, text: str) -> dict:
    return agent.chat(text, stream=False)


@pytest.fixture()
def live():
    """A scratch gateway bound on 0.0.0.0, reachable over this machine's LAN address."""
    address = _lan_address()
    if address.startswith("127."):
        pytest.skip("this machine has no non-loopback address to reach it over")

    server = uvicorn.Server(uvicorn.Config(_app(), host="0.0.0.0", port=0, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, name="turn-origin-gateway", daemon=True)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline and not (server.started and getattr(server, "servers", None)):
        time.sleep(0.05)
    if not server.started:
        server.should_exit = True
        thread.join(timeout=5)
        pytest.fail("the scratch gateway never started")
    try:
        port = int(server.servers[0].sockets[0].getsockname()[1])
        yield address, port
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        assert not thread.is_alive(), "the scratch gateway outlived its test"


def test_a_lan_turn_that_asks_for_a_click_never_enters_the_pointer(live, pointer, desktop_approved):
    address, port = live
    answer = httpx.post(f"http://{address}:{port}/turn", json={"text": "click the Start button", "click": True}, timeout=60)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert pointer == [], "a turn from the network must never enter the pointer code"
    assert body["origin"] == {"peer": address, "channel": "http"}, "the turn carries a real non-loopback peer"

    sentence = body["response"]
    assert "local-only" in sentence, f"the person is told the reason: {sentence}"
    assert address in sentence, "the refusal names where the turn came from"
    assert "rover presence cursor click" in sentence, "the refusal names the fix"


def test_a_loopback_turn_that_asks_for_a_click_performs(live, pointer, desktop_approved):
    _, port = live
    answer = httpx.post(f"http://127.0.0.1:{port}/turn", json={"text": "click the Start button", "click": True}, timeout=60)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["origin"] == {"peer": "127.0.0.1", "channel": "http"}
    assert pointer == ["click"], "a turn on this machine still clicks"
    assert "local-only" not in body["response"], body["response"]


def test_an_ordinary_lan_question_still_answers(live, pointer):
    address, port = live
    answer = httpx.post(f"http://{address}:{port}/turn", json={"text": "what time is it?"}, timeout=60)

    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["response"] == "It is 3:40 PM on this PC."
    assert pointer == [], "a question never touches the pointer"
    assert body["origin"]["peer"] == address


def test_a_queued_turn_keeps_the_origin_of_the_request_that_queued_it(tmp_path):
    """A queued turn outlives its request, so the origin travels in the job."""
    from gateway.queue import JobQueue

    seen: list[dict] = []
    refusals: list[str | None] = []

    async def main():
        queue = JobQueue(workers=1, maxsize=10, default_timeout=15, persist=str(tmp_path / "jobs.jsonl"))

        def handler(ctx):
            seen.append(turn_origin().as_dict())
            refusals.append(pointer_refusal("computer_action", {"action": "click"}))
            return {"ok": True}

        queue.register("turn.origin", handler)
        await queue.start()
        with turn_from(TurnOrigin(peer="192.168.1.57", channel="http")):
            job = queue.submit("turn.origin", {"text": "click the Start button"}, session_key="lan")
            assert job.origin == {"peer": "192.168.1.57", "channel": "http"}
        deadline = time.time() + 15
        while time.time() < deadline and queue.status()["by_status"].get("succeeded", 0) < 1:
            await asyncio.sleep(0.05)
        await queue.stop()

    asyncio.run(main())

    assert seen == [{"peer": "192.168.1.57", "channel": "http"}], "the worker runs the turn as the device that asked"
    assert refusals and refusals[0] and "local-only" in refusals[0], "and the pointer is refused inside it"


def test_a_thread_pool_does_not_forget_the_origin():
    """A pool thread inherits nothing; the wrapped call carries the turn."""
    from concurrent.futures import ThreadPoolExecutor

    with turn_from(TurnOrigin(peer="192.168.1.57", channel="http")):
        with ThreadPoolExecutor(max_workers=1) as pool:
            carried = pool.submit(carry_origin(turn_origin)).result()
            unwrapped = pool.submit(turn_origin).result()

    assert carried.peer == "192.168.1.57", "work a turn hands to a pool keeps its origin"
    assert unwrapped.local is True, "and without the wrapper a pool thread reads as this machine"


def test_the_origin_is_local_when_no_request_started_the_turn():
    # A CLI invocation, a scheduled job or a mission: no peer, and this machine.
    assert TurnOrigin().local is True
    assert TurnOrigin(peer=None, channel="cli").local is True
    for local in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost"):
        assert TurnOrigin(peer=local).local is True, local
    assert TurnOrigin(peer="192.168.1.57").local is False
