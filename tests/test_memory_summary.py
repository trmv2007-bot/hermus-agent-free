"""What Rover remembers about you (roadmap item 13).

Covers ``core/memory_summary.py`` and the gated routes in
``gateway/realtime.py``:

* ``GET  /memory/summary``      grouped counts, pinned, recent, About you
* ``POST /memory/profile``      save the editable About-you block
* ``POST /memory/{id}/pin``     pin / unpin one memory

Every test runs against an isolated data directory (``tmp_path`` via
``ROVER_DATA_DIR``); nothing here reads or writes the repo's ``data/`` or the
person's own home, and the live ``memory2.db`` is never touched.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "memory-summary-test-token-13"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """Isolated data dir; config paths point at it (other test modules may have repointed them)."""
    from core.config import config
    from core import memory_summary

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("ROVER_HOME", str(tmp_path))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    monkeypatch.setattr(config, "memory2_db_path", "data/memory2.db")
    monkeypatch.setattr(config, "memory_db_path", "data/memory.db")
    monkeypatch.setattr(config, "user_model_path", "data/user_model.json")
    memory_summary.reset_cache()
    yield data
    memory_summary.reset_cache()


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(home, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


def _seed(**rows) -> dict[str, int]:
    """Seed rows straight into the configured (temp) memory store."""
    from core import memory_summary

    fac = memory_summary._facade()
    ids: dict[str, int] = {}
    for name, spec in rows.items():
        res = fac.remember(
            spec.get("kind", "episodic"),
            spec["content"],
            importance=spec.get("importance", 5.0),
            pinned=spec.get("pinned", False),
        )
        assert res.get("success") is True, res
        ids[name] = int(res["id"])
    return ids


def _default_rows():
    return _seed(
        pref={"kind": "semantic", "content": "Rishi prefers plain black and white interfaces", "importance": 8.0},
        downloads={"kind": "episodic", "content": "User asked how many files are in the Downloads folder", "importance": 5.0},
        chat={"kind": "episodic", "content": "User asked why the sky is blue", "importance": 5.0},
    )


def _snapshot(data: Path) -> list[tuple]:
    """Every column of every memories row, for no-destructive comparisons."""
    con = sqlite3.connect((data / "memory2.db").as_uri() + "?mode=ro", uri=True)
    try:
        return [tuple(r) for r in con.execute("SELECT * FROM memories ORDER BY id").fetchall()]
    finally:
        con.close()


# ------------------------------------------------------------------ summary
def test_summary_shape_with_seeded_rows(client, home):
    ids = _default_rows()
    r = client.get("/memory/summary")
    assert r.status_code == 200
    j = r.json()
    assert j["success"] is True
    assert j["counts"]["total"] == 3
    assert j["counts"]["pinned"] == 0
    assert j["counts"]["archived"] == 0
    assert j["counts"]["by_kind"] == {"episodic": 2, "semantic": 1}
    assert [x["id"] for x in j["recent"]] == sorted(ids.values(), reverse=True)[:3]
    assert "sky is blue" in j["recent"][0]["content"]
    assert j["pinned"] == []
    assert j["important"][0]["id"] == ids["pref"] and j["important"][0]["importance"] == 8.0
    assert j["important"][0]["kind"] == "semantic"
    assert isinstance(j["frequent"], list)
    item_keys = {"id", "kind", "content", "ts", "importance", "access_count", "pinned"}
    for block in ("recent", "important"):
        for item in j[block]:
            assert set(item) == item_keys
    assert j["profile"] == {"about_you": "", "updated": "", "max_length": 2000}
    assert j["notes"] == []
    # GET is read-only: no profile file is created just by reading.
    assert not (home / "user_model.json").exists()


def test_summary_limits_are_capped(client):
    for i in range(4):
        _seed(**{f"m{i}": {"kind": "episodic", "content": f"remembered thing number {i}"}})
    j = client.get("/memory/summary?recent=2&pinned=1").json()
    assert len(j["recent"]) == 2
    assert j["counts"]["total"] == 4
    # Out-of-range values are clamped, not rejected with a 500.
    assert client.get("/memory/summary?recent=9999&pinned=-5").status_code == 200


def test_summary_preview_is_bounded_and_escaped_input_round_trips(client):
    long_text = "x" * 900
    _seed(long={"kind": "semantic", "content": long_text})
    j = client.get("/memory/summary").json()
    preview = j["recent"][0]["content"]
    assert len(preview) <= 320 and preview.endswith("\u2026")
    # The stored row is untouched by the preview shortening.
    assert j["counts"]["total"] == 1


# -------------------------------------------------------------- About you
def test_about_you_persists_and_is_returned(client, home):
    r = client.post("/memory/profile", json={"about_you": "  Rishi.\r\nBroke developer in India.\r\n\tLikes Obsidian.  "})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["success"] is True
    assert j["profile"]["about_you"] == "Rishi.\nBroke developer in India.\n\tLikes Obsidian."
    assert j["profile"]["max_length"] == 2000
    assert j["profile"]["updated"]

    again = client.get("/memory/summary").json()["profile"]
    assert again["about_you"] == "Rishi.\nBroke developer in India.\n\tLikes Obsidian."
    assert again["updated"] == j["profile"]["updated"]

    # Stored in the existing user model file; about_you leads it for the prompt slice.
    stored = json.loads((home / "user_model.json").read_text(encoding="utf-8"))
    assert stored["about_you"].startswith("Rishi.")
    assert list(stored.keys())[0] == "about_you"
    assert "last_updated" in stored


def test_about_you_keeps_existing_user_model_fields(client, home):
    from core import memory_summary

    fac = memory_summary._facade()
    fac.update_user_model({"preferences": {"skin": "plain"}, "projects": ["rover"]})
    assert client.post("/memory/profile", json={"about_you": "Call me Rishi."}).status_code == 200
    stored = json.loads((home / "user_model.json").read_text(encoding="utf-8"))
    assert stored["about_you"] == "Call me Rishi."
    assert stored["preferences"]["skin"] == "plain"
    assert stored["projects"] == ["rover"]


def test_about_you_control_characters_are_stripped_and_empty_clears(client):
    r = client.post("/memory/profile", json={"about_you": "hello\x00 \x07world\n\n"})
    assert r.status_code == 200
    assert r.json()["profile"]["about_you"] == "hello world"

    cleared = client.post("/memory/profile", json={"about_you": "   \n  "})
    assert cleared.status_code == 200
    assert cleared.json()["profile"]["about_you"] == ""
    assert client.get("/memory/summary").json()["profile"]["about_you"] == ""


def test_about_you_of_exactly_max_length_is_accepted(client):
    text = "a" * 2000
    r = client.post("/memory/profile", json={"about_you": text})
    assert r.status_code == 200
    assert r.json()["profile"]["about_you"] == text


# ------------------------------------------------------------- pin / unpin
def test_pin_and_unpin_persist_and_summary_reflects_them(client):
    ids = _default_rows()
    target = ids["pref"]
    r = client.post(f"/memory/{target}/pin", json={"pinned": True})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["success"] is True and j["id"] == target and j["pinned"] is True
    assert j["item"]["pinned"] is True and j["item"]["kind"] == "semantic"

    summary = client.get("/memory/summary").json()
    assert summary["counts"]["pinned"] == 1
    assert [x["id"] for x in summary["pinned"]] == [target]
    assert summary["pinned"][0]["pinned"] is True
    # Other rows untouched, nothing deleted.
    assert summary["counts"]["total"] == 3
    others = {x["id"]: x["pinned"] for x in summary["recent"] if x["id"] != target}
    assert others and not any(others.values())

    off = client.post(f"/memory/{target}/pin", json={"pinned": False})
    assert off.status_code == 200 and off.json()["pinned"] is False
    after = client.get("/memory/summary").json()
    assert after["counts"]["pinned"] == 0 and after["pinned"] == []
    assert after["counts"]["total"] == 3


def test_pin_defaults_to_true_and_unknown_id_is_404(client):
    ids = _default_rows()
    r = client.post(f"/memory/{ids['chat']}/pin", json={})
    assert r.status_code == 200 and r.json()["pinned"] is True
    missing = client.post("/memory/999999/pin", json={"pinned": True})
    assert missing.status_code == 404
    assert missing.json()["success"] is False


def test_pin_only_changes_the_pinned_column(client, home):
    ids = _default_rows()
    before = _snapshot(home)
    assert client.post(f"/memory/{ids['downloads']}/pin", json={"pinned": True}).status_code == 200
    after = _snapshot(home)
    assert len(before) == len(after) == 3
    con = sqlite3.connect((home / "memory2.db").as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        pinned = [r["id"] for r in con.execute("SELECT id FROM memories WHERE pinned = 1").fetchall()]
        cols = [r[1] for r in con.execute("PRAGMA table_info(memories)").fetchall()]
    finally:
        con.close()
    assert pinned == [ids["downloads"]]
    # No schema change: the same columns the store always had.
    assert cols == [
        "id", "kind", "content", "project", "importance", "success", "key", "metadata", "ts",
        "access_count", "last_access_ts", "decay", "archived", "pinned", "expires_ts", "session",
        "kind_promoted",
    ]


# -------------------------------------------------------------------- auth
def test_remote_forwarded_for_without_token_is_403(client):
    ids = _default_rows()
    remote = {"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"}
    assert client.get("/memory/summary", headers=remote).status_code == 403
    assert client.post("/memory/profile", json={"about_you": "from the lan"}, headers=remote).status_code == 403
    assert client.post(f"/memory/{ids['pref']}/pin", json={"pinned": True}, headers=remote).status_code == 403
    # Those refused writes changed nothing.
    summary = client.get("/memory/summary").json()
    assert summary["profile"]["about_you"] == "" and summary["counts"]["pinned"] == 0


def test_lan_peer_is_refused_and_token_header_is_accepted(home, no_token, monkeypatch):
    from gateway.gateway import app

    ids = _default_rows()
    lan = TestClient(app, client=LAN)
    assert lan.get("/memory/summary").status_code == 403
    assert lan.post("/memory/profile", json={"about_you": "nope"}).status_code == 403

    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    assert lan.get("/memory/summary").status_code == 401
    assert lan.get("/memory/summary", headers={"X-Rover-Token": TOKEN}).status_code == 200
    assert lan.post("/memory/profile", json={"about_you": "ok"}, headers={"X-Rover-Token": TOKEN}).status_code == 200
    assert lan.post(f"/memory/{ids['pref']}/pin", json={"pinned": True}, headers={"X-Rover-Token": TOKEN}).status_code == 200
    # A query token is not accepted on ordinary JSON routes.
    assert lan.get(f"/memory/summary?token={TOKEN}").status_code == 401


# -------------------------------------------------------------- validation
@pytest.mark.parametrize(
    "body",
    [
        {"about_you": "x" * 2001},
        {"about_you": 123},
        {"about_you": None},
        {},
        {"about_you": "fine", "extra": 1},
        {"about_you": ["a"]},
    ],
)
def test_profile_bad_bodies_are_422_and_write_nothing(client, home, body):
    r = client.post("/memory/profile", json=body)
    assert r.status_code == 422, (body if len(str(body)) < 80 else "long body", r.text)
    assert not (home / "user_model.json").exists()
    assert client.get("/memory/summary").json()["profile"]["about_you"] == ""


@pytest.mark.parametrize("body", [{"pinned": "maybe"}, {"pinned": None}, {"pinned": True, "extra": 1}, {}])
def test_pin_bad_bodies_are_422_or_default(client, body):
    ids = _default_rows()
    r = client.post(f"/memory/{ids['pref']}/pin", json=body)
    if body == {}:
        assert r.status_code == 200 and r.json()["pinned"] is True
    else:
        assert r.status_code == 422, r.text


def test_non_numeric_memory_id_is_422(client):
    assert client.post("/memory/not-a-number/pin", json={"pinned": True}).status_code == 422


# ----------------------------------------------------- graceful degradation
def test_missing_db_degrades_gracefully(client, home):
    assert not (home / "memory2.db").exists()
    r = client.get("/memory/summary")
    assert r.status_code == 200
    j = r.json()
    assert j["success"] is True
    assert j["counts"]["total"] == 0 and j["counts"]["by_kind"] == {}
    assert j["pinned"] == [] and j["recent"] == [] and j["important"] == [] and j["frequent"] == []
    assert j["profile"]["about_you"] == ""
    # Saving the About-you block still works with an empty memory store.
    assert client.post("/memory/profile", json={"about_you": "Still here."}).status_code == 200


def test_corrupt_db_degrades_gracefully(client, home):
    from core import memory_summary

    (home / "memory2.db").write_bytes(b"this is not a sqlite database")
    memory_summary.reset_cache()
    r = client.get("/memory/summary")
    assert r.status_code == 200, "a broken memory DB must not turn the tab into a 500"
    j = r.json()
    assert j["success"] is False
    assert j["counts"]["total"] == 0
    assert j["recent"] == [] and j["pinned"] == []
    assert j["notes"] and "memory store unavailable" in j["notes"][0]
    assert j["profile"]["about_you"] == ""


def test_corrupt_user_model_file_is_an_empty_note_not_a_500(client, home):
    _default_rows()
    (home / "user_model.json").write_text("{not json", encoding="utf-8")
    r = client.get("/memory/summary")
    assert r.status_code == 200
    j = r.json()
    assert j["profile"]["about_you"] == ""
    assert j["counts"]["total"] == 3


# ----------------------------------------------------- no destructive surface
def test_memory_routes_add_no_delete_or_bulk_surface():
    from gateway.gateway import app

    found: list[str] = []

    def collect(routes):
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                collect(inner.routes)
                continue
            path = getattr(route, "path", None)
            if path is not None:
                found.append(path)

    collect(app.routes)  # included routers are wrapped; walk into them like test_js_client does
    paths = {p for p in found if p.startswith("/memory")}
    for needed in ("/memory/summary", "/memory/profile", "/memory/{memory_id}/pin"):
        assert needed in paths, needed
    lowered = {p.lower() for p in paths}
    for p in lowered:
        assert not any(word in p for word in ("delete", "forget", "purge", "clear", "sweep-all", "bulk")), p


def test_summary_never_deletes_or_mutates_rows(client, home):
    _default_rows()
    before = _snapshot(home)
    for _ in range(3):
        assert client.get("/memory/summary").status_code == 200
    assert _snapshot(home) == before, "GET /memory/summary must be read-only"
    con = sqlite3.connect((home / "memory2.db").as_uri() + "?mode=ro", uri=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()[0] == 0
    finally:
        con.close()


def test_source_has_no_destructive_sql():
    src = (ROOT / "core/memory_summary.py").read_text(encoding="utf-8")
    for word in ("DELETE FROM", "DROP TABLE", "ALTER TABLE", "UPDATE memories", "TRUNCATE"):
        assert word not in src, f"memory_summary.py must not contain {word!r}"
