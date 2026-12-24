"""The read-only memory graph: store shape, deterministic links, HTTP route.

Covers ``MemoryStore.graph`` / ``MemoryStore._graph_links`` / ``Memory2.graph``
/ ``MemoryFacade.graph`` and ``GET /memory2/graph`` on the gated control-plane
router. Temp databases only; the live store is never touched.
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
EMPTY = {"nodes": [], "links": [], "total": 0, "truncated": False}
NODE_KEYS = {
    "id",
    "kind",
    "content",
    "truncated",
    "importance",
    "pinned",
    "created_at",
    "updated_at",
    "used",
}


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


# ------------------------------------------------------------------ store level
def test_empty_store_returns_the_empty_graph(store):
    assert store.graph() == EMPTY
    assert store.graph(kind="semantic") == EMPTY


def test_node_shape_and_content_clip(store):
    short = int(store.remember("semantic", "short memory text", project="p", importance=7.0)["id"])
    long_text = "a very long memory " + "detail " * 60
    assert len(long_text) > 240
    long_id = int(store.remember("episodic", long_text, project="p")["id"])
    store.record_access([short], query="probe")
    store.pin(short, True)
    g = store.graph()
    assert g["total"] == 2 and g["truncated"] is False
    assert len(g["nodes"]) == 2
    assert g["nodes"][0]["id"] == short  # pinned first
    by_id = {n["id"]: n for n in g["nodes"]}
    for node in g["nodes"]:
        assert set(node) == NODE_KEYS
        assert len(node["content"]) <= 240
        assert isinstance(node["pinned"], bool)
        assert isinstance(node["truncated"], bool)
        assert isinstance(node["used"], int)
        assert node["created_at"] and node["created_at"] == node["updated_at"]
    assert by_id[short]["content"] == "short memory text" and by_id[short]["truncated"] is False
    assert by_id[short]["pinned"] is True and by_id[short]["used"] >= 1
    assert by_id[short]["importance"] == 7.0
    cut = by_id[long_id]
    assert cut["truncated"] is True and len(cut["content"]) == 240 and cut["content"].endswith("\u2026")
    assert cut["content"].startswith("a very long memory detail")
    assert cut["pinned"] is False


def test_graph_excludes_archived_and_tombstoned_rows(store):
    live = int(store.remember("semantic", "live memory about gardening")["id"])
    archived = int(store.remember("semantic", "archived memory about sailing")["id"])
    gone = int(store.remember("semantic", "forgotten memory about pottery")["id"])
    assert store.archive(archived) is True
    assert store.forget(gone) is True
    g = store.graph()
    assert [n["id"] for n in g["nodes"]] == [live]
    assert g["total"] == 1 and g["truncated"] is False
    assert g["links"] == []


def test_graph_kind_filter_counts_only_that_kind(store):
    store.remember("semantic", "plants need water daily")
    b = int(store.remember("procedural", "plants need water daily")["id"])
    c = int(store.remember("procedural", "back up the database nightly")["id"])
    g = store.graph(kind="procedural")
    assert {n["id"] for n in g["nodes"]} == {b, c}
    assert g["total"] == 2 and g["truncated"] is False
    assert all(n["kind"] == "procedural" for n in g["nodes"])
    assert store.graph(kind="working") == EMPTY


def test_links_connect_shared_topics_and_stay_deterministic(store):
    a = int(store.remember("semantic", "postgres database backup runs nightly", project="alpha")["id"])
    b = int(store.remember("semantic", "postgres database backup failed yesterday", project="alpha")["id"])
    c = int(store.remember("episodic", "sourdough bread with rye flour", project="beta")["id"])
    g = store.graph()
    first = g["links"]
    assert g["links"] == store.graph()["links"]  # deterministic across calls
    assert len(first) <= 4 * len(g["nodes"])
    ids = {n["id"] for n in g["nodes"]}
    for link in first:
        assert set(link) == {"source", "target", "weight", "reason"}
        assert link["source"] < link["target"]
        assert 0 < link["weight"] <= 1.0
        assert isinstance(link["reason"], str) and link["reason"]
        assert link["source"] in ids and link["target"] in ids
    pair = next(l for l in first if (l["source"], l["target"]) == tuple(sorted((a, b))))
    assert "shared topic" in pair["reason"]
    assert pair["weight"] > 0.5
    # c shares no meaningful token with the postgres rows and sits in another project: no forced links.
    assert all(c not in (l["source"], l["target"]) for l in first)


def test_links_fall_back_to_same_kind_and_named_project_only(store):
    a = int(store.remember("procedural", "compile the shaders first", project="forge")["id"])
    b = int(store.remember("procedural", "ship the installer on friday", project="forge")["id"])
    d = int(store.remember("procedural", "renew the domain certificate", project="default")["id"])
    e = int(store.remember("procedural", "water the ferns every morning", project="default")["id"])
    links = store.graph()["links"]
    pair = (a, b) if a < b else (b, a)
    found = [l for l in links if (l["source"], l["target"]) == pair]
    assert found and found[0]["weight"] == 0.2 and found[0]["reason"] == "same kind + same project"
    default_pair = (d, e) if d < e else (e, d)
    assert all((l["source"], l["target"]) != default_pair for l in links)


def test_links_are_capped_unique_and_sorted(store):
    for i in range(30):
        store.remember("semantic", f"shared topic garden note number{i} variant{i}", project="p")
    g = store.graph(limit=800)
    assert len(g["nodes"]) == 30 and g["total"] == 30
    pairs = [(l["source"], l["target"]) for l in g["links"]]
    assert pairs and len(pairs) == len(set(pairs))
    assert len(pairs) <= 4 * 30
    assert all(s < t for s, t in pairs)
    assert g["links"] == sorted(g["links"], key=lambda l: (l["source"], l["target"]))
    assert g["links"] == store.graph(limit=800)["links"]


def test_limit_is_clamped_and_pinned_rows_survive_truncation(store):
    ids = [int(store.remember("semantic", f"memory number {i} about topic{i}")["id"]) for i in range(25)]
    oldest = ids[0]
    assert store.pin(oldest, True) is True
    g = store.graph(limit=1)
    assert len(g["nodes"]) == 20  # clamped up to the floor of 20
    assert g["total"] == 25 and g["truncated"] is True
    assert [n["id"] for n in g["nodes"]] == [oldest] + sorted(ids[1:], reverse=True)[:19]
    assert [n["id"] for n in store.graph(limit=0)["nodes"]] == [n["id"] for n in g["nodes"]]
    assert len(store.graph(limit=5)["nodes"]) == 20
    big = store.graph(limit=5000)
    assert len(big["nodes"]) == 25 and big["total"] == 25 and big["truncated"] is False
    # A nonsense limit falls back to the default instead of raising.
    odd = store.graph(limit="not-a-number")
    assert len(odd["nodes"]) == 25 and odd["total"] == 25


# -------------------------------------------------------------------- HTTP route
def test_graph_route_shape_and_truncation(client, isolated_memory):
    for i in range(25):
        _seed(isolated_memory, "semantic", f"route graph row {i}")
    r = client.get("/memory2/graph?limit=20")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"nodes", "links", "total", "truncated"}
    assert body["total"] == 25 and len(body["nodes"]) == 20 and body["truncated"] is True
    for node in body["nodes"]:
        assert set(node) == NODE_KEYS
    big = client.get("/memory2/graph?limit=9999").json()
    assert big["total"] == 25 and len(big["nodes"]) == 25 and big["truncated"] is False


def test_graph_route_kind_filter(client, isolated_memory):
    _seed(isolated_memory, "semantic", "semantic row about rivers")
    proc = _seed(isolated_memory, "procedural", "procedural row about rivers")
    body = client.get("/memory2/graph?kind=procedural").json()
    assert [n["id"] for n in body["nodes"]] == [proc]
    assert body["total"] == 1 and body["truncated"] is False
    assert body["links"] == []
    assert client.get("/memory2/graph?kind=working").json() == EMPTY


def test_graph_route_empty_store(client, isolated_memory):
    r = client.get("/memory2/graph")
    assert r.status_code == 200
    assert r.json() == EMPTY


def test_graph_route_is_read_only(client, isolated_memory):
    _seed(isolated_memory, "semantic", "a row that must not move")
    store = isolated_memory._store.store
    con = store.conn()
    before = [tuple(r) for r in con.execute("SELECT * FROM memories ORDER BY id").fetchall()]
    assert client.get("/memory2/graph").status_code == 200
    after = [tuple(r) for r in con.execute("SELECT * FROM memories ORDER BY id").fetchall()]
    assert after == before


def test_graph_route_broken_store_is_empty_not_500(client, isolated_memory, monkeypatch):
    import core.memory as memory_mod

    class _Broken:
        def graph(self, **kwargs):
            raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(memory_mod, "memory", _Broken())
    r = client.get("/memory2/graph")
    assert r.status_code == 200
    assert r.json() == EMPTY


def test_facade_graph_swallows_store_errors():
    from core.memory.store import MemoryFacade

    class _NoGraph:
        def __init__(self):
            self.store = self

        def graph(self, **kwargs):
            raise sqlite3.DatabaseError("malformed")

    assert MemoryFacade(store=_NoGraph(), v1_store=object()).graph() == EMPTY


def test_graph_route_is_gated_for_remote_without_token(client, isolated_memory):
    _seed(isolated_memory, "semantic", "private memory for the graph")
    remote = {"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"}
    assert client.get("/memory2/graph", headers=remote).status_code == 403
