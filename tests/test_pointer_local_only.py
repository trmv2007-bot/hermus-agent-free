"""The pointer answers only on this machine.

A click is a different class of action from a chat message: a device that can
reach the port may talk to the room, never operate the mouse. Every route that
presses, moves or drags is judged by the peer address of the request (never by a
header), and the gateway token still applies on top of that.

No test here may move the real pointer: the takeover engine is replaced by a
recorder that proves whether it was entered at all.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from core import presence_cursor
from gateway import routes_computer, routes_presence_overlay
from gateway.context import POINTER_REFUSAL, pointer_security
from presence_app.bridge import reset_presence_bridge

LOCAL = ("127.0.0.1", 51000)
LAN = ("192.168.1.57", 51001)
TOKEN = "pointer-token-9f2"


class _Result:
    def as_dict(self) -> dict:
        return {"ok": True, "clicked": True}


class PointerRecorder:
    """Stands in for ``presence_cursor.takeover`` and records every entry."""

    def __init__(self) -> None:
        self.entered: list[tuple] = []

    def __call__(self, *args, **kwargs) -> _Result:
        self.entered.append((args, kwargs))
        return _Result()


@pytest.fixture(autouse=True)
def clean_bridge():
    reset_presence_bridge()
    yield
    reset_presence_bridge()


@pytest.fixture()
def pointer(monkeypatch) -> PointerRecorder:
    recorder = PointerRecorder()
    monkeypatch.setattr(presence_cursor, "takeover", recorder)
    return recorder


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(routes_presence_overlay.router)
    app.include_router(routes_computer.router)
    return app


def _client(peer: tuple[str, int]) -> TestClient:
    return TestClient(_app(), client=peer)


CLICK = {"action": "click", "x": 400.0, "y": 300.0}


# ------------------------------------------------------------- loopback works
def test_a_loopback_click_is_allowed_and_performs(pointer):
    response = _client(LOCAL).post("/api/presence/takeover", json=CLICK)

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "clicked": True}
    assert len(pointer.entered) == 1, "a local click must reach the pointer"
    assert pointer.entered[0][0][0] == "click"


def test_a_loopback_click_survives_a_dual_stack_peer(pointer):
    for peer in (("::1", 51000), ("::ffff:127.0.0.1", 51000)):
        response = _client(peer).post("/api/presence/takeover", json=CLICK)
        assert response.status_code == 200, f"{peer} is this machine: {response.text}"
    assert len(pointer.entered) == 2


# -------------------------------------------------------- the network refuses
def test_a_network_peer_is_refused_before_the_pointer_is_entered(pointer):
    response = _client(LAN).post("/api/presence/takeover", json=CLICK)

    assert response.status_code == 403
    assert pointer.entered == [], "a refusal must never enter the pointer code at all"
    sentence = response.json()["detail"]
    assert sentence == POINTER_REFUSAL.format(peer=LAN[0])
    assert "local-only" in sentence, "the refusal names the reason"
    assert "192.168.1.57" in sentence, "the refusal names where the request came from"
    assert "rover presence cursor click" in sentence, "the refusal names the fix"


def test_a_forwarded_address_is_never_read_as_loopback(pointer):
    # A proxy in front of the listener sends from 127.0.0.1; the caller it
    # names is the real one, so the header may only tighten the rule.
    response = _client(LOCAL).post("/api/presence/takeover", json=CLICK, headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})

    assert response.status_code == 403
    assert pointer.entered == []
    assert LAN[0] in response.json()["detail"]


# ------------------------------------------------------------ the token rule
def test_a_loopback_click_without_the_token_is_refused_when_one_is_set(pointer, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    client = _client(LOCAL)

    refused = client.post("/api/presence/takeover", json=CLICK)
    assert refused.status_code == 401
    assert pointer.entered == [], "a missing token is refused before the pointer code"

    allowed = client.post("/api/presence/takeover", json=CLICK, headers={"X-Rover-Token": TOKEN})
    assert allowed.status_code == 200, allowed.text
    assert len(pointer.entered) == 1


def test_the_status_line_says_an_open_install_is_open(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)
    open_install = pointer_security()
    assert open_install["pointer"] == "local-only"
    assert open_install["gateway_token"] == "unset"
    assert "no gateway token" in open_install["note"]

    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    guarded = pointer_security()
    assert guarded["gateway_token"] == "set"
    assert "token" in guarded["note"]


# ----------------------------------------------------------- autonomy routes
def test_a_network_peer_cannot_start_autonomy(monkeypatch):
    reached: list[tuple] = []

    def fake_guard(*args, **kwargs):
        reached.append(args)
        return JSONResponse({"success": False, "error": "denied for this test"}, status_code=403)

    monkeypatch.setattr(routes_computer, "_permission_guard", fake_guard)
    body = {"task": "open notepad", "dry_run": False}

    refused = _client(LAN).post("/computer/run", json=body)
    assert refused.status_code == 403
    assert "local-only" in refused.json()["detail"]
    assert reached == [], "the run handler must not be entered from the network"

    local = _client(LOCAL).post("/computer/run", json=body)
    assert local.status_code == 403 and local.json()["error"] == "denied for this test"
    assert len(reached) == 1, "this machine still reaches the handler"


def test_a_network_peer_cannot_approve_a_pending_click():
    assert _client(LAN).post("/remote/approve", json={"prompt_id": "x"}).status_code == 403


def test_a_network_peer_cannot_rearm_or_resume_control():
    for action in ("resume", "release"):
        response = _client(LAN).post("/remote/control", json={"action": action, "task_id": "t-1"})
        assert response.status_code == 403, action
        assert "local-only" in response.json()["detail"]


def test_a_network_peer_can_still_stop_rover():
    # Stopping only ever takes capability away, so a phone on the LAN keeps it.
    response = _client(LAN).post("/remote/control", json={"action": "emergency-stop", "reason": "test"})
    assert response.status_code == 200
    _client(LOCAL).post("/remote/control", json={"action": "release", "reason": "test cleanup"})


def test_a_dry_run_benchmark_stays_read_only_from_the_network(monkeypatch):
    from core.computer import benchmark

    monkeypatch.setattr(benchmark, "run_benchmark", lambda **kwargs: _BenchmarkResult())
    response = _client(LAN).post("/computer/benchmark/run", json={"dry_run": True, "max_tasks": 0})
    assert response.status_code == 200, response.text
    refused = _client(LAN).post("/computer/benchmark/run", json={"dry_run": False, "max_tasks": 0})
    assert refused.status_code == 403


class _BenchmarkResult:
    def to_dict(self) -> dict:
        return {"dry_run": True, "results": []}


def test_a_network_peer_cannot_rearm_or_resume_computer_control():
    for method, path in (
        ("post", "/computer/release"),
        ("post", "/computer/control/resume/t-1"),
        ("post", "/computer/control/emergency-release"),
        ("delete", "/computer/task/t-1"),
    ):
        response = getattr(_client(LAN), method)(path)
        assert response.status_code == 403, path
        assert "local-only" in response.json()["detail"], path
    # Loopback still reaches the handlers (the 403 is the pointer guard only).
    assert _client(LOCAL).post("/computer/control/resume/t-1").status_code != 403
    assert _client(LOCAL).delete("/computer/task/t-1").status_code != 403
    _client(LOCAL).post("/computer/release")
    _client(LOCAL).post("/computer/control/emergency-release")
