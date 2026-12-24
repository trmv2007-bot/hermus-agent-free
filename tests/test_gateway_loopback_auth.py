"""Loopback by default; a token before anything else can reach the room.

Three promises, each tested where a caller meets it:

* ``gateway start`` binds ``127.0.0.1`` unless --host / ROVER_GATEWAY_HOST says
  otherwise, and a non-loopback bind without ``ROVER_GATEWAY_TOKEN`` refuses in
  one line instead of exposing an open control plane.
* With no token configured, gated HTTP and WebSocket routes answer only this
  machine (loopback / in-process peer), never another device.
* With a token configured, ordinary HTTP routes take it in ``X-Rover-Token``;
  ``?token=`` survives only on the browser transports that cannot set a header
  (SSE streams, WS upgrades, the presence overlay page and its assets).
"""

from __future__ import annotations

import socket

import pytest
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient

from gateway import context, ports

LOCAL = ("127.0.0.1", 51000)
LAN = ("192.168.1.57", 51057)
TOKEN = "loopback-auth-token-7c1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def with_token(monkeypatch, no_token):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    return TOKEN


def _app() -> FastAPI:
    app = FastAPI()
    gate = [Depends(context._check_gateway_auth)]

    @app.get("/gated", dependencies=gate)
    async def gated():
        return {"ok": True}

    @app.get("/stream/run/{run_id}", dependencies=gate)
    async def stream(run_id: str):
        return {"stream": run_id}

    @app.get("/jobs/{job_id}/events", dependencies=gate)
    async def job_events(job_id: str):
        return {"events": job_id}

    @app.get("/api/presence/stream", dependencies=gate)
    async def presence_stream():
        return {"stream": "presence"}

    @app.get("/api/presence/state", dependencies=gate)
    async def presence_state():
        return {"state": "idle"}

    @app.get("/presence/overlay", dependencies=gate)
    async def overlay():
        return {"page": True}

    @app.get("/presence/overlay/app.js", dependencies=gate)
    async def overlay_js():
        return {"js": True}

    return app


def _ws_app() -> FastAPI:
    app = FastAPI()

    @app.websocket("/ws/agent")
    async def ws_agent(websocket: WebSocket):
        if not context.ws_token_ok(websocket):
            await websocket.close(code=1008, reason="Unauthorized")
            return
        await websocket.accept()
        await websocket.send_json({"ok": True})
        await websocket.close()

    return app


def _ws_attempt(app, peer, query="/ws/agent", headers=None):
    """(closed_before_accept, close_code) for one WebSocket connect attempt."""
    with TestClient(app, client=peer) as client:
        try:
            with client.websocket_connect(query, headers=headers or {}) as ws:
                ws.receive_json()
            return (False, None)
        except BaseException as exc:  # WebSocketDisconnect (or its __context__)
            code = getattr(exc, "code", None)
            if code is None:
                code = getattr(exc.__context__, "code", None)
            return (True, code)


# ---------------------------------------------------------------- default host
def test_the_default_bind_host_is_loopback(monkeypatch):
    import gateway.gateway as gw

    monkeypatch.delenv("ROVER_GATEWAY_HOST", raising=False)
    assert gw.DEFAULT_GATEWAY_HOST == "127.0.0.1"
    assert ports.DEFAULT_HOST == "127.0.0.1"
    assert ports.resolve_host() == "127.0.0.1"
    assert ports.resolve_host("192.168.1.57") == "192.168.1.57"
    monkeypatch.setenv("ROVER_GATEWAY_HOST", "0.0.0.0")
    assert ports.resolve_host() == "0.0.0.0"
    assert ports.resolve_host("127.0.0.1") == "127.0.0.1", "an explicit --host beats the environment"


def test_loopback_hosts_are_recognised_without_a_token():
    for host in ("127.0.0.1", "127.0.0.5", "localhost", "::1", "::ffff:127.0.0.1"):
        assert ports.is_loopback_host(host) is True, host
    for host in ("0.0.0.0", "::", "192.168.1.57", "example.com"):
        assert ports.is_loopback_host(host) is False, host


# ------------------------------------------------------- bind policy: the guard
def test_a_non_loopback_bind_without_a_token_refuses_in_one_line(no_token, capsys):
    with pytest.raises(SystemExit) as refused:
        ports.require_free(_free_port(), "0.0.0.0")

    assert refused.value.code == 1
    message = capsys.readouterr().out.strip()
    assert len(message.splitlines()) == 1
    assert "0.0.0.0" in message
    assert "ROVER_GATEWAY_TOKEN" in message
    assert "127.0.0.1" in message


def test_a_non_loopback_host_from_the_environment_is_guarded_too(no_token, monkeypatch, capsys):
    monkeypatch.setenv("ROVER_GATEWAY_HOST", "0.0.0.0")
    with pytest.raises(SystemExit) as refused:
        ports.require_free(_free_port())

    assert refused.value.code == 1
    message = capsys.readouterr().out.strip()
    assert "ROVER_GATEWAY_TOKEN" in message and "127.0.0.1" in message


def test_a_non_loopback_bind_with_a_token_is_allowed(with_token, capsys):
    ports.require_free(_free_port(), "0.0.0.0")
    assert capsys.readouterr().out == ""


