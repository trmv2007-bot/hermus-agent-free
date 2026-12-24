"""Quick capture from the Room into a Personal OS task or a local note (roadmap item 12).

Covers ``core/notes.py`` and ``gateway/routes_capture.py`` against an isolated
``ROVER_HOME`` + ``ROVER_DATA_DIR`` (tmp_path) and a fresh in-memory
``PersonalOS``: nothing here reads or writes the person's own home or the repo's
``data/`` directory.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "quick-capture-test-token-12"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "rover-home"
    h.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("ROVER_HOME", str(h))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    import core.personal_os as personal_os_module

    fresh = personal_os_module.PersonalOS(data / "personal_os.json")
    monkeypatch.setattr(personal_os_module, "personal_os", fresh)
    yield data
    routes_feedback.reset_rate_limiter()


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(home, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


def _files(data: Path) -> list[str]:
    return sorted(p.name for p in data.iterdir() if p.is_file())


def _tasks(data: Path) -> list[dict]:
    path = data / "personal_os.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------- tasks
def test_capture_task_saves_to_personal_os_and_recent_lists_it(client, home):
    r = client.post("/api/v1/tasks", json={"text": "Buy milk"})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["ok"] is True and body["kind"] == "task"
    assert body["open_tasks"] == 1
    item = body["item"]
    assert item["id"].startswith("task_") and item["title"] == "Buy milk"
    assert item["status"] == "open"

    saved = _tasks(home)
    assert len(saved) == 1 and saved[0]["id"] == item["id"] and saved[0]["title"] == "Buy milk"
    assert not (home / "notes.json").exists(), "a task never touches the notes file"

    # The existing Personal OS list route sees the same task: one shared store.
    listed = client.get("/personal-os/tasks")
    assert listed.status_code == 200
    assert [t["title"] for t in listed.json()["tasks"]] == ["Buy milk"]

    recent = client.get("/api/v1/capture/recent")
    assert recent.status_code == 200
    snap = recent.json()
    assert snap["open_tasks"] == 1
    assert [t["title"] for t in snap["tasks"]] == ["Buy milk"]
    assert snap["notes"] == []


def test_recent_tasks_are_newest_first_capped_and_skip_done_tasks(client, home):
    for title in ("First", "Second", "Third", "Fourth"):
        assert client.post("/api/v1/tasks", json={"text": title}).status_code == 200
    done = client.post("/api/v1/tasks", json={"text": "Already handled"}).json()["item"]
    assert client.post(f"/personal-os/tasks/{done['id']}/complete").status_code == 200

    snap = client.get("/api/v1/capture/recent").json()
    assert snap["open_tasks"] == 4, "the completed task is not counted as open"
    assert [t["title"] for t in snap["tasks"]] == ["Fourth", "Third", "Second"], "newest 3, done skipped"
    assert set(snap["tasks"][0]) == {"id", "title", "created_at", "status"}
    assert len(client.get("/api/v1/capture/recent?limit=2").json()["tasks"]) == 2
    assert client.get("/api/v1/capture/recent?limit=0").status_code == 422
    assert client.get("/api/v1/capture/recent?limit=99").status_code == 422


# ------------------------------------------------------------------- notes
def test_capture_note_saves_and_recent_lists_newest_first(client, home):
    first = client.post("/api/v1/notes", json={"text": "Idea for the evening"})
    assert first.status_code == 200, first.text[:300]
    body = first.json()
    assert body["ok"] is True and body["kind"] == "note" and body["count"] == 1
    assert body["item"]["id"].startswith("note_") and body["item"]["text"] == "Idea for the evening"

    second = client.post("/api/v1/notes", json={"text": "Call the bank tomorrow"}).json()
    assert second["count"] == 2
    rows = json.loads((home / "notes.json").read_text(encoding="utf-8"))
    assert [r["text"] for r in rows] == ["Idea for the evening", "Call the bank tomorrow"]
    assert not (home / "personal_os.json").exists(), "a note never creates a task"

    snap = client.get("/api/v1/capture/recent").json()
    assert snap["open_tasks"] == 0 and snap["tasks"] == []
    assert [n["text"] for n in snap["notes"]] == ["Call the bank tomorrow", "Idea for the evening"]
    assert len(client.get("/api/v1/capture/recent?limit=1").json()["notes"]) == 1


# --------------------------------------------------------------- validation
def test_text_is_folded_to_one_line_and_capped(client, home):
    messy = "  line one\nline two\r\n\x00\ttabbed   end  "
    task = client.post("/api/v1/tasks", json={"text": messy})
    assert task.status_code == 200, task.text[:200]
    assert task.json()["item"]["title"] == "line one line two tabbed end"

    note = client.post("/api/v1/notes", json={"text": "one\ntwo"})
    assert note.status_code == 200
    assert note.json()["item"]["text"] == "one two"

    # Exact caps pass; one more character is a 422 and writes nothing.
    assert client.post("/api/v1/tasks", json={"text": "t" * 300}).status_code == 200
    before = _tasks(home)
    over_task = client.post("/api/v1/tasks", json={"text": "t" * 301})
    assert over_task.status_code == 422
    assert _tasks(home) == before, "a rejected task wrote nothing"

    assert client.post("/api/v1/notes", json={"text": "n" * 2000}).status_code == 200
    notes_before = (home / "notes.json").read_text(encoding="utf-8")
    over_note = client.post("/api/v1/notes", json={"text": "n" * 2001})
    assert over_note.status_code == 422
    assert (home / "notes.json").read_text(encoding="utf-8") == notes_before, "a rejected note wrote nothing"

    # Newlines collapse before the cap is judged: 250 chars over several lines is fine.
    multiline = ("word " * 50).strip() + "\n" + "x" * 10
    assert len(multiline) == 260
    folded = client.post("/api/v1/tasks", json={"text": multiline})
    assert folded.status_code == 200
    assert "\n" not in folded.json()["item"]["title"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"text": None},
        {"text": ""},
        {"text": "   \n\t  "},
        {"text": 123},
        {"text": ["a", "b"]},
        {"text": "ok", "bogus": 1},
        {"text": "ok", "priority": "urgent"},
        {"title": "only the old field name"},
        {"text": "x" * 4001},
    ],
)
@pytest.mark.parametrize("route", ["/api/v1/tasks", "/api/v1/notes"])
def test_bad_bodies_are_422_and_write_nothing(client, home, route, payload):
    r = client.post(route, json=payload)
    assert r.status_code == 422, (route, payload, r.status_code, r.text[:200])
    assert r.json().get("detail") is not None
    assert _files(home) == []


# --------------------------------------------------------------------- auth
def test_without_a_token_only_this_machine_is_served(client, home):
    assert client.get("/api/v1/capture/recent").status_code == 200
    assert client.post("/api/v1/tasks", json={"text": "local task"}).status_code == 200
    assert client.post("/api/v1/notes", json={"text": "local note"}).status_code == 200

    proxied_get = client.get("/api/v1/capture/recent", headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})
    assert proxied_get.status_code == 403
    proxied_post = client.post(
        "/api/v1/tasks", json={"text": "proxied task"}, headers={"X-Forwarded-For": LAN[0]}
    )
    assert proxied_post.status_code == 403, "a loopback proxy naming a remote caller is remote"
    assert client.post("/api/v1/notes", json={"text": "x"}, headers={"X-Forwarded-For": LAN[0]}).status_code == 403

    from gateway.gateway import app

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/capture/recent").status_code == 403
    assert remote.post("/api/v1/tasks", json={"text": "remote task"}).status_code == 403
    assert remote.post("/api/v1/notes", json={"text": "remote note"}).status_code == 403
    assert [t["title"] for t in _tasks(home)] == ["local task"], "refused requests wrote nothing"
    rows = json.loads((home / "notes.json").read_text(encoding="utf-8"))
    assert [r["text"] for r in rows] == ["local note"]


def test_token_set_requires_the_header_for_local_and_remote(home, no_token, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    from gateway.gateway import app

    local = TestClient(app, client=LOCAL)
    body = {"text": "needs a token"}
    assert local.post("/api/v1/tasks", json=body).status_code == 401
    assert local.post(f"/api/v1/tasks?token={TOKEN}", json=body).status_code == 401, "?token= is ignored on JSON routes"
    assert local.post("/api/v1/tasks", json=body, headers={"X-Rover-Token": "wrong"}).status_code == 401
    assert local.get("/api/v1/capture/recent").status_code == 401
    assert local.get(f"/api/v1/capture/recent?token={TOKEN}").status_code == 401

    ok = local.post("/api/v1/tasks", json=body, headers={"X-Rover-Token": TOKEN})
    assert ok.status_code == 200 and ok.json()["open_tasks"] == 1
    ok_note = local.post("/api/v1/notes", json={"text": "private note"}, headers={"X-Rover-Token": TOKEN})
    assert ok_note.status_code == 200 and ok_note.json()["count"] == 1
    snap = local.get("/api/v1/capture/recent", headers={"X-Rover-Token": TOKEN})
    assert snap.status_code == 200 and snap.json()["open_tasks"] == 1

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/capture/recent").status_code == 401
    assert remote.post("/api/v1/notes", json={"text": "no token"}).status_code == 401
    assert remote.post("/api/v1/notes", json={"text": "with token"}, headers={"X-Rover-Token": TOKEN}).status_code == 200
    assert _tasks(home)[0]["title"] == "needs a token", "rejected writes changed nothing"


# ------------------------------------------------------------- write guards
def test_cross_origin_and_wrong_content_type_are_refused(client, home):
    for origin in ("http://evil.example", "https://evil.example", "null", "file://"):
        r = client.post("/api/v1/tasks", json={"text": "x"}, headers={"Origin": origin})
        assert r.status_code == 403, origin
    ok = client.post("/api/v1/tasks", json={"text": "same origin"}, headers={"Origin": "http://127.0.0.1:8000"})
    assert ok.status_code == 200

    payload = json.dumps({"text": "plain text post"})
    assert client.post("/api/v1/notes", content=payload, headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post("/api/v1/notes", data={"text": "form post"}).status_code == 415
    assert (home / "notes.json").exists() is False, "refused note writes created nothing"
    assert [t["title"] for t in _tasks(home)] == ["same origin"]


# ------------------------------------------------------- storage degradation
def test_recent_is_empty_when_storage_is_missing(client, home):
    r = client.get("/api/v1/capture/recent")
    assert r.status_code == 200
    assert r.json() == {"tasks": [], "notes": [], "open_tasks": 0}
    assert _files(home) == [], "reading never creates a store"


def test_corrupt_notes_file_reads_empty_and_next_note_recovers(client, home):
    (home / "notes.json").write_text("{not json at all", encoding="utf-8")
    assert client.get("/api/v1/capture/recent").json()["notes"] == []
    saved = client.post("/api/v1/notes", json={"text": "fresh start"})
    assert saved.status_code == 200
    rows = json.loads((home / "notes.json").read_text(encoding="utf-8"))
    assert [r["text"] for r in rows] == ["fresh start"]


def test_notes_file_that_cannot_be_written_is_503_and_leaves_no_temp_file(home, no_token):
    from gateway.gateway import app

    (home / "notes.json").mkdir()  # a directory where the file should be
    c = TestClient(app, client=LOCAL)
    r = c.post("/api/v1/notes", json={"text": "will not land"})
    assert r.status_code == 503
    assert "nothing was saved" in r.json()["detail"]
    assert sorted(p.name for p in home.iterdir()) == ["notes.json"], "no tmp file left behind"
    assert c.get("/api/v1/capture/recent").status_code == 200


def test_tasks_file_that_cannot_be_written_is_503_not_a_false_saved(client, home):
    (home / "personal_os.json").mkdir()  # a directory where the file should be
    r = client.post("/api/v1/tasks", json={"text": "will not land"})
    assert r.status_code == 503
    assert "nothing was saved" in r.json()["detail"]
    assert sorted(p.name for p in home.iterdir()) == ["personal_os.json"], "no tmp file left behind"
    snap = client.get("/api/v1/capture/recent").json()
    assert snap["open_tasks"] == 0 and snap["tasks"] == [], "the unsaved task is not kept in memory either"


def test_default_personal_os_store_honours_the_data_dir(tmp_path, monkeypatch):
    """The singleton used by the capture route must resolve under ROVER_DATA_DIR.

    Caught live: the default path used to be cwd-relative ``data/personal_os.json``,
    so an isolated gateway wrote its tasks into the repo's own data folder.
    """
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    from core.personal_os import PersonalOS

    layer = PersonalOS()
    assert layer.path == data / "personal_os.json"
    layer.add_task("from the default store")
    assert (data / "personal_os.json").exists()


# ------------------------------------------------------------------- wiring
def test_routes_are_wired_under_the_gateway_gate():
    source = (ROOT / "gateway" / "gateway.py").read_text(encoding="utf-8")
    assert "from gateway.routes_capture import router as _capture_router" in source
    assert "app.include_router(_capture_router, dependencies=_gate_control)" in source
    assert "router = APIRouter(prefix=\"/api/v1\"" in (ROOT / "gateway" / "routes_capture.py").read_text(encoding="utf-8")


def test_capture_modules_import_no_network_client():
    banned = {"urllib", "requests", "httpx", "socket", "http", "aiohttp", "websocket", "websockets"}
    for rel in ("core/notes.py", "gateway/routes_capture.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not (imported & banned), f"{rel} imports a network client: {sorted(imported & banned)}"
