"""The launcher's port: named, honoured, and never a silent race.

The defect this pins: ``hermus`` had no port option, so a second room took the
room of whatever already held 8000, and a taken port surfaced as a bind failure
three minutes later instead of one sentence. These tests drive the real socket
table and the real parser, so the port a person meets is the port tested.
"""

from __future__ import annotations

import contextlib
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

from gateway.ports import install_id  # noqa: E402
from hermus_cli import build_parser, start  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def held_port():
    """A port this test process is really listening on."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    try:
        yield sock.getsockname()[1]
    finally:
        sock.close()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextlib.contextmanager
def health_server(body: dict):
    """A server that answers /healthz with ``body``, like the gateway does."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the base class names it
            payload = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


# ----------------------------------------------------------------- the option


def test_the_launcher_takes_a_port():
    assert build_parser().parse_args(["--port", "8123"]).port == 8123
    assert build_parser().parse_args([]).port is None


def test_help_lists_the_port_option():
    assert "--port" in build_parser().format_help()


# ------------------------------------------------------------------ choosing


def test_a_free_port_is_used_as_asked():
    port = free_port()
    assert start.choose_port(port, explicit=True) == (port, "")


def test_a_busy_default_port_moves_to_the_next_one_and_says_which():
    with held_port() as busy:
        port, note = start.choose_port(busy, explicit=False)
    assert port > busy
    assert str(busy) in note
    assert f"hermus --port {port}" in note
    assert "already in use" in note


def test_a_busy_named_port_is_one_sentence_and_a_refusal():
    with held_port() as busy:
        with pytest.raises(SystemExit) as raised:
            start.choose_port(busy, explicit=True)
    message = str(raised.value)
    assert str(busy) in message
    assert "already in use" in message
    assert "--port" in message


# ------------------------------------------------------------- whose room is it


def test_another_installs_room_on_the_port_is_not_mine():
    """A health answer naming a different install is somebody else's room."""
    with health_server({"status": "ok", "pid": 4242, "install": "000000000000"}) as port:
        assert start.my_room(port) is False


def test_a_health_answer_without_a_name_is_not_claimed():
    """An older build has no install name, so the launcher cannot claim its room."""
    with health_server({"status": "ok", "pid": 4242}) as port:
        assert start.my_room(port) is False


def test_this_installs_room_is_recognised():
    with health_server({"status": "ok", "pid": 4242, "install": install_id(ROOT)}) as port:
        assert start.my_room(port) is True


def test_healthz_names_the_install_this_gateway_serves():
    from fastapi.testclient import TestClient

    import gateway.gateway as gw

    assert TestClient(gw.app, base_url="http://testserver").get("/healthz").json()["install"] == install_id(ROOT)
