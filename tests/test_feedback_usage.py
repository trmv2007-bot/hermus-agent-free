"""Local feedback + usage events (roadmap item 6, Slice 1).

Covers ``core/usage_log.py`` and ``gateway/routes_feedback.py`` in an isolated
``ROVER_HOME`` (tmp_path): nothing here touches the person's own home or the
repo's ``data/`` directory.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "feedback-test-token-41"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "rover-home"
    h.mkdir()
    monkeypatch.setenv("ROVER_HOME", str(h))
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    yield h
    routes_feedback.reset_rate_limiter()


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(home, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


def _lines(home: Path) -> list[dict]:
    path = home / "usage" / "usage_events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _post(client, **body):
    return client.post("/api/v1/feedback", json=body)


# --------------------------------------------------------------- usage_log
def test_record_keeps_only_allowlisted_keys_and_stamps_local_time(home):
    from core import usage_log

    assert usage_log.record(
        "rating",
        run_id="run_09358686",
        job_id="job_9b2945af36",
        surface="room",
        rating="down",
        tags=["wrong"],
        note="said local when it was cloud",
        text="hi",
        bogus=1,
    ) is True
    rows = _lines(home)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {"ts", "kind", "run_id", "job_id", "surface", "rating", "tags", "note"}
    assert "text" not in row and "bogus" not in row
    assert row["kind"] == "rating" and row["rating"] == "down" and row["run_id"] == "run_09358686"
    assert datetime.fromisoformat(row["ts"]).utcoffset() is not None, "ts carries the local offset"
    # Unknown kinds and invalid ids are dropped, never written.
    assert usage_log.record("bogus_kind", run_id="run_09358686") is False
    assert usage_log.record("rating", run_id="bad id", rating="up") is False
    assert usage_log.record("rating", run_id="run_09358686", rating="maybe") is False
    assert len(_lines(home)) == 1
    # The default settings file is created beside the log, and nothing rotated yet.
    settings = json.loads((home / "usage" / "settings.json").read_text(encoding="utf-8"))
    assert settings["enabled"] is True
    assert not (home / "usage" / "usage_events.jsonl.1").exists()


def test_writer_folds_note_to_one_line_truncates_and_caps_tags(home):
    from core import usage_log

    note = "line one\nline two\r\n\x00" + "x" * 400
    assert usage_log.record(
        "rating", run_id="run_abcd1234", rating="down", tags=["wrong", "slow", "unsafe", "confusing", "slow"], note=note
    )
    row = _lines(home)[-1]
    assert len(row["note"]) == usage_log.NOTE_MAX
    assert "\n" not in row["note"] and "\r" not in row["note"] and "\x00" not in row["note"]
    assert row["note"].startswith("line one line two x")
    assert row["tags"] == ["wrong", "slow", "unsafe"]
    # A non-allowlisted tag is dropped by the writer.
    assert usage_log.record("rating", run_id="run_abcd1234", rating="up", tags=["nope", "slow"])
    assert _lines(home)[-1]["tags"] == ["slow"]


def test_turn_mark_and_survey_validation(home):
    from core import usage_log

    assert usage_log.record("turn_mark", run_id="run_mark0001", ttft_ms=1840, total_ms=9999999, tier="pooled")
    row = _lines(home)[-1]
    assert row["kind"] == "turn_mark" and row["ttft_ms"] == 1840 and row["total_ms"] == 600_000
    assert row["tier"] == "pooled"
    assert usage_log.record("turn_mark", run_id="run_mark0001", ttft_ms="fast", total_ms=1) is False
    assert usage_log.record("ui_survey", version="v1", answer="useful", note="")
    assert usage_log.record("ui_survey", version="v1", answer="not_sure", note="line\nbreak")
    assert usage_log.record("ui_survey", version="v1", answer="bogus") is False
    surveys = [r for r in _lines(home) if r["kind"] == "ui_survey"]
    assert [s["answer"] for s in surveys] == ["useful", "not_sure"]
    assert "note" not in surveys[0] and surveys[1]["note"] == "line break"
    latest = usage_log.latest_by_run("ui_survey")
    assert latest["v1"]["answer"] == "not_sure"


def test_turn_mark_is_noop_when_disabled_ratings_still_recorded(home):
    from core import usage_log

    assert usage_log.record("turn_mark", run_id="run_mark0001", ttft_ms=120, total_ms=400, tier="pooled") is True
    (home / "usage" / "settings.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
    assert usage_log.record("turn_mark", run_id="run_mark0002", ttft_ms=100, total_ms=200) is False
    assert usage_log.record("rating", run_id="run_mark0001", rating="up") is True
    assert usage_log.record("ui_survey", version="v1", answer="useful") is True
    assert [r["kind"] for r in _lines(home)] == ["turn_mark", "rating", "ui_survey"]


def test_survey_state_is_mirrored_in_settings_and_survives_log_loss(home):
    from core import usage_log

    assert usage_log.survey_state() == {"version": "v1", "answered": False, "answer": None}
    assert usage_log.record("ui_survey", version="v1", answer="useful") is True
    settings = json.loads((home / "usage" / "settings.json").read_text(encoding="utf-8"))
    assert settings["survey_answers"] == {"v1": "useful"}
    assert usage_log.survey_state() == {"version": "v1", "answered": True, "answer": "useful"}

    # Retention pruning or rotation dropping the event row must not make the survey ask again.
    (home / "usage" / "usage_events.jsonl").write_text("", encoding="utf-8")
    assert usage_log.survey_state() == {"version": "v1", "answered": True, "answer": "useful"}

    # A reset moves to the next version never asked before, keeping the old answer on record.
    assert usage_log.reset_survey() == "v2"
    assert usage_log.survey_state() == {"version": "v2", "answered": False, "answer": None}
    assert usage_log.record("ui_survey", version="v2", answer="dismissed") is True
    assert usage_log.survey_state() == {"version": "v2", "answered": True, "answer": "dismissed"}
    assert usage_log.reset_survey() == "v3"
    settings = json.loads((home / "usage" / "settings.json").read_text(encoding="utf-8"))
    assert settings["survey_version"] == "v3"
    assert settings["survey_answers"] == {"v1": "useful", "v2": "dismissed"}


def test_one_time_survey_answer_from_a_legacy_event_still_counts(home):
    from core import usage_log

    # An event log written before survey_answers existed in settings.json.
    usage = home / "usage"
    usage.mkdir(parents=True, exist_ok=True)
    row = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "kind": "ui_survey", "version": "v1", "answer": "not_sure"}
    (usage / "usage_events.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert usage_log.survey_state() == {"version": "v1", "answered": True, "answer": "not_sure"}
    # Reset sees the event-only answer too, so it never reuses v1.
    assert usage_log.reset_survey() == "v2"


def test_settings_update_and_broken_settings_file_fall_back_to_defaults(home):
    from core import usage_log

    assert usage_log.update_settings(enabled=False)["enabled"] is False
    assert usage_log.get_settings()["enabled"] is False
    assert usage_log.update_settings(enabled=True)["enabled"] is True
    # Invalid survey versions are ignored, both on update and when read back.
    usage_log.update_settings(survey_version="not a version")
    assert usage_log.get_settings()["survey_version"] == "v1"
    (home / "usage" / "settings.json").write_text("{broken json", encoding="utf-8")
    data = usage_log.get_settings()
    assert data["enabled"] is True and data["survey_version"] == "v1" and data["survey_answers"] == {}
    # A settings file that only holds {"enabled": false} still yields every default key.
    (home / "usage" / "settings.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
    data = usage_log.get_settings()
    assert data["enabled"] is False and data["survey_version"] == "v1" and data["survey_answers"] == {}


def test_prune_drops_rows_older_than_180_days(home):
    from core import usage_log

    now = datetime.now().astimezone()
    old = (now - timedelta(days=200)).isoformat(timespec="seconds")
    fresh = (now - timedelta(days=2)).isoformat(timespec="seconds")
    usage = home / "usage"
    usage.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": old, "kind": "rating", "run_id": "run_old00001", "surface": "room", "rating": "up"},
        {"ts": fresh, "kind": "rating", "run_id": "run_new00001", "surface": "room", "rating": "down"},
    ]
    (usage / "usage_events.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    # The first append of a process prunes the file before writing.
    assert usage_log.record("rating", run_id="run_new00002", rating="up") is True
    assert [r["run_id"] for r in usage_log.read_events(None)] == ["run_new00001", "run_new00002"]
    # Explicit prune() drops an old row again, and tolerates a corrupt tail line.
    with (usage / "usage_events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": old, "kind": "rating", "run_id": "run_old00003", "rating": "down"}) + "\n")
        fh.write('{"ts": "not-a-date", "kind": "rating"\n')
    assert usage_log.prune() == 2
    assert [r["run_id"] for r in usage_log.read_events(None)] == ["run_new00001", "run_new00002"]
    # A 10-day-old row survives prune (under 180 days) but sits outside a 7-day window.
    ten_days = (now - timedelta(days=10)).isoformat(timespec="seconds")
    with (usage / "usage_events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": ten_days, "kind": "rating", "run_id": "run_ten00001", "rating": "up"}) + "\n")
    assert [r["run_id"] for r in usage_log.read_events(7)] == ["run_new00001", "run_new00002"]
    assert len(usage_log.read_events(None)) == 3
    assert usage_log.prune() == 0


def test_rotate_at_1mb_keeps_exactly_one_old_file(home):
    from core import usage_log

    usage = home / "usage"
    usage.mkdir(parents=True, exist_ok=True)
    path = usage / "usage_events.jsonl"
    old_path = usage / "usage_events.jsonl.1"
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    filler = json.dumps({"ts": now, "kind": "ui_survey", "version": "v1", "answer": "not_sure", "note": "x" * 200}) + "\n"
    count = (usage_log.MAX_BYTES // len(filler.encode("utf-8"))) + 2
    path.write_bytes((filler * count).encode("utf-8"))
    assert path.stat().st_size > usage_log.MAX_BYTES

    assert usage_log.record("rating", run_id="run_rot00001", rating="up") is True
    assert old_path.exists() and path.exists()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1, "the new line starts a fresh file"
    assert len(old_path.read_text(encoding="utf-8").splitlines()) == count, "the old file moved to .1 intact"
    assert not (usage / "usage_events.jsonl.2").exists()
    # Reading spans both files, oldest first.
    ids = {e.get("run_id") for e in usage_log.read_events(None) if e.get("kind") == "rating"}
    assert ids == {"run_rot00001"}

    # Rotate again: .1 is replaced (never a .2), so the pair stays under ~2 MB.
    path.write_bytes((filler * count).encode("utf-8"))
    assert usage_log.record("rating", run_id="run_rot00002", rating="down") is True
    assert [p.name for p in sorted(usage.glob("usage_events.jsonl*"))] == ["usage_events.jsonl", "usage_events.jsonl.1"]
    assert "run_rot00001" not in old_path.read_text(encoding="utf-8"), "the old .1 is discarded, not stacked"
    assert "run_rot00002" in path.read_text(encoding="utf-8")
    ids = {e.get("run_id") for e in usage_log.read_events(None) if e.get("kind") == "rating"}
    assert ids == {"run_rot00002"}
    assert path.stat().st_size + old_path.stat().st_size <= 2 * usage_log.MAX_BYTES + 512


def test_usage_dir_is_never_created_inside_the_repo_data_dir(home):
    from core import usage_log

    repo_usage = ROOT / "data" / "usage"
    existed = repo_usage.exists()
    assert usage_log.record("rating", run_id="run_data0001", rating="up") is True
    assert (home / "usage" / "usage_events.jsonl").exists()
    assert repo_usage.exists() == existed, "usage events live under ROVER_HOME, never in repo data/"
    assert not str(usage_log.events_path().resolve()).lower().startswith(str((ROOT / "data").resolve()).lower())


def test_telemetry_never_raises_when_the_home_is_unwritable(tmp_path, monkeypatch):
    from core import usage_log

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("ROVER_HOME", str(blocker))
    assert usage_log.record("rating", run_id="run_fail0001", rating="up") is False
    assert usage_log.read_events(None) == []


def test_storage_modules_import_no_network_client():
    banned = {"urllib", "requests", "httpx", "socket", "http", "aiohttp", "websocket", "websockets"}
    for rel in ("core/usage_log.py", "gateway/routes_feedback.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not (imported & banned), f"{rel} imports a network client: {sorted(imported & banned)}"


# ------------------------------------------------------------------ routes
def test_post_returns_ok_and_summary_reports_the_verdict(client, home):
    r = _post(client, run_id="run_abcd1234", rating="down", surface="room")
    assert r.status_code == 200, r.text[:300]
    assert r.json() == {"ok": True, "id": "run_abcd1234", "saved": True}
    assert len(_lines(home)) == 1
    assert _lines(home)[0]["rating"] == "down" and _lines(home)[0]["kind"] == "rating"

    summary = client.get("/api/v1/feedback/summary?days=7")
    assert summary.status_code == 200
    body = summary.json()
    assert set(body) == {"up", "down", "by_tag", "by_day", "recent_notes", "totals"}
    assert body["up"] == 0 and body["down"] == 1
    assert body["by_tag"] == {} and body["recent_notes"] == []
    assert body["totals"]["ratings"] == 1 and body["totals"]["days"] == 7


def test_note_over_280_is_422_at_the_route_and_truncated_in_the_writer(client, home):
    from core import usage_log

    too_long = _post(client, run_id="run_note0001", rating="up", note="y" * 281)
    assert too_long.status_code == 422
    assert too_long.json().get("detail") is not None
    assert _lines(home) == [], "a rejected body writes nothing"

    exact = _post(client, run_id="run_note0001", rating="up", note="y" * 280)
    assert exact.status_code == 200
    assert len(_lines(home)[-1]["note"]) == 280
    # The route never echoes the note back.
    assert "y" * 20 not in exact.text

    # The writer itself truncates, so a direct caller cannot exceed the cap either.
    assert usage_log.record("rating", run_id="run_note0002", rating="down", note="z" * 999)
    assert len(_lines(home)[-1]["note"]) == 280


@pytest.mark.parametrize(
    "payload",
    [
        {"run_id": "run_ab", "rating": "up"},
        {"run_id": "run_ABCD1234", "rating": "up"},
        {"run_id": "xrun_abcd1234", "rating": "up"},
        {"run_id": "run_" + "a" * 33, "rating": "up"},
        {"run_id": "run_abcd1234", "rating": "meh"},
        {"run_id": "run_abcd1234"},
        {"rating": "up"},
        {"run_id": "run_abcd1234", "rating": "up", "surface": "cli"},
        {"run_id": "run_abcd1234", "rating": "up", "tags": ["other"]},
        {"run_id": "run_abcd1234", "rating": "up", "tags": ["wrong", "slow", "unsafe", "confusing"]},
        {"run_id": "run_abcd1234", "rating": "up", "tags": "wrong"},
        {"run_id": "run_abcd1234", "rating": "up", "job_id": "nope"},
        {"run_id": "run_abcd1234", "rating": "up", "bogus": 1},
        {"run_id": "run_abcd1234", "rating": "up", "text": "the reply"},
    ],
)
def test_bad_bodies_are_422_and_write_nothing(client, home, payload):
    r = client.post("/api/v1/feedback", json=payload)
    assert r.status_code == 422, (payload, r.status_code, r.text[:200])
    assert _lines(home) == []


def test_rating_is_last_wins_by_run_id_and_history_stays_append_only(client, home):
    from core import usage_log

    assert _post(client, run_id="run_aaaa1111", rating="up").status_code == 200
    assert _post(client, run_id="run_aaaa1111", rating="down", tags=["wrong"]).status_code == 200
    assert _post(client, run_id="job_bbbb2222", rating="up", job_id="job_bbbb2222").status_code == 200
    # Fresh client so the summary's auth is the same loopback peer.
    summary = client.get("/api/v1/feedback/summary?days=7").json()
    assert summary["up"] == 1 and summary["down"] == 1
    assert summary["by_tag"] == {"wrong": 1}
    assert summary["totals"]["ratings"] == 2
    assert len(_lines(home)) == 3, "the earlier verdict stays in the file; the reader folds it"
    latest = usage_log.latest_by_run("rating")
    assert latest["run_aaaa1111"]["rating"] == "down"
    assert latest["job_bbbb2222"]["rating"] == "up"


def test_summary_shape_tags_notes_days_and_recent_cap(client, home):
    from core import usage_log

    assert _post(client, run_id="run_sum00001", rating="up", note="clear answer").status_code == 200
    assert _post(client, run_id="run_sum00002", rating="down", tags=["slow", "wrong"], note="took a while").status_code == 200
    for i in range(25):
        assert _post(client, run_id=f"run_many{i:04d}", rating="down", tags=["slow"], note=f"note {i}").status_code == 200

    body = client.get("/api/v1/feedback/summary?days=7").json()
    assert body["up"] == 1 and body["down"] == 26
    assert body["by_tag"] == {"slow": 26, "wrong": 1}
    assert body["totals"] == {"ratings": 27, "up": 1, "down": 26, "notes": 27, "events": 27, "days": 7}
    days = list(body["by_day"])
    assert days == sorted(days) and len(days) >= 1
    assert sum(v["up"] + v["down"] for v in body["by_day"].values()) == 27
    notes = body["recent_notes"]
    assert len(notes) == 20, "recent_notes is capped at 20"
    assert set(notes[0]) == {"ts", "run_id", "rating", "note"}
    assert notes[0]["note"] == "note 24", "newest first"
    # A window with no events is all zeros, never a 500.
    empty = client.get("/api/v1/feedback/summary?days=1")
    assert empty.status_code == 200
    # Bad days values are a 422.
    assert client.get("/api/v1/feedback/summary?days=0").status_code == 422
    assert client.get("/api/v1/feedback/summary?days=9999").status_code == 422
    # Direct writer events for another day bucket still count for the summary.
    assert usage_log.record("rating", run_id="run_sum00003", rating="up")
    assert client.get("/api/v1/feedback/summary").json()["totals"]["days"] == 7


# ------------------------------------------------------------------- auth
def test_token_set_requires_the_header_and_ignores_a_query_token(home, no_token, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    from gateway.gateway import app

    c = TestClient(app, client=LOCAL)
    body = {"run_id": "run_auth0001", "rating": "up"}
    assert c.post("/api/v1/feedback", json=body).status_code == 401
    assert c.post(f"/api/v1/feedback?token={TOKEN}", json=body).status_code == 401, "?token= is ignored on JSON routes"
    assert c.post("/api/v1/feedback", json=body, headers={"X-Rover-Token": "wrong"}).status_code == 401
    ok = c.post("/api/v1/feedback", json=body, headers={"X-Rover-Token": TOKEN})
    assert ok.status_code == 200 and ok.json()["saved"] is True

    assert c.get("/api/v1/feedback/summary").status_code == 401
    assert c.get(f"/api/v1/feedback/summary?token={TOKEN}").status_code == 401
    summary = c.get("/api/v1/feedback/summary?days=7", headers={"X-Rover-Token": TOKEN})
    assert summary.status_code == 200 and summary.json()["up"] == 1

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/feedback/summary").status_code == 401
    assert remote.get("/api/v1/feedback/summary", headers={"X-Rover-Token": TOKEN}).status_code == 200
    remote_post = remote.post(
        "/api/v1/feedback", json={"run_id": "run_auth0002", "rating": "down"}, headers={"X-Rover-Token": TOKEN}
    )
    assert remote_post.status_code == 200
    assert len(_lines(home)) == 2


def test_without_a_token_only_this_machine_is_served(home, no_token):
    from gateway.gateway import app

    c = TestClient(app, client=LOCAL)
    assert c.get("/api/v1/feedback/summary").status_code == 200
    assert c.post("/api/v1/feedback", json={"run_id": "run_loc00001", "rating": "up"}).status_code == 200

    proxied_get = c.get("/api/v1/feedback/summary", headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})
    assert proxied_get.status_code == 403
    proxied_post = c.post(
        "/api/v1/feedback", json={"run_id": "run_loc00002", "rating": "down"}, headers={"X-Forwarded-For": LAN[0]}
    )
    assert proxied_post.status_code == 403, "a loopback proxy naming a remote caller is remote"
    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/feedback/summary").status_code == 403
    assert remote.post("/api/v1/feedback", json={"run_id": "run_loc00003", "rating": "up"}).status_code == 403
    assert len(_lines(home)) == 1, "refused requests wrote nothing"


# ----------------------------------------------------------- write guards
def test_cross_origin_post_is_rejected(client, home):
    for origin in (
        "http://evil.example",
        "https://evil.example",
        "null",
        "file://",
        "http://127.0.0.1.evil.example",
        "http://localhost:8000.evil",
        "http://127.0.0.1:8000/path",
    ):
        r = client.post("/api/v1/feedback", json={"run_id": "run_orig0001", "rating": "up"}, headers={"Origin": origin})
        assert r.status_code == 403, origin
    assert _lines(home) == []
    for origin in ("http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000", "http://127.0.0.1"):
        r = client.post(
            "/api/v1/feedback", json={"run_id": "run_orig0001", "rating": "up"}, headers={"Origin": origin}
        )
        assert r.status_code == 200, origin
    assert len(_lines(home)) == 4


def test_wrong_content_type_is_415(client, home):
    payload = json.dumps({"run_id": "run_ct000001", "rating": "up"})
    plain = client.post("/api/v1/feedback", content=payload, headers={"Content-Type": "text/plain"})
    assert plain.status_code == 415
    form = client.post("/api/v1/feedback", data={"run_id": "run_ct000001", "rating": "up"})
    assert form.status_code == 415, "a plain HTML form cannot post feedback"
    assert _lines(home) == []
    ok = client.post("/api/v1/feedback", content=payload, headers={"Content-Type": "application/json; charset=utf-8"})
    assert ok.status_code == 200 and ok.json()["saved"] is True


def test_rate_limit_429_after_30_writes_with_retry_after(client, home):
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    for i in range(30):
        r = _post(client, run_id=f"run_rate{i:04d}", rating="up")
        assert r.status_code == 200, (i, r.status_code, r.text[:200])
    blocked = _post(client, run_id="run_rate0030", rating="up")
    assert blocked.status_code == 429
    assert int(blocked.headers.get("Retry-After", "0")) >= 1
    assert len(_lines(home)) == 30
    # Reads are not limited by the write window.
    assert client.get("/api/v1/feedback/summary").status_code == 200
    routes_feedback.reset_rate_limiter()
    assert _post(client, run_id="run_rate0031", rating="down").status_code == 200
