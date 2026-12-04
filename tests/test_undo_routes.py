"""The undo and preview endpoints, and their wiring into the gateway."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest
from fastapi import HTTPException

from core import undo as undo_mod
from core.undo import UndoJournal

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def journal(tmp_path, monkeypatch):
    store = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", store)
    return store


@pytest.fixture
def permissions(tmp_path, monkeypatch):
    import core.permissions as perms

    manager = perms.PermissionManager(
        overrides_path=tmp_path / "permissions.json",
        approvals_path=tmp_path / "grants.json",
    )
    monkeypatch.setattr(perms, "permission_manager", manager)
    return manager


def run(coro):
    return asyncio.run(coro)


def test_gateway_mounts_the_undo_router():
    source = (ROOT / "gateway" / "gateway.py").read_text(encoding="utf-8")
    assert "from gateway.routes_undo import router as _undo_router" in source
    assert "app.include_router(_undo_router" in source


def test_undo_list_and_undo_one_over_the_api(journal, permissions, tmp_path):
    from core.tool_registry import tool_registry
    from gateway.routes_undo import undo_list, undo_one

    tool_registry.load(force=True)
    target = tmp_path / "routed.txt"
    assert tool_registry.execute("file_write", {"path": str(target), "content": "x"})["success"] is True

    listing = run(undo_list())
    assert listing["count"] == 1
    assert listing["undoable"] == 1
    entry_id = listing["entries"][0]["id"]

    undone = run(undo_one(entry_id, None))
    assert undone["success"] is True
    assert not target.exists()


def test_undo_of_an_unknown_id_is_a_404(journal):
    from gateway.routes_undo import undo_one

    with pytest.raises(HTTPException) as caught:
        run(undo_one("undo_missing", None))
    assert caught.value.status_code == 404


def test_undo_last_over_the_api(journal, permissions, tmp_path):
    from core.tool_registry import tool_registry
    from gateway.routes_undo import undo_last

    tool_registry.load(force=True)
    target = tmp_path / "last.txt"
    assert tool_registry.execute("file_write", {"path": str(target), "content": "x"})["success"] is True

    assert run(undo_last(None))["success"] is True
    assert not target.exists()


def test_preview_route_refuses_what_it_cannot_describe(journal):
    from gateway.routes_undo import preview_action

    with pytest.raises(HTTPException) as caught:
        run(preview_action({"tool": "file_write", "args": {}}))
    assert caught.value.status_code == 422
    assert caught.value.detail["previewable"] is False


def test_preview_then_confirm_through_the_routes(journal, permissions, tmp_path):
    from gateway.routes_undo import confirm_action, preview_action

    target = tmp_path / "confirm.txt"
    shown = run(preview_action({"tool": "file_write", "args": {"path": str(target), "content": "through the api"}}))
    assert shown["plan"]["count"] == 1

    acted = run(confirm_action(shown["token"]))
    assert acted["ok"] is True
    assert target.exists()
    assert journal.list(1)[0]["state"] == "applied"


def test_confirm_with_an_unknown_token_is_a_409(journal):
    from gateway.routes_undo import confirm_action

    with pytest.raises(HTTPException) as caught:
        run(confirm_action("nope"))
    assert caught.value.status_code == 409


def test_the_recover_route_takes_back_what_a_dead_process_left(journal, tmp_path):
    """The restart path over the API: no memory of the process, only the journal."""
    import socket

    from gateway.routes_undo import undo_recover

    target = tmp_path / "left.txt"
    target.write_bytes(b"prior bytes")
    journal.begin(
        tool="file_write",
        kind="file_write",
        description="write left.txt",
        targets=[str(target)],
        steps=[
            {
                "op": "restore_file",
                "path": str(target),
                "blob": journal.put_blob(b"prior bytes"),
                "verify": str(target),
                # Exactly what the tool path records before a write: the bytes it
                # was going to write, so recovery can prove the half-written file
                # is its own.
                "expected_after": [hashlib.sha256(b"half written by the action").hexdigest()],
                "expected_blobs": [journal.put_blob(b"half written by the action")],
            }
        ],
        meta={"owner": {"pid": 999_999_999, "token": "a-process-that-is-gone", "host": socket.gethostname()}},
    )
    target.write_bytes(b"half")

    report = run(undo_recover(None))

    assert report["success"] is True
    assert report["count"] == 1
    assert report["recovered"][0]["success"] is True
    assert target.read_bytes() == b"prior bytes"


def test_the_static_undo_routes_are_not_shadowed_by_the_entry_route(journal, permissions, tmp_path):
    """Routing, not just the view functions: POST /undo/recover must not be an id."""
    import socket

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gateway.routes_undo import router

    target = tmp_path / "shadowed.txt"
    target.write_bytes(b"prior")
    journal.begin(
        tool="file_write",
        kind="file_write",
        description="write shadowed.txt",
        targets=[str(target)],
        steps=[
            {
                "op": "restore_file",
                "path": str(target),
                "blob": journal.put_blob(b"prior"),
                "verify": str(target),
                "expected_after": [hashlib.sha256(b"half").hexdigest()],
                "expected_blobs": [journal.put_blob(b"half")],
            }
        ],
        meta={"owner": {"pid": 999_999_999, "token": "a-process-that-is-gone", "host": socket.gethostname()}},
    )
    target.write_bytes(b"half")

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    recovered = client.post("/api/v1/undo/recover", json={})
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["count"] == 1, "POST /undo/recover must reach recovery, not undo_one('recover')"
    assert target.read_bytes() == b"prior"

    inventory = client.get("/api/v1/undo/inventory")
    assert inventory.status_code == 200
    assert inventory.json()["complete"] is True

    missing = client.post("/api/v1/undo/undo_does_not_exist", json={})
    assert missing.status_code == 404, "an unknown id still gets its 404 from the entry route"


def test_the_acknowledgement_routes_are_behind_the_gateway_token():
    """Accepting an irreversible action is a control-plane write, so it is gated.

    The gate is a dependency on the router, not a check inside each handler, which
    is why the routes carry no `if not authorized` line of their own — and why a
    static scan that only reads the handler body reports them as unauthenticated.
    This asserts the real mounted app, with a token configured: no token and a
    wrong token are refused with 401, the right one gets past the gate.
    """
    import os

    from fastapi.testclient import TestClient

    import gateway.gateway as gateway

    os.environ["HERMUS_GATEWAY_TOKEN"] = "unit-token"
    try:
        with TestClient(gateway.app) as client:
            for path in (
                "/api/v1/acknowledgements/ack_missing",
                "/api/v1/acknowledgements/ack_missing/decline",
            ):
                assert client.post(path, json={}).status_code == 401, path
                assert client.post(path, json={}, headers={"X-Hermus-Token": "wrong"}).status_code == 401, path
                # Past the gate: 404/409 for an unknown request id, never 401.
                assert (
                    client.post(
                        path, json={"phrase": "CLICK CANNOT BE UNDONE"}, headers={"X-Hermus-Token": "unit-token"}
                    ).status_code
                    != 401
                ), path
            assert client.get("/api/v1/acknowledgements").status_code == 401
            assert client.get("/api/v1/acknowledgements", headers={"X-Hermus-Token": "unit-token"}).status_code == 200
    finally:
        del os.environ["HERMUS_GATEWAY_TOKEN"]