def test_a_token_from_config_also_allows_a_network_bind(no_token, monkeypatch, capsys):
    monkeypatch.setattr("core.config.config.gateway_api_token", TOKEN, raising=False)
    assert ports.gateway_token_configured() is True
    ports.require_free(_free_port(), "0.0.0.0")
    assert capsys.readouterr().out == ""


def test_loopback_binds_never_need_a_token(no_token, capsys):
    ports.require_free(_free_port(), "127.0.0.1")
    ports.require_free(_free_port(), "localhost")
    assert capsys.readouterr().out == ""


# ------------------------------------------------- no token: this machine only
def test_without_a_token_gated_routes_answer_only_this_machine(no_token):
    app = _app()

    assert TestClient(app, client=LOCAL).get("/gated").status_code == 200
    assert TestClient(app, client=("::1", 51000)).get("/gated").status_code == 200
    assert TestClient(app).get("/gated").status_code == 200, "the in-process TestClient peer is local"

    refused = TestClient(app, client=LAN).get("/gated")
    assert refused.status_code == 403
    assert "ROVER_GATEWAY_TOKEN" in refused.json()["detail"]

    proxied = TestClient(app, client=LOCAL).get("/gated", headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})
    assert proxied.status_code == 403, "a loopback proxy naming a remote caller is remote"


def test_the_real_control_plane_answers_the_lan_only_when_a_token_is_set(no_token, monkeypatch):
    from gateway.gateway import app

    assert TestClient(app, client=LOCAL).get("/queue/status").status_code == 200
    assert TestClient(app, client=LAN).get("/queue/status").status_code == 403

    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    assert TestClient(app, client=LAN).get("/queue/status").status_code == 401
    allowed = TestClient(app, client=LAN).get("/queue/status", headers={"X-Rover-Token": TOKEN})
    assert allowed.status_code == 200


# ---------------------------------------------- token: header, with narrow exceptions
def test_a_query_token_is_ignored_on_ordinary_http_routes(with_token):
    client = TestClient(_app(), client=LOCAL)

    assert client.get("/gated").status_code == 401
    assert client.get(f"/gated?token={TOKEN}").status_code == 401
    assert client.get(f"/gated?x_rover_token={TOKEN}").status_code == 401, "the injectable query alias is gone"
    assert client.get("/gated", headers={"X-Rover-Token": "wrong"}).status_code == 401
    assert client.get("/gated", headers={"X-Rover-Token": TOKEN}).status_code == 200
    # A state poll is a normal JSON call: header only.
    assert client.get(f"/api/presence/state?token={TOKEN}").status_code == 401
    assert client.get("/api/presence/state", headers={"X-Rover-Token": TOKEN}).status_code == 200


def test_browser_transports_keep_the_query_token(with_token):
    client = TestClient(_app(), client=LOCAL)
    for path in (
        "/stream/run/run_123",
        "/jobs/job_123/events",
        "/api/presence/stream",
        "/presence/overlay",
        "/presence/overlay/app.js",
    ):
        assert client.get(path).status_code == 401, path
        assert client.get(f"{path}?token={TOKEN}").status_code == 200, path
        assert client.get(f"{path}?token=wrong").status_code == 401, path

    # With a token, a remote device presenting it is served (that is the point of
    # setting one); the page navigation may carry it in the query on any peer.
    remote = TestClient(_app(), client=LAN)
    assert remote.get("/gated").status_code == 401
    assert remote.get("/gated", headers={"X-Rover-Token": TOKEN}).status_code == 200
    assert remote.get(f"/presence/overlay?token={TOKEN}").status_code == 200


# --------------------------------------------------------- WebSocket peer rule
def test_ws_without_a_token_refuses_the_network(no_token):
    app = _ws_app()

    assert _ws_attempt(app, LOCAL) == (False, None)
    assert _ws_attempt(app, ("testclient", 50000)) == (False, None)
    assert _ws_attempt(app, LAN) == (True, 1008)
    assert _ws_attempt(app, LOCAL, headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"}) == (True, 1008)


def test_ws_with_a_token_uses_the_query_or_header_and_refuses_others(with_token):
    app = _ws_app()

    assert _ws_attempt(app, LAN, f"/ws/agent?token={TOKEN}") == (False, None)
    assert _ws_attempt(app, LAN, "/ws/agent", headers={"X-Rover-Token": TOKEN}) == (False, None)
    assert _ws_attempt(app, LAN) == (True, 1008)
    assert _ws_attempt(app, LOCAL, "/ws/agent?token=wrong") == (True, 1008)


# ------------------------------------------------------------ presence client
def test_the_presence_client_sends_the_token_as_a_header(monkeypatch):
    from presence_app.client import PresenceClient, page_url

    seen: list = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self) -> bytes:
            return b'{"ok": true}'

    def fake_urlopen(request, timeout=0):
        seen.append(request)
        return _Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    PresenceClient("http://127.0.0.1:8000", token="t0k").snapshot()

    assert len(seen) == 1
    request = seen[0]
    assert request.full_url == "http://127.0.0.1:8000/api/presence/state"
    assert "token=" not in request.full_url
    assert request.headers.get("X-rover-token") == "t0k"
    assert page_url("http://127.0.0.1:8000", token="t0k").endswith("/presence/overlay?token=t0k")
