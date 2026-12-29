"""Local "How you use Rover this week" report (feedback design, Slice 2).

Covers ``core/usage_report.py`` and ``GET /api/v1/usage/report`` against
synthetic stores in an isolated ``ROVER_HOME`` + ``ROVER_DATA_DIR``. Nothing
here reads the person's own home or the repo's ``data/`` directory.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "usage-report-test-token-17"

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=IST)
PROMPT_SECRET = "SECRET-PROMPT-7f3a9c never copy the prompt"
NOTE_SECRET = "NOTE-SECRET-91b2 owner typed this"
ERR_LONG = (
    "No model backend reachable: connection refused after retries to the pooled endpoint "
    "and more text beyond the sixty character cap"
)
ERR_TEXT = " ".join(ERR_LONG.split())[:60]


def _ts(day: int, hour: int, minute: int = 0, second: int = 0) -> str:
    return datetime(2026, 12, day, hour, minute, second, tzinfo=IST).isoformat()


# ------------------------------------------------------------------- fixtures
def _job(job_id: str, kind: str, queued_ts: str, *, status: str | None = None, error: str = "", duration=None, text: str = PROMPT_SECRET) -> list[dict]:
    rows: list[dict] = [
        {
            "ts": queued_ts,
            "job_id": job_id,
            "event": "queued",
            "kind": kind,
            "session_key": "web:local",
            "run_id": "run_" + job_id[-10:],
            "data": {"text": text, "platform": "web", "user_id": "local"},
        },
        {"ts": queued_ts, "job_id": job_id, "event": "started", "attempt": 1},
        {"ts": queued_ts, "job_id": job_id, "event": "turn_started", "data": {"prefer": "chat", "text": text}},
    ]
    if status is not None:
        rows.append(
            {
                "ts": queued_ts,
                "job_id": job_id,
                "event": "finished",
                "status": status,
                "error": error,
                "duration_ms": duration,
            }
        )
    return rows


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    home = tmp_path / "rover-home"
    data = tmp_path / "data"
    home.mkdir()
    (data / "jobs" / "results").mkdir(parents=True)
    monkeypatch.setenv("ROVER_HOME", str(home))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    from core import usage_report
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    # The stores below are pinned to NOW (2026-12-24). The HTTP route has no
    # now parameter, so without a pinned default clock its 7-day window slides
    # past that date and these tests fail on any later calendar day.
    monkeypatch.setattr(
        usage_report,
        "_now_for",
        lambda now=None: NOW if now is None else (now if now.tzinfo is not None else now.astimezone()),
    )

    # --- jobs.jsonl: five in-window turns, one outside, one non-turn job, a truncated tail.
    job_rows: list[dict] = []
    job_rows += _job("job_tttt0001", "runtime.turn", _ts(24, 9, 15), status="succeeded", duration=1200)
    job_rows += _job("job_tttt0002", "runtime.turn", _ts(23, 22, 10), status="failed", error=ERR_LONG, duration=500)
    job_rows += _job("job_tttt0003", "runtime.turn", _ts(23, 22, 30), status="cancelled", error="cancelled", duration=300)
    job_rows += _job("job_tttt0004", "runtime.turn", _ts(24, 10, 0))  # no finished event -> unfinished
    job_rows += _job("job_tttt0005", "runtime.turn", _ts(22, 8, 0), status="failed", error=ERR_LONG, duration=400)
    job_rows += _job("job_old00001", "runtime.turn", _ts(1, 10, 0), status="succeeded", duration=100)
    job_rows += [
        {
            "ts": _ts(24, 3, 0),
            "job_id": "job_sweep001",
            "event": "queued",
            "kind": "memory.sweep",
            "data": {"summary": {"checked": 10}, "text": PROMPT_SECRET},
        },
        {"ts": _ts(24, 3, 0), "job_id": "job_sweep001", "event": "finished", "status": "failed", "error": "sweep broke", "duration_ms": 50},
    ]
    jobs_path = data / "jobs" / "jobs.jsonl"
    jobs_text = "\n".join(json.dumps(row) for row in job_rows)
    jobs_text += '\n{"ts": "2026-12-24T11:00:00+05:30", "job_id": "job_trunc001", "event": "queued", "kind": "runtime.turn", "data": {"te'
    jobs_path.write_text(jobs_text, encoding="utf-8")
    # A couple of result files so data/jobs storage is non-trivial.
    (data / "jobs" / "results" / "job_tttt0001.json").write_text('{"ok": true}', encoding="utf-8")

    # --- token_usage in data/memory.db.
    con = sqlite3.connect(str(data / "memory.db"))
    con.execute(
        """CREATE TABLE token_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT, timestamp TEXT, model TEXT,
            prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
            cost REAL, is_free BOOLEAN
        )"""
    )
    usage_rows = [
        ("web_1", datetime(2026, 12, 24, 9, 15).isoformat(), "pooled/pooled-model", 100, 50, 150, 0.0, 1),
        ("web_2", datetime(2026, 12, 23, 22, 9).isoformat(), "pooled/pooled-model", 200, 50, 250, 0.0, 1),
        ("web_3", datetime(2026, 12, 23, 21, 0).isoformat(), "paid/model", 60, 40, 100, 0.0123, 0),
        ("web_4", datetime(2026, 12, 22, 8, 0).isoformat(), "local/zero-cost", 10, 5, 15, 0.0, 0),
        ("web_old", datetime(2026, 12, 1, 10, 0).isoformat(), "old/model", 999, 999, 1998, 0.5, 0),
    ]
    con.executemany(
        "INSERT INTO token_usage (session_id, timestamp, model, prompt_tokens, completion_tokens, total_tokens, cost, is_free) VALUES (?,?,?,?,?,?,?,?)",
        usage_rows,
    )
    con.commit()
    con.close()

    # --- usage events: last rating per run id wins; old row is outside the window; notes never leave.
    usage_dir = home / "usage"
    usage_dir.mkdir()
    events = [
        {"ts": _ts(24, 8, 0), "kind": "rating", "run_id": "run_aaaa1111", "surface": "room", "rating": "up", "note": NOTE_SECRET},
        {"ts": _ts(24, 8, 5), "kind": "rating", "run_id": "run_aaaa1111", "surface": "room", "rating": "down", "tags": ["wrong", "slow"], "note": NOTE_SECRET},
        {"ts": _ts(23, 10, 0), "kind": "rating", "run_id": "run_bbbb2222", "surface": "room", "rating": "up"},
        {"ts": "2026-11-01T10:00:00+05:30", "kind": "rating", "run_id": "run_old00001", "surface": "room", "rating": "up"},
        {"ts": _ts(24, 8, 30), "kind": "turn_mark", "run_id": "run_aaaa1111", "ttft_ms": 900, "total_ms": 2200, "tier": "pooled"},
    ]
    (usage_dir / "usage_events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    # --- permissions.jsonl: six tools in window (top 5 kept), one outside, one corrupt line.
    perms = []
    for i in range(3):
        perms.append({"ts": _ts(24, 9, i), "tool": "computer_task", "decision": "ask"})
    perms.append({"ts": _ts(24, 9, 10), "tool": "computer_task", "decision": "allow"})
    perms.append({"ts": _ts(23, 11, 0), "tool": "web_search", "decision": "deny"})
    for tool, count in (("shell_execute", 4), ("file_read", 2), ("android_tap", 2), ("rover_state", 1)):
        for i in range(count):
            perms.append({"ts": _ts(24, 10, i), "tool": tool, "decision": "ask" if i else "allow"})
    perms.append({"ts": _ts(1, 10, 0), "tool": "old_tool", "decision": "allow"})
    logs_dir = home / "logs"
    logs_dir.mkdir()
    perm_text = "\n".join(json.dumps(p) for p in perms) + '\n{"ts": "2026-12-24T09:00:00+05:30", "tool": "cut'
    (logs_dir / "permissions.jsonl").write_text(perm_text, encoding="utf-8")

    # --- runtime issues: one in window, one outside.
    issues = [
        {"ts": _ts(24, 9, 0), "component": "memory", "operation": "memory2_persist", "error": "database is locked"},
        {"ts": _ts(1, 9, 0), "component": "memory", "operation": "memory2_persist", "error": "old error"},
    ]
    (logs_dir / "runtime_issues.jsonl").write_text("\n".join(json.dumps(r) for r in issues) + "\n", encoding="utf-8")

    # --- approvals: 1 approved, 1 denied, 2 pending (oldest created 2026-12-23T06:00Z = 24.5 h before NOW).
    memory_dir = home / "memory"
    memory_dir.mkdir()
    approvals = {
        "requests": [
            {"id": "approval_a", "status": "approved", "created_at": "2026-12-23T05:00:00+00:00", "title": "Approve computer_task"},
            {"id": "approval_b", "status": "denied", "created_at": "2026-12-23T05:30:00+00:00"},
            {"id": "approval_c", "status": "pending", "created_at": "2026-12-23T06:00:00+00:00", "args_redacted": {"text": "buy milk"}},
            {"id": "approval_d", "status": "pending", "created_at": "2026-12-24T05:00:00+00:00"},
        ]
    }
    (memory_dir / "approval_requests.json").write_text(json.dumps(approvals), encoding="utf-8")

    # --- storage: checkpoints with a nested file, an empty logs dir, no memory dir.
    (home / "checkpoints" / "deep").mkdir(parents=True)
    (home / "checkpoints" / "deep" / "a.bin").write_bytes(b"x" * 2048)

    yield {"home": home, "data": data}
    routes_feedback.reset_rate_limiter()


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(seeded, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


# --------------------------------------------------------------- build_report
def test_report_counts_turns_models_ratings_tools_approvals_errors_storage(seeded):
    from core import usage_report

    report = usage_report.build_report(7, now=NOW)

    assert report["window_days"] == 7
    assert report["generated_at"] == NOW.isoformat(timespec="seconds")

    turns = report["turns"]
    assert turns["total"] == 5, "only queued runtime.turn jobs in the window (sweep, old job and truncated tail excluded)"
    assert turns["succeeded"] == 1 and turns["failed"] == 2 and turns["cancelled"] == 1 and turns["unfinished"] == 1
    assert turns["median_duration_ms"] == 450
    assert [day["day"] for day in turns["per_day"]] == [
        "2026-12-18", "2026-12-19", "2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
    ]
    by_day = {day["day"]: day for day in turns["per_day"]}
    assert by_day["2026-12-22"] == {"day": "2026-12-22", "turns": 1, "succeeded": 0, "failed": 1, "cancelled": 0, "unfinished": 0}
    assert by_day["2026-12-23"]["turns"] == 2 and by_day["2026-12-23"]["cancelled"] == 1
    assert by_day["2026-12-24"]["turns"] == 2 and by_day["2026-12-24"]["unfinished"] == 1
    assert sum(day["turns"] for day in turns["per_day"]) == turns["total"]
    assert turns["busiest"] == {"start_hour": 8, "end_hour": 11, "label": "08:00 to 11:00", "turns": 3}

    models = {m["model"]: m for m in report["models"]}
    assert set(models) == {"pooled/pooled-model", "paid/model", "local/zero-cost"}
    pooled = models["pooled/pooled-model"]
    assert pooled["turns"] == 2 and pooled["prompt_tokens"] == 300 and pooled["completion_tokens"] == 100
    assert pooled["total_tokens"] == 400 and pooled["cost"] == 0.0 and pooled["cost_label"] == "free (not metered)"
    assert models["local/zero-cost"]["cost_label"] == "free (not metered)", "zero cost prints not metered even without is_free"
    assert models["paid/model"]["cost_label"] == "$0.0123" and models["paid/model"]["cost"] == 0.0123
    assert report["capture"] == {
        "usage_rows": 4,
        "turns": 5,
        "label": "4 usage rows recorded across 5 turns",
    }

    ratings = report["ratings"]
    assert ratings["up"] == 1 and ratings["down"] == 1, "last rating per run id wins inside the window"
    assert ratings["by_tag"] == {"slow": 1, "wrong": 1}
    assert ratings["by_day"] == {"2026-12-23": {"up": 1, "down": 0}, "2026-12-24": {"up": 0, "down": 1}}

    tools = report["top_tools"]
    assert len(tools) == 5, "top 5 tools only"
    assert tools[0] == {"tool": "computer_task", "count": 4, "ask": 3, "deny": 0, "allow": 1}
    assert tools[1] == {"tool": "shell_execute", "count": 4, "ask": 3, "deny": 0, "allow": 1}
    counts = [t["count"] for t in tools]
    assert counts == sorted(counts, reverse=True)
    assert "old_tool" not in {t["tool"] for t in tools}

    approvals = report["approvals"]
    assert approvals["pending"] == 1 and approvals["expired"] == 1, "the 24.5h-old card is past the 24h TTL and no longer waiting"
    assert approvals["approved"] == 1 and approvals["denied"] == 1 and approvals["total"] == 4
    assert approvals["oldest_age_hours"] == 1.5, "age is measured over cards that can still be approved"
    assert approvals["oldest_created_at"].startswith("2026-12-24T10:30:00")
    assert approvals["present"] is True

    assert report["errors"] == [
        {"text": ERR_TEXT, "count": 2, "source": "turns"},
        {"text": "database is locked", "count": 1, "source": "runtime"},
    ], "cancelled turns and outside-window issues are not error clusters; text is capped at 60 chars"

    storage = {row["name"]: row for row in report["storage"]}
    assert [row["name"] for row in report["storage"]] == ["checkpoints", "logs", "memory", "usage", "data/jobs"]
    assert storage["checkpoints"] == {"name": "checkpoints", "bytes": 2048, "human": "2.0 KB", "files": 1, "present": True}
    assert storage["memory"]["present"] is True and storage["memory"]["files"] == 1, "approval_requests.json lives here"
    assert storage["memory"]["bytes"] > 0 and storage["memory"]["human"].endswith(" B")
    assert storage["data/jobs"]["present"] is True and storage["data/jobs"]["bytes"] > 2048
    assert storage["usage"]["present"] is True and storage["usage"]["files"] == 1

    assert report["empty"] == {
        "turns": False, "models": False, "ratings": False, "tools": False,
        "approvals": False, "errors": False, "storage": False, "all": False,
    }


def test_report_never_contains_prompt_text_or_rating_notes(seeded):
    from core import usage_report

    report = usage_report.build_report(7, now=NOW)
    serialized = json.dumps(report, ensure_ascii=False)

    assert PROMPT_SECRET not in serialized
    assert "SECRET-PROMPT" not in serialized
    assert NOTE_SECRET not in serialized and "NOTE-SECRET" not in serialized
    assert "buy milk" not in serialized, "approval args are never copied"
    assert "recent_notes" not in serialized and '"note"' not in serialized
    assert "data.text" not in serialized
    # The only places errors appear are the capped, whitespace-folded clusters.
    assert serialized.count(ERR_LONG) == 0
    assert ERR_TEXT in serialized


def test_missing_files_degrade_to_empty_rows_and_create_nothing(tmp_path):
    from core import usage_report

    home = tmp_path / "nothing-home"
    data = tmp_path / "nothing-data"
    report = usage_report.build_report(7, now=NOW, home=home, data_dir=data)

    assert not home.exists() and not data.exists(), "building the report is read-only"
    assert report["turns"]["total"] == 0 and report["turns"]["median_duration_ms"] is None and report["turns"]["busiest"] is None
    assert len(report["turns"]["per_day"]) == 7
    assert report["models"] == [] and report["capture"]["usage_rows"] == 0
    assert report["ratings"] == {"up": 0, "down": 0, "by_tag": {}, "by_day": {}}
    assert report["top_tools"] == []
    assert report["approvals"]["pending"] == 0 and report["approvals"]["expired"] == 0
    assert report["approvals"]["oldest_age_hours"] is None
    assert report["approvals"]["present"] is False
    assert report["errors"] == []
    assert all(row["present"] is False and row["bytes"] == 0 and row["human"] == "0 B" for row in report["storage"])
    assert report["empty"] == {
        "turns": True, "models": True, "ratings": True, "tools": True,
        "approvals": True, "errors": True, "storage": True, "all": True,
    }
    json.dumps(report)  # JSON-serializable


def test_broken_stores_never_raise(tmp_path):
    from core import usage_report

    home = tmp_path / "broken-home"
    data = tmp_path / "broken-data"
    (data / "jobs").mkdir(parents=True)
    (home / "logs").mkdir(parents=True)
    (home / "memory").mkdir(parents=True)
    (data / "jobs" / "jobs.jsonl").write_text("not json\n{\"half\": ", encoding="utf-8")
    (data / "memory.db").write_text("this is not a sqlite database", encoding="utf-8")
    (home / "logs" / "permissions.jsonl").write_text("{broken\n", encoding="utf-8")
    (home / "logs" / "runtime_issues.jsonl").write_text("[]\nnull\n", encoding="utf-8")
    (home / "memory" / "approval_requests.json").write_text("{not json", encoding="utf-8")
    (home / "usage").mkdir()
    (home / "usage" / "usage_events.jsonl").write_text('{"kind":"rating","run_id":"run_x1","rating":"up","ts":', encoding="utf-8")

    report = usage_report.build_report(7, now=NOW, home=home, data_dir=data)

    assert report["turns"]["total"] == 0
    assert report["models"] == []
    assert report["top_tools"] == [] and report["errors"] == []
    assert report["ratings"]["up"] == 0 and report["ratings"]["down"] == 0
    assert report["approvals"]["total"] == 0 and report["approvals"]["present"] is False
    assert report["empty"]["storage"] is False, "the folders exist even though they are empty"


def test_window_takes_calendar_days_ending_today(seeded):
    from core import usage_report

    one = usage_report.build_report(1, now=NOW)
    assert one["window_days"] == 1
    assert [d["day"] for d in one["turns"]["per_day"]] == ["2026-12-24"]
    assert one["turns"]["total"] == 2, "only today's two queued turns"
    assert one["turns"]["busiest"] == {"start_hour": 8, "end_hour": 11, "label": "08:00 to 11:00", "turns": 2}, "ties pick the earliest 3-hour block"
    # token_usage rows are local-time naive strings; today's row still lands in the window.
    assert [m["model"] for m in one["models"]] == ["pooled/pooled-model"]
    assert one["models"][0]["turns"] == 1
    # 90 days reaches back past the old job too.
    wide = usage_report.build_report(90, now=NOW)
    assert wide["turns"]["total"] == 6 and len(wide["turns"]["per_day"]) == 90
    assert len(wide["models"]) == 4, "old/model enters a 90-day window"


@pytest.mark.parametrize("bad", [0, -1, 91, 365, True, False, 7.5, "7", None])
def test_days_outside_1_to_90_raise_value_error(bad):
    from core import usage_report

    with pytest.raises(ValueError):
        usage_report.build_report(bad, now=NOW)


def test_a_naive_now_is_treated_as_local_time(seeded):
    from core import usage_report

    naive_now = NOW.replace(tzinfo=None)
    report = usage_report.build_report(7, now=naive_now)
    assert report["window_days"] == 7
    assert report["generated_at"]
    assert report["turns"]["total"] == 5


def test_storage_helpers_on_tmp_dirs(tmp_path):
    from core import usage_report

    assert usage_report.human_bytes(0) == "0 B"
    assert usage_report.human_bytes(41) == "41 B"
    assert usage_report.human_bytes(1023) == "1023 B"
    assert usage_report.human_bytes(1024) == "1.0 KB"
    assert usage_report.human_bytes(1536) == "1.5 KB"
    assert usage_report.human_bytes(3236531570) == "3.0 GB"
    assert usage_report.human_bytes(-5) == "0 B" and usage_report.human_bytes("nope") == "0 B"

    root = tmp_path / "tree"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "one.bin").write_bytes(b"x" * 100)
    (root / "a" / "b" / "two.bin").write_bytes(b"y" * 28)
    assert usage_report._dir_size(root) == (128, 2, True)
    assert usage_report._dir_size(root / "missing") == (0, 0, False)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert usage_report._dir_size(empty) == (0, 0, True)
    not_a_dir = tmp_path / "file.txt"
    not_a_dir.write_text("hi", encoding="utf-8")
    assert usage_report._dir_size(not_a_dir) == (0, 0, False)


def test_usage_report_imports_no_network_client():
    banned = {"urllib", "requests", "httpx", "socket", "http", "aiohttp", "websocket", "websockets"}
    for rel in ("core/usage_report.py", "core/usage_log.py", "gateway/routes_feedback.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not (imported & banned), f"{rel} imports a network client: {sorted(imported & banned)}"


# --------------------------------------------------------------------- routes
def test_route_returns_the_report_for_loopback(client):
    r = client.get("/api/v1/usage/report?days=7")
    assert r.status_code == 200, r.text[:300]
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert set(body) == {
        "window_days", "generated_at", "turns", "models", "capture", "ratings",
        "top_tools", "approvals", "errors", "storage", "empty",
    }
    assert body["window_days"] == 7
    assert body["turns"]["total"] == 5
    text = json.dumps(body, ensure_ascii=False)
    assert PROMPT_SECRET not in text and NOTE_SECRET not in text
    assert body["models"][0]["cost_label"] in ("free (not metered)",) or body["models"][0]["cost_label"].startswith("$")

    default = client.get("/api/v1/usage/report")
    assert default.status_code == 200 and default.json()["window_days"] == 7
    assert client.get("/api/v1/usage/report?days=1").status_code == 200
    assert client.get("/api/v1/usage/report?days=90").status_code == 200


@pytest.mark.parametrize("days", ["0", "91", "-3", "abc", "7.5"])
def test_route_rejects_days_outside_1_to_90_with_422(client, days):
    r = client.get(f"/api/v1/usage/report?days={days}")
    assert r.status_code == 422, (days, r.status_code, r.text[:200])


def test_route_missing_stores_returns_200_with_empty_flags(client, tmp_path, monkeypatch):
    empty_home = tmp_path / "empty-home"
    empty_data = tmp_path / "empty-data"
    monkeypatch.setenv("ROVER_HOME", str(empty_home))
    monkeypatch.setenv("ROVER_DATA_DIR", str(empty_data))
    r = client.get("/api/v1/usage/report?days=7")
    assert r.status_code == 200
    body = r.json()
    assert body["empty"]["all"] is True
    assert body["turns"]["total"] == 0 and body["models"] == [] and body["top_tools"] == []
    assert not empty_home.exists() and not empty_data.exists()


# ----------------------------------------------------------------------- auth
def test_token_set_requires_the_header_and_ignores_a_query_token(seeded, no_token, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    from gateway.gateway import app

    c = TestClient(app, client=LOCAL)
    assert c.get("/api/v1/usage/report").status_code == 401
    assert c.get(f"/api/v1/usage/report?token={TOKEN}").status_code == 401, "?token= is ignored on JSON routes"
    assert c.get("/api/v1/usage/report", headers={"X-Rover-Token": "wrong"}).status_code == 401
    ok = c.get("/api/v1/usage/report?days=7", headers={"X-Rover-Token": TOKEN})
    assert ok.status_code == 200 and ok.json()["turns"]["total"] == 5

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/usage/report").status_code == 401
    assert remote.get("/api/v1/usage/report", headers={"X-Rover-Token": TOKEN}).status_code == 200


def test_without_a_token_only_this_machine_is_served(seeded, no_token):
    from gateway.gateway import app

    c = TestClient(app, client=LOCAL)
    assert c.get("/api/v1/usage/report").status_code == 200
    proxied = c.get("/api/v1/usage/report", headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})
    assert proxied.status_code == 403
    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/usage/report").status_code == 403


# ------------------------------------------------------------------------ UI
def test_control_page_carries_the_usage_report_section_and_script(client):
    page = client.get("/control")
    assert page.status_code == 200
    html = page.text
    assert 'id="usageReport"' in html
    assert "How you use Rover this week" in html
    assert '<script src="/static/usage-report.js" defer></script>' in html
    systems_at = html.index('id="tab-systems"')
    report_at = html.index('id="usageReport"')
    panels_at = html.index('id="consolePanels"')
    assert systems_at < report_at < panels_at, "the report is the first section inside Diagnostics, above the console panels"

    asset = client.get("/static/usage-report.js")
    assert asset.status_code == 200
    assert "javascript" in asset.headers["content-type"]
    assert "/api/v1/usage/report" in asset.text
    assert "setInterval(" not in asset.text
