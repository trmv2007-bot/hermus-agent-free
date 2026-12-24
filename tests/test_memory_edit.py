"""Editing one typed memory in place: store, HTTP routes, tools, undo.

Covers:

* ``MemoryStore.update`` / ``Memory2.update`` / ``MemoryFacade.update``
* ``PATCH|POST /memory2/{id}`` (gated control-plane router)
* ``GET /memory2/{id}`` returning the full, untruncated row for the editor
* the ``memory_update`` and ``memory_forget`` agent tools

Every test runs against a temp database (or a temp ``MemoryFacade`` patched in
as ``core.memory.memory``); the repo's ``data/`` and the person's own home are
never touched.
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)


# --------------------------------------------------------------------- fixtures
@pytest.fixture()
def store(tmp_path):
    from core.memory2 import MemoryStore

    st = MemoryStore(db_path=str(tmp_path / "memories.db"), index=False)
    yield st
    st.close()


@pytest.fixture()
def isolated_memory(tmp_path, monkeypatch, request):
    """A temp MemoryFacade patched in as the process ``core.memory.memory``."""
    import core.memory as memory_mod
    from core import memory_summary
    from core.compat.legacy_memory import Memory as MemoryV1
    from core.config import config
    from core.memory.store import MemoryFacade
    from core.memory2 import Memory2

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("ROVER_HOME", str(tmp_path))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    monkeypatch.setattr(config, "memory2_db_path", "data/memory2.db")
    monkeypatch.setattr(config, "memory_db_path", "data/memory.db")
    monkeypatch.setattr(config, "user_model_path", "data/user_model.json")
    memory_summary.reset_cache()
    facade = MemoryFacade(
        store=Memory2(db_path=str(data / "memory2.db"), index=False),
        v1_store=MemoryV1(db_path=str(tmp_path / "curated.db")),
    )
    request.addfinalizer(facade.close)
    request.addfinalizer(memory_summary.reset_cache)
    monkeypatch.setattr(memory_mod, "memory", facade)
    return facade


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(isolated_memory, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


def _seed(memory, kind="semantic", content="seed row", **kw) -> int:
    res = memory.remember(kind, content, **kw)
    assert res.get("success") is True, res
    return int(res["id"])


def _row(store, mid: int) -> dict:
    row = store.row_by_id(mid)
    assert row is not None
    return row


# ------------------------------------------------------------------ store level
def test_update_edits_fields_in_place(store, monkeypatch):
    made = store.remember("semantic", "the lamp sits on the desk", project="default", importance=3.0)
    assert made["success"] and made["merged"] is False
    mid = int(made["id"])
    monkeypatch.setattr("core.memory2._now", lambda: "2099-01-01T00:00:00")
    res = store.update(mid, content="the bicycle leans by the wall", importance=8.5, pinned=True)
    assert res["success"] is True
    assert res["id"] == mid and res["merged"] is False
    assert res["updated"] == ["content", "importance", "pinned"]
    row = _row(store, mid)
    assert row["content"] == "the bicycle leans by the wall"
    assert float(row["importance"]) == 8.5
    assert bool(row["pinned"]) is True
    # The row keeps its id; ts is the only timestamp column and it is bumped.
    assert row["ts"] == "2099-01-01T00:00:00"
    # Same shape as remember(), plus the list of fields that changed.
    assert set(made) == {"success", "id", "merged"}
    assert set(res) == {"success", "id", "merged", "updated"}


def test_update_no_actual_change_reports_nothing_updated(store):
    mid = int(store.remember("semantic", "oil the hinges monthly")["id"])
    same = store.update(mid, content="oil the hinges monthly", importance=5.0, pinned=False)
    assert same == {"success": True, "id": mid, "merged": False, "updated": []}
    assert store.update(mid) == {"success": True, "id": mid, "merged": False, "updated": []}


def test_update_kind_and_project_recompute_dedupe_key(store):
    mid = int(store.remember("semantic", "alpha beta gamma delta", project="one")["id"])
    res = store.update(mid, kind="project", project="two")
    assert res["success"] is True and res["updated"] == ["kind", "project"]
    assert store.row_for("semantic", "alpha beta gamma delta", project="one") is None
    moved = store.row_for("project", "alpha beta gamma delta", project="two")
    assert moved is not None and int(moved["id"]) == mid
    # The old key is free again: the same text in the old scope is a new row.
    again = store.remember("semantic", "alpha beta gamma delta", project="one")
    assert again["success"] and again["merged"] is False and int(again["id"]) != mid
    # And the new scope merges into the edited row.
    merged = store.remember("project", "alpha beta gamma delta", project="two")
    assert merged["merged"] is True and int(merged["id"]) == mid


def test_update_unknown_forgotten_and_archived_are_refused(store):
    missing = store.update(987654, content="anything")
    assert missing["success"] is False and missing["code"] == "not_found"
    assert missing["id"] == 987654
    assert store.update(987654)["code"] == "not_found"

    gone = int(store.remember("semantic", "short lived note")["id"])
    assert store.forget(gone) is True
    assert store.update(gone, content="edited after forget")["code"] == "not_found"
    assert store.row_by_id(gone) is None

    archived = int(store.remember("semantic", "archived note")["id"])
    assert store.archive(archived) is True
    res = store.update(archived, content="edited after archive")
    assert res["success"] is False and res["code"] == "archived"
    assert _row(store, archived)["content"] == "archived note"


def test_update_validates_its_arguments(store):
    mid = int(store.remember("semantic", "valid note")["id"])
    assert store.update(mid, content="   ")["code"] == "invalid"
    assert store.update(mid, kind="nonsense")["code"] == "invalid"
    assert store.update(mid, importance=10.5)["code"] == "invalid"
    assert store.update(mid, importance=-1)["code"] == "invalid"
    assert store.update(mid, importance=float("nan"))["code"] == "invalid"
    assert store.update("abc", content="x")["code"] == "invalid"
    assert _row(store, mid)["content"] == "valid note"


def test_update_refuses_content_collision_instead_of_merging(store):
    first = int(store.remember("semantic", "deploy the gateway before breakfast")["id"])
    second = int(store.remember("semantic", "water the balcony plants")["id"])
    res = store.update(second, content="deploy the gateway before breakfast")
    assert res["success"] is False and res["code"] == "conflict"
    assert res["conflict_id"] == first
    assert _row(store, second)["content"] == "water the balcony plants"
    assert _row(store, first)["content"] == "deploy the gateway before breakfast"


def test_update_refuses_kind_change_that_collides(store):
    proc = int(store.remember("procedural", "rotate the backup keys monthly")["id"])
    sem = int(store.remember("semantic", "rotate the backup keys monthly")["id"])
    res = store.update(proc, kind="semantic")
    assert res["success"] is False and res["code"] == "conflict" and res["conflict_id"] == sem
    assert _row(store, proc)["kind"] == "procedural"


def test_update_keeps_fts_in_step_with_content(tmp_path, monkeypatch):
    from core.config import config
    from core.memory2 import MemoryStore

    monkeypatch.setattr(config, "memory_vectors_enabled", False)
    st = MemoryStore(db_path=str(tmp_path / "fts.db"), index=True)
    try:
        mid = int(st.remember("semantic", "the lamp sits on the desk")["id"])
        con = st.conn()

        def hits(term: str) -> int:
            return con.execute("SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH ?", (term,)).fetchone()[0]

        assert hits("lamp") == 1
        assert st.update(mid, content="the bicycle leans by the wall")["success"] is True
        assert hits("bicycle") == 1
        assert hits("lamp") == 0
    finally:
        st.close()


# -------------------------------------------------------------------- HTTP route
def test_patch_and_post_update_and_echo_the_full_row(client, isolated_memory):
    mid = _seed(isolated_memory, "semantic", "the lamp sits on the desk", importance=3.0)
    r = client.patch(f"/memory2/{mid}", json={"content": "the bicycle leans by the wall", "importance": 9, "pinned": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"success", "id", "updated", "memory"}
    assert body["success"] is True and body["id"] == mid
    assert body["updated"] == ["content", "importance", "pinned"]
    assert body["memory"]["content"] == "the bicycle leans by the wall"
    assert float(body["memory"]["importance"]) == 9.0 and bool(body["memory"]["pinned"]) is True

    r2 = client.post(f"/memory2/{mid}", json={"kind": "project", "project": "alpha"})
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert body2["updated"] == ["kind", "project"]
    assert body2["memory"]["kind"] == "project" and body2["memory"]["project"] == "alpha"
    # persisted
    full = client.get(f"/memory2/{mid}").json()["memory"]
    assert full["content"] == "the bicycle leans by the wall" and full["kind"] == "project"
    assert full["project"] == "alpha"


def test_route_pinned_toggle_back_to_false(client, isolated_memory):
    mid = _seed(isolated_memory, "semantic", "a pinned fact", pinned=True)
    r = client.patch(f"/memory2/{mid}", json={"pinned": False})
    assert r.status_code == 200 and r.json()["updated"] == ["pinned"]
    assert bool(r.json()["memory"]["pinned"]) is False


def test_route_404_unknown_archived_and_forgotten(client, isolated_memory):
    # The gateway error envelope rewrites ``code`` to a slug of the error text;
    # the status, the ``error`` string and the row id are what stay stable.
    r = client.patch("/memory2/987654", json={"content": "anything"})
    assert r.status_code == 404
    assert r.json()["success"] is False and r.json()["id"] == 987654
    assert "not found" in r.json()["error"]

    archived = _seed(isolated_memory, "semantic", "archived row")
    isolated_memory._store.store.archive(archived)
    r2 = client.patch(f"/memory2/{archived}", json={"pinned": True})
    assert r2.status_code == 404
    assert r2.json()["success"] is False and "archived" in r2.json()["error"]
    assert bool(isolated_memory.row_by_id("typed", archived)["pinned"]) is False

    gone = _seed(isolated_memory, "semantic", "forgotten row")
    assert isolated_memory.forget(gone)["success"] is True
    r3 = client.post(f"/memory2/{gone}", json={"importance": 1})
    assert r3.status_code == 404 and "not found" in r3.json()["error"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"content": ""},
        {"content": "   "},
        {"content": "x" * 4001},
        {"kind": "nonsense"},
        {"importance": -0.1},
        {"importance": 10.1},
        {"importance": "high"},
        {"project": "   "},
        {"pinned": "maybe"},
        {"content": "valid text", "extra_key": 1},
        {"bogus_only": True},
    ],
)
def test_route_422_invalid_bodies_leave_the_row_alone(client, isolated_memory, body):
    mid = _seed(isolated_memory, "semantic", "original untouched text", importance=4.0)
    before = dict(isolated_memory.row_by_id("typed", mid))
    r = client.patch(f"/memory2/{mid}", json=body)
    assert r.status_code == 422, (body, r.text)
    after = isolated_memory.row_by_id("typed", mid)
    assert after["content"] == before["content"]
    assert float(after["importance"]) == float(before["importance"])
    assert int(after["archived"] or 0) == int(before["archived"] or 0)


def test_route_422_non_integer_id(client, isolated_memory):
    assert client.get("/memory2/not-an-id").status_code == 422
    assert client.patch("/memory2/not-an-id", json={"pinned": True}).status_code == 422


def test_route_409_collision(client, isolated_memory):
    first = _seed(isolated_memory, "semantic", "deploy the gateway before breakfast")
    second = _seed(isolated_memory, "semantic", "water the balcony plants")
    r = client.patch(f"/memory2/{second}", json={"content": "deploy the gateway before breakfast"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["success"] is False and body["conflict_id"] == first
    assert "already holds that content" in body["error"]
    assert isolated_memory.row_by_id("typed", second)["content"] == "water the balcony plants"
    assert isolated_memory.row_by_id("typed", first)["content"] == "deploy the gateway before breakfast"
    assert isolated_memory.row_by_id("typed", second) is not None


def test_route_is_gated_for_remote_without_token(client, isolated_memory):
    mid = _seed(isolated_memory, "semantic", "local only text")
    remote = {"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"}
    assert client.get(f"/memory2/{mid}", headers=remote).status_code == 403
    assert client.patch(f"/memory2/{mid}", json={"content": "from the lan"}, headers=remote).status_code == 403
    assert client.post(f"/memory2/{mid}", json={"pinned": True}, headers=remote).status_code == 403
    row = isolated_memory.row_by_id("typed", mid)
    assert row["content"] == "local only text" and not row["pinned"]


# ----------------------------------------------------------------- GET by id
def test_get_memory_route_returns_the_full_row(client, isolated_memory):
    long_text = "a long memory that the graph will clip: " + ("word " * 80).strip()
    assert len(long_text) > 240
    mid = _seed(isolated_memory, "semantic", long_text, importance=6.0, pinned=False)
    r = client.get(f"/memory2/{mid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"success", "memory"}
    assert body["success"] is True
    assert body["memory"]["id"] == mid
    assert body["memory"]["content"] == long_text  # the whole text, not the clipped one

    graph = client.get("/memory2/graph").json()
    node = next(n for n in graph["nodes"] if n["id"] == mid)
    assert node["truncated"] is True
    assert len(node["content"]) == 240 and node["content"].endswith("\u2026")
    assert node["content"] != long_text


def test_get_memory_route_short_row_is_not_truncated(client, isolated_memory):
    mid = _seed(isolated_memory, "semantic", "short text")
    full = client.get(f"/memory2/{mid}")
    assert full.status_code == 200 and full.json()["memory"]["content"] == "short text"
    node = next(n for n in client.get("/memory2/graph").json()["nodes"] if n["id"] == mid)
    assert node["truncated"] is False
    assert node["content"] == "short text"


def test_get_memory_route_404_for_unknown_archived_and_forgotten(client, isolated_memory):
    r = client.get("/memory2/987654")
    assert r.status_code == 404
    assert r.json()["success"] is False and r.json()["id"] == 987654
    assert "not found" in r.json()["error"]

    archived = _seed(isolated_memory, "semantic", "archived row")
    isolated_memory._store.store.archive(archived)
    r2 = client.get(f"/memory2/{archived}")
    assert r2.status_code == 404 and "archived" in r2.json()["error"]

    gone = _seed(isolated_memory, "semantic", "forgotten row")
    assert isolated_memory.forget(gone)["success"] is True
    r3 = client.get(f"/memory2/{gone}")
    assert r3.status_code == 404 and "not found" in r3.json()["error"]


def test_get_memory_route_503_when_store_errors(client, isolated_memory, monkeypatch):
    import core.memory as memory_mod

    class _Broken:
        def row_by_id(self, *args, **kwargs):
            raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(memory_mod, "memory", _Broken())
    r = client.get("/memory2/1")
    assert r.status_code == 503
    body = r.json()
    assert body["success"] is False and "malformed" in body["error"]


def test_get_route_does_not_shadow_static_memory2_routes(client, isolated_memory):
    _seed(isolated_memory, "semantic", "a row for the stats route")
    assert client.get("/memory2/stats").status_code == 200
    assert client.get("/memory2/graph").status_code == 200


# --------------------------------------------------------------- agent tools
def test_registry_exposes_memory_update_and_forget(isolated_memory):
    from core.permissions import permission_manager
    from core.tool_registry import tool_registry

    tool_registry.load(force=True)
    tools = tool_registry.list_tools()["tools"]
    assert "memory_update" in tools
    assert "memory_forget" in tools
    for name in ("memory_update", "memory_forget"):
        info = permission_manager.classify(name, {})
        assert info["default"] == "allow", info
        assert info["risk"] == "write", info


def test_memory_update_tool_edits_and_returns_the_row(isolated_memory):
    from core.tool_registry import tool_registry

    mid = _seed(isolated_memory, "semantic", "tool target text", importance=2.0)
    res = tool_registry.execute(
        "memory_update",
        {"memory_id": mid, "content": "tool edited text", "importance": 7, "pinned": True},
    )
    assert res.get("success") is True, res
    assert res["id"] == mid and res["updated"] == ["content", "importance", "pinned"]
    assert res["memory"]["content"] == "tool edited text" and bool(res["memory"]["pinned"]) is True

    refused = tool_registry.execute("memory_update", {"memory_id": 987654, "content": "nowhere"})
    assert refused.get("success") is False and refused.get("code") == "not_found"

    bad = tool_registry.execute("memory_update", {"memory_id": mid, "importance": 99})
    assert bad.get("success") is False and bad.get("code") == "invalid"


def test_memory_forget_tool_forgets_and_refuses_missing(isolated_memory):
    from core.tool_registry import tool_registry

    mid = _seed(isolated_memory, "semantic", "tool forget target")
    res = tool_registry.execute("memory_forget", {"memory_id": mid, "reason": "tool test"})
    assert res.get("success") is True, res
    assert isolated_memory.row_by_id("typed", mid) is None
    missing = tool_registry.execute("memory_forget", {"memory_id": mid})
    assert missing.get("success") is False and "not found" in str(missing.get("error", ""))
