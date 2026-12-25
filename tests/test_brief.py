"""Morning brief + evening digest for the Room (roadmap item 9).

Covers ``core/brief.py`` and ``gateway/routes_brief.py`` against an isolated
``ROVER_HOME`` + ``ROVER_DATA_DIR`` (tmp_path): nothing here reads or writes
the person's own home or the repo's ``data/`` directory.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "brief-test-token-09"
IST = timezone(timedelta(hours=5, minutes=30))


def _at(hour: int, minute: int = 0, day: int = 24) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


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
    yield {"home": h, "data": data}
    routes_feedback.reset_rate_limiter()


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(home, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


# ------------------------------------------------------------------- seeders
def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _seed_tasks(data: Path, rows: list[dict]) -> None:
    _write(data / "personal_os.json", rows)


def _seed_notes(data: Path, rows: list[dict]) -> None:
    _write(data / "notes.json", rows)


def _seed_goals(home: Path, states: list[str]) -> None:
    folder = home / "missions"
    folder.mkdir(parents=True, exist_ok=True)
    for index, state in enumerate(states):
        _write(folder / f"msn_{index:04d}.json", {"mission_id": f"msn_{index:04d}", "goal": "g", "state": state})


def _seed_approvals(home: Path, statuses: list[str]) -> None:
    requests = [
        {"id": f"approval_{i:04d}", "status": status, "created_at": _at(8).isoformat()}
        for i, status in enumerate(statuses)
    ]
    _write(home / "memory" / "approval_requests.json", {"requests": requests})


def _seed_jobs(data: Path, queued: list[datetime]) -> None:
    path = data / "jobs" / "jobs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for index, stamp in enumerate(queued):
            fh.write(json.dumps({
                "ts": stamp.isoformat(),
                "job_id": f"job_brief{index:04d}",
                "event": "queued",
                "kind": "runtime.turn",
                "data": {"text": "PRIVATE-PROMPT-TEXT never copy this"},
            }) + "\n")


# ------------------------------------------------------------------- windows
@pytest.mark.parametrize(
    "hour,minute,kind,quiet",
    [
        (5, 0, "morning", False),
        (7, 30, "morning", False),
        (10, 59, "morning", False),
        (11, 0, "none", False),
        (13, 0, "none", False),
        (16, 59, "none", False),
        (17, 0, "evening", False),
        (19, 30, "evening", False),
        (21, 59, "evening", False),
        (22, 0, "none", True),
        (23, 30, "none", True),
        (0, 0, "none", True),
        (4, 59, "none", True),
    ],
)
def test_windows_follow_local_time(home, hour, minute, kind, quiet):
    from core.brief import build_brief

    out = build_brief(now=_at(hour, minute))
    assert out["kind"] == kind
    assert out["quiet"] is quiet
    assert out["local_date"] == "2026-12-24"
    assert out["generated_at"].startswith("2026-12-24T")
    if kind == "none":
        assert out["lines"] == [] and out["title"] == ""
    elif kind == "morning":
        assert out["title"] == "Morning brief"
    else:
        assert out["title"] == "Evening digest"


def test_naive_now_is_read_as_local_time(home):
    from core.brief import build_brief

    out = build_brief(now=datetime(2026, 12, 24, 18, 0))
    assert out["kind"] == "evening"


# ------------------------------------------------------------- empty stores
def test_empty_stores_give_a_quiet_fallback_and_create_nothing(client, home):
    morning = client.get("/api/v1/brief/today?at=2026-12-24T07:00:00%2B05:30").json()
    assert morning["kind"] == "morning"
    assert morning["title"] == "Morning brief"
    assert morning["lines"] == ["Nothing new since yesterday."]
    assert morning["quiet"] is False

    evening = client.get("/api/v1/brief/today?at=2026-12-24T18:00:00%2B05:30").json()
    assert evening["kind"] == "evening"
    assert evening["title"] == "Evening digest"
    assert evening["lines"] == ["Nothing new today."]

    none = client.get("/api/v1/brief/today?at=2026-12-24T23:00:00%2B05:30").json()
    assert none["kind"] == "none" and none["lines"] == [] and none["quiet"] is True

    assert list(home["home"].iterdir()) == [], "reading a brief never creates a home store"
    for name in ("personal_os.json", "notes.json", "jobs"):
        assert not (home["data"] / name).exists(), f"reading a brief never creates {name}"


# ------------------------------------------------------------ real content
def _seed_full(home: dict) -> None:
    data, root = home["data"], home["home"]
    _seed_tasks(data, [
        {"id": "t1", "title": "Buy milk", "status": "open", "priority": "normal", "due": None, "created_at": 1},
        {"id": "t2", "title": "Call the bank", "status": "open", "priority": "urgent", "due": None, "created_at": 2},
        {"id": "t3", "title": "Water plants", "status": "open", "priority": "low", "due": None, "created_at": 3},
        {"id": "t4", "title": "Already done", "status": "done", "priority": "urgent", "created_at": 4,
         "completed_at": _at(12).timestamp()},
    ])
    _seed_notes(data, [
        {"id": "n1", "text": "Idea one", "created_at": _at(9).timestamp()},
        {"id": "n2", "text": "Idea two", "created_at": _at(10).timestamp()},
        {"id": "n3", "text": "Old note", "created_at": _at(9, day=20).timestamp()},
    ])
    _seed_goals(root, ["executing", "planning", "blocked", "blocked", "blocked", "completed", "cancelled"])
    _seed_approvals(root, ["pending", "pending", "approved", "denied"])
    _seed_jobs(data, [
        _at(9, day=23), _at(14, day=23), _at(20, day=23), _at(22, day=23),  # yesterday: 4
        _at(8, day=24),  # today: 1
        _at(9, day=22),  # older: ignored
    ])


def test_morning_brief_reads_tasks_approvals_goals_and_yesterday(home):
    from core.brief import build_brief

    _seed_full(home)
    out = build_brief(now=_at(7, 30))
    assert out["kind"] == "morning"
    assert out["lines"] == [
        "3 open tasks - next: Call the bank",
        "You have 2 approvals waiting.",
        "3 goals are blocked.",
        "2 goals are in progress.",
        "Yesterday you asked Rover 4 things.",
    ]
    assert "PRIVATE-PROMPT-TEXT" not in json.dumps(out), "job prompts never reach the brief"


def test_evening_digest_reads_today_activity_then_open_items(home):
    from core.brief import build_brief

    _seed_full(home)
    out = build_brief(now=_at(18, 0))
    assert out["kind"] == "evening"
    assert out["lines"] == [
        "You asked Rover 1 thing today.",
        "You finished 1 task today.",
        "You saved 2 notes today.",
        "3 open tasks - next: Call the bank",
        "You have 2 approvals waiting.",
    ]
    assert len(out["lines"]) <= 5


def test_singular_wording_for_one_of_each(home):
    from core.brief import build_brief

    data, root = home["data"], home["home"]
    _seed_tasks(data, [{"id": "t1", "title": "Buy milk", "status": "open", "priority": "normal", "created_at": 1}])
    _seed_goals(root, ["blocked"])
    _seed_approvals(root, ["pending"])
    _seed_jobs(data, [_at(9, day=23)])

    morning = build_brief(now=_at(6, 0))["lines"]
    assert morning == [
        "1 open task - next: Buy milk",
        "You have 1 approval waiting.",
        "1 goal is blocked.",
        "Yesterday you asked Rover 1 thing.",
    ]
    evening = build_brief(now=_at(18, 0))["lines"]
    assert evening == [
        "1 open task - next: Buy milk",
        "You have 1 approval waiting.",
        "1 goal is blocked.",
    ], "today had no turns, no finished tasks and no notes, so only open items remain"


def test_stale_blocked_goals_and_expired_approvals_do_not_lead_the_brief(home):
    from core.brief import build_brief

    data, root = home["data"], home["home"]
    _seed_approvals(root, [])
    _write(root / "memory" / "approval_requests.json", {"requests": [
        # 47.5h old: past the 24h TTL, so it cannot be approved any more.
        {"id": "approval_old", "status": "pending", "created_at": _at(8, day=22).isoformat()},
        {"id": "approval_fresh", "status": "pending", "created_at": _at(6, 30).isoformat()},
    ]})
    folder = root / "missions"
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "msn_stale.json", {"mission_id": "msn_stale", "state": "blocked", "started_at": _at(8, day=10).isoformat()})
    _write(folder / "msn_fresh.json", {"mission_id": "msn_fresh", "state": "blocked", "started_at": _at(8, day=23).isoformat()})
    _write(folder / "msn_waiting.json", {
        "mission_id": "msn_waiting", "state": "blocked", "started_at": _at(8, day=1).isoformat(),
        "approval_request": {"id": "approval_fresh"},
    })

    out = build_brief(now=_at(7, 30))
    assert out["lines"] == [
        "You have 1 approval waiting.",
        "2 goals are blocked.",
    ], "expired approvals and cold blocked history stay out; a waiting approval keeps its goal actionable"


def test_blocked_goal_with_no_readable_timestamp_stays_actionable(home):
    from core.brief import build_brief

    _seed_goals(home["home"], ["blocked"])
    out = build_brief(now=_at(7, 30))
    assert out["lines"] == ["1 goal is blocked."], "unknown age is not the same as stale"


def test_blocked_goal_whose_approval_is_no_longer_pending_folds_when_old(home):
    from core.brief import build_brief

    root = home["home"]
    _write(root / "memory" / "approval_requests.json", {"requests": [
        {"id": "approval_denied", "status": "denied", "created_at": _at(8, day=22).isoformat()},
        {"id": "approval_expired", "status": "pending", "created_at": _at(8, day=22).isoformat()},
    ]})
    folder = root / "missions"
    folder.mkdir(parents=True, exist_ok=True)
    for mid, rid in (("msn_denied", "approval_denied"), ("msn_expired", "approval_expired"), ("msn_gone", "approval_gone")):
        _write(folder / f"{mid}.json", {
            "mission_id": mid, "state": "blocked", "started_at": _at(8, day=10).isoformat(),
            "approval_request": {"id": rid},
        })
    out = build_brief(now=_at(7, 30))
    assert out["lines"] == ["Nothing new since yesterday."], "a closed, expired or missing approval link no longer keeps an old blocked goal in the brief"


def test_blocked_goal_with_epoch_millisecond_stamp_is_read_as_a_date(home):
    from core.brief import build_brief

    folder = home["home"] / "missions"
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "msn_ms.json", {
        "mission_id": "msn_ms", "state": "blocked",
        "created": int(_at(8, day=10).timestamp() * 1000),
    })
    out = build_brief(now=_at(7, 30))
    assert out["lines"] == ["Nothing new since yesterday."], "epoch milliseconds are a readable old date, not an unknown age"


def test_long_task_titles_stay_on_one_capped_line(home):
    from core.brief import MAX_LINES, build_brief

    _seed_full(home)
    _seed_tasks(home["data"], [{"id": "t1", "title": "word " * 80 + "\nsecond line", "status": "open", "priority": "high"}])
    out = build_brief(now=_at(9, 0))
    assert len(out["lines"]) <= MAX_LINES
    first = out["lines"][0]
    assert "\n" not in first and first.startswith("1 open task - next: word word")
    assert first.endswith("...") and len(first) < 110


def test_line_cap_is_at_most_five_even_when_every_source_has_data(home):
    from core.brief import MAX_LINES, build_brief

    _seed_full(home)
    _seed_jobs(home["data"], [_at(10, 30)])  # a second turn today
    out = build_brief(now=_at(18, 0))
    assert len(out["lines"]) == MAX_LINES
    assert all(isinstance(line, str) and "\n" not in line for line in out["lines"])


# ---------------------------------------------------------- broken stores
def test_corrupt_stores_do_not_crash_and_keep_kind(home):
    from core.brief import build_brief

    data, root = home["data"], home["home"]
    (data / "personal_os.json").write_text("{not json", encoding="utf-8")
    (data / "notes.json").write_text("[[[", encoding="utf-8")
    (root / "memory").mkdir(parents=True, exist_ok=True)
    (root / "memory" / "approval_requests.json").write_text("not json at all", encoding="utf-8")
    (root / "missions").mkdir(parents=True, exist_ok=True)
    (root / "missions" / "broken.json").write_text("{oops", encoding="utf-8")
    (root / "missions" / "list.json").write_text("[1, 2, 3]", encoding="utf-8")
    (data / "jobs").mkdir(parents=True, exist_ok=True)
    (data / "jobs" / "jobs.jsonl").write_text("not json\n{\"event\": \"queued\"\n", encoding="utf-8")

    morning = build_brief(now=_at(8, 0))
    assert morning["kind"] == "morning" and morning["title"] == "Morning brief"
    assert morning["lines"] == ["Nothing new since yesterday."]
    evening = build_brief(now=_at(18, 0))
    assert evening["kind"] == "evening"
    assert evening["lines"] == ["Nothing new today."]


def test_explicit_paths_override_the_environment(home, tmp_path):
    from core.brief import build_brief

    other_data = tmp_path / "other-data"
    other_home = tmp_path / "other-home"
    _write(other_data / "personal_os.json", [{"id": "t1", "title": "Other task", "status": "open"}])
    _write(other_home / "memory" / "approval_requests.json", {"requests": [{"status": "pending"}]})
    _seed_goals(other_home, ["executing"])
    out = build_brief(now=_at(9, 0), data_dir=other_data, home=other_home)
    assert out["lines"] == [
        "1 open task - next: Other task",
        "You have 1 approval waiting.",
        "1 goal is in progress.",
    ]


# ------------------------------------------------------------------ route
def test_route_returns_the_documented_shape(client, home):
    r = client.get("/api/v1/brief/today")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert set(body) == {"kind", "title", "lines", "quiet", "generated_at", "local_date"}
    assert body["kind"] in {"morning", "evening", "none"}
    assert isinstance(body["lines"], list) and len(body["lines"]) <= 5
    assert isinstance(body["quiet"], bool)
    assert body["local_date"] == body["generated_at"][:10]
    assert list(home["home"].iterdir()) == []
    for name in ("personal_os.json", "notes.json", "jobs"):
        assert not (home["data"] / name).exists()


def test_route_at_parameter_pins_the_window_and_bad_values_are_ignored(client):
    morning = client.get("/api/v1/brief/today?at=2026-12-24T06:00:00%2B05:30").json()
    assert morning["kind"] == "morning" and morning["local_date"] == "2026-12-24"
    evening = client.get("/api/v1/brief/today?at=2026-12-24T18:30:00%2B05:30").json()
    assert evening["kind"] == "evening"
    midday = client.get("/api/v1/brief/today?at=2026-12-24T13:00:00%2B05:30").json()
    assert midday["kind"] == "none" and midday["quiet"] is False

    for bad in ("not-a-date", "", "2026-13-99T99:99:99", "x" * 64):
        r = client.get("/api/v1/brief/today", params={"at": bad})
        assert r.status_code == 200, (bad, r.status_code)
        assert r.json()["kind"] in {"morning", "evening", "none"}
    assert client.get("/api/v1/brief/today", params={"at": "x" * 65}).status_code == 422


def test_without_a_token_only_this_machine_is_served(client, home):
    assert client.get("/api/v1/brief/today").status_code == 200
    proxied = client.get("/api/v1/brief/today", headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})
    assert proxied.status_code == 403

    from gateway.gateway import app

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/brief/today").status_code == 403


def test_token_set_requires_the_header_for_local_and_remote(home, no_token, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    from gateway.gateway import app

    local = TestClient(app, client=LOCAL)
    assert local.get("/api/v1/brief/today").status_code == 401
    assert local.get(f"/api/v1/brief/today?token={TOKEN}").status_code == 401, "?token= is ignored on JSON routes"
    assert local.get("/api/v1/brief/today", headers={"X-Rover-Token": "wrong"}).status_code == 401
    ok = local.get("/api/v1/brief/today?at=2026-12-24T07:00:00%2B05:30", headers={"X-Rover-Token": TOKEN})
    assert ok.status_code == 200 and ok.json()["kind"] == "morning"

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/brief/today").status_code == 401
    assert remote.get("/api/v1/brief/today", headers={"X-Rover-Token": TOKEN}).status_code == 200


# ------------------------------------------------------------------ wiring
def test_route_is_wired_under_the_gateway_gate():
    source = (ROOT / "gateway" / "gateway.py").read_text(encoding="utf-8")
    assert "from gateway.routes_brief import router as _brief_router" in source
    assert "app.include_router(_brief_router, dependencies=_gate_control)" in source
    router_source = (ROOT / "gateway" / "routes_brief.py").read_text(encoding="utf-8")
    assert 'router = APIRouter(prefix="/api/v1"' in router_source
    assert '@router.get("/brief/today")' in router_source


def test_brief_is_read_only_and_imports_no_network_client():
    banned_network = {"urllib", "requests", "httpx", "socket", "http", "aiohttp", "websocket", "websockets"}
    banned_writers = {"write_text", "write_bytes", "mkdir", "unlink", "open", "touch", "rename"}
    for rel in ("core/brief.py", "gateway/routes_brief.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
            elif isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
                assert name not in banned_writers, f"{rel} calls a writer: {name}"
        assert not (imported & banned_network), f"{rel} imports a network client: {sorted(imported & banned_network)}"
    router_source = (ROOT / "gateway" / "routes_brief.py").read_text(encoding="utf-8")
    for verb in (".post(", ".put(", ".delete(", ".patch("):
        assert verb not in router_source, f"routes_brief must stay read-only ({verb})"
    brief_source = (ROOT / "core" / "brief.py").read_text(encoding="utf-8")
    for banned in ("import scheduler", "from scheduler", "threading", "Timer", "sleep"):
        assert banned not in brief_source, f"core/brief.py must stay a pure on-demand read ({banned})"
