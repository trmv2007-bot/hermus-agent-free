"""Evidence-backed mission report + "Rover learned" summary (roadmap item 14).

Covers ``core/learned_report.py``, ``gateway/routes_learned.py`` and the
``GET /missions/{id}/report`` route in ``gateway/realtime.py`` against an
isolated ``ROVER_HOME`` + ``ROVER_DATA_DIR`` + skills dir (tmp_path): nothing
here reads or writes the person's own home or the repo's ``data/`` directory.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "learned-report-test-token-14"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "rover-home"
    h.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    monkeypatch.setenv("ROVER_HOME", str(h))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    monkeypatch.setattr("core.config.config.skills_dir", str(skills), raising=False)
    # Another test module may have pinned these to its own scratch folder at
    # import time; pin them to this test's isolated data dir explicitly.
    monkeypatch.setattr("core.config.config.memory_db_path", str(data / "memory.db"), raising=False)
    monkeypatch.setattr("core.config.config.personal_space_state_path", str(data / "personal_space.json"), raising=False)
    monkeypatch.setattr("core.config.config.gateway_jobs_log", str(data / "jobs" / "jobs.jsonl"), raising=False)
    from core.mission import mission_engine

    monkeypatch.setattr(mission_engine, "storage_dir", h / "missions")
    yield {"home": h, "data": data, "skills": skills, "tmp": tmp_path}
    from gateway import routes_feedback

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
def _seed_mission(home: dict, report: dict) -> None:
    storage = home["home"] / "missions"
    storage.mkdir(parents=True, exist_ok=True)
    (storage / f"{report['mission_id']}.json").write_text(json.dumps(report), encoding="utf-8")


def _mission_dict(mission_id: str, **overrides) -> dict:
    """Raw stored shape of a mission file (what MissionEngine._save_mission writes)."""
    base = {
        "mission_id": mission_id,
        "goal": "Write a short status file",
        "state": "executing",
        "domain": "generic",
        "confidence_score": 0.0,
        "progress_pct": 0,
        "requirements": [],
        "dag_state": {},
        "subgoals": [],
        "evidence": [],
        "artifacts": [],
        "blocker_reason": None,
        "blocker_instructions": None,
        "approval_request": None,
        "preflight": None,
        "create_prompts_action": None,
        "checkpoint_id": None,
        "started_at": "2026-12-20T09:59:00",
        "finished_at": None,
        "final_proof": "",
        "repair_history": [],
        "error": None,
        "recoverable": True,
        "restarts_used": 0,
    }
    base.update(overrides)
    return base


def _append_job(home: dict, *records: dict) -> None:
    jobs_dir = home["data"] / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    with (jobs_dir / "jobs.jsonl").open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _seed_lessons(db_path: Path, texts: list[str]) -> None:
    from core.reasoning.lessons import LessonsStore

    store = LessonsStore(db_path=str(db_path))
    for index, text in enumerate(texts):
        res = store.add(text, category="tool_failure" if index % 2 else "user_correction", source="test", dedupe=False)
        assert res["success"] is True


def _seed_registry(skills_dir: Path, skills: dict) -> None:
    (skills_dir / "registry.json").write_text(
        json.dumps({"version": 1, "updated": "2026-12-20T10:00:00", "skills": skills}), encoding="utf-8"
    )


def _seed_proposals(data_dir: Path, proposals: list[dict]) -> None:
    (data_dir / "personal_space.json").write_text(
        json.dumps({"enabled": True, "cycles": [], "proposals": proposals}), encoding="utf-8"
    )


def _proposal(pid: str, status: str, title: str = "A small idea") -> dict:
    return {
        "id": pid,
        "title": title,
        "category": "improvement",
        "confidence": 0.7,
        "summary": "A short summary.",
        "why": "why",
        "next_action": "do the thing",
        "status": status,
        "requires_approval": True,
        "created_at": "2026-12-20T10:00:00",
    }


# ------------------------------------------------------------- mission report
def test_mission_report_collects_real_evidence_from_stored_sources(client, home):
    artifact = home["tmp"] / "out" / "status.md"
    artifact.parent.mkdir()
    artifact.write_text("all good\n", encoding="utf-8")
    folder_art = home["home"] / "missions" / "msn_done" / "artifacts" / "notes.txt"
    folder_art.parent.mkdir(parents=True, exist_ok=True)
    folder_art.write_text("notes", encoding="utf-8")
    manifest_dir = home["home"] / "artifacts"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "manifest.json").write_text(
        json.dumps(
            {
                "art_1": {"id": "art_1", "name": "status.md", "path": str(artifact), "mission_id": "msn_done"},
                "art_2": {"id": "art_2", "name": "other.txt", "path": str(home["tmp"] / "other.txt"), "mission_id": "msn_other"},
            }
        ),
        encoding="utf-8",
    )
    _append_job(
        home,
        {"ts": "2026-12-20T10:00:00", "job_id": "job_abc123", "event": "queued", "kind": "runtime.turn", "run_id": "run_1", "data": {"text": "secret prompt text", "mission_id": "msn_done"}},
        {"job_id": "job_abc123", "event": "started", "attempt": 1},
        {"job_id": "job_abc123", "event": "finished", "status": "succeeded", "duration_ms": 12},
        {"ts": "2026-12-20T10:00:01", "job_id": "job_other", "event": "queued", "kind": "runtime.turn", "data": {"mission_id": "msn_other"}},
    )
    (home["data"] / "jobs" / "results").mkdir(parents=True, exist_ok=True)
    (home["data"] / "jobs" / "results" / "job_abc123.json").write_text("{}", encoding="utf-8")
    _seed_mission(
        home,
        _mission_dict(
            "msn_done",
            state="completed",
            finished_at="2026-12-20T10:01:00",
            evidence=[
                {"type": "structural", "check": "ast_syntax", "file": "a.py", "status": "valid"},
                {"type": "behavioral", "check": "test_suite", "status": "failed", "output": "boom"},
            ],
            requirements=[{"id": "req_1", "description": "Produce the file", "satisfied": True, "evidence": ["ast_syntax valid"]}],
            artifacts=[str(artifact)],
            final_proof="Mission successfully verified with domain 'generic' verifier.",
            confidence_score=0.9,
        ),
    )

    r = client.get("/missions/msn_done/report")
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert body["mission_id"] == "msn_done"
    assert body["title"] == "Write a short status file"
    assert body["state"] == "completed"
    assert body["finished_at"] == "2026-12-20T10:01:00"
    assert body["blocker_reason"] is None
    assert body["verified"] is True
    assert body["status_line"].startswith("Verified")
    assert body["unreadable"] is False

    kinds = [e["kind"] for e in body["evidence"]]
    assert kinds.count("verification") == 2
    assert kinds.count("requirement") == 1
    assert kinds.count("artifact") == 2  # status.md once (deduped) + notes.txt in the mission folder
    assert kinds.count("job") == 1  # only the job linked to this mission
    assert kinds.count("timeline") == 1

    for entry in body["evidence"]:
        assert set(entry) == {"kind", "label", "detail", "ok"}
    verification = [e for e in body["evidence"] if e["kind"] == "verification"]
    assert verification[0]["ok"] is True and verification[1]["ok"] is False
    artifact_entries = [e for e in body["evidence"] if e["kind"] == "artifact"]
    assert all(e["ok"] is True for e in artifact_entries)
    assert {e["label"] for e in artifact_entries} == {"status.md", "notes.txt"}
    job = next(e for e in body["evidence"] if e["kind"] == "job")
    assert "job_abc123" in job["label"] and job["ok"] is True
    assert "run_1" in job["detail"] and "result saved" in job["detail"]
    assert "secret prompt text" not in json.dumps(body), "job payload text never reaches the report"
    assert "msn_other" not in json.dumps(body)
    assert body["counts"]["verification"] == 2 and body["counts"]["jobs"] == 1
    assert body["counts"]["evidence"] == len(body["evidence"])


def test_mission_without_verification_is_not_reported_done(client, home):
    _seed_mission(home, _mission_dict("msn_running", state="executing"))
    r = client.get("/missions/msn_running/report")
    assert r.status_code == 200
    body = r.json()
    assert body["verified"] is False
    assert body["evidence"] == []
    assert body["status_line"] == "Not done — the mission is still executing."
    assert body["counts"] == {"evidence": 0, "verification": 0, "artifacts": 0, "jobs": 0}


def test_completed_without_any_verification_record_is_not_confirmed(client, home):
    _seed_mission(
        home,
        _mission_dict(
            "msn_claimed",
            state="completed",
            finished_at="2026-12-20T11:00:00",
            evidence=[],
            requirements=[{"id": "req_1", "description": "Claim only", "satisfied": False, "evidence": []}],
        ),
    )
    body = client.get("/missions/msn_claimed/report").json()
    assert body["verified"] is False, "completed state alone never counts as verified"
    assert "no verification record" in body["status_line"]
    assert "not confirmed done" in body["status_line"]
    assert [e["kind"] for e in body["evidence"]] == ["timeline"], "unsatisfied requirement with no evidence proves nothing"


def test_blocked_and_failed_missions_say_so_in_plain_words(client, home):
    _seed_mission(
        home,
        _mission_dict(
            "msn_blocked",
            state="blocked",
            blocker_reason="Approve the shell command in Safety, then resume.",
        ),
    )
    _seed_mission(
        home,
        _mission_dict("msn_failed", state="failed", error={"stage": "execute", "type": "RuntimeError", "message": "loop died"}),
    )
    blocked = client.get("/missions/msn_blocked/report").json()
    assert blocked["verified"] is False
    assert blocked["blocker_reason"].startswith("Approve the shell command")
    assert blocked["status_line"].startswith("Not done — blocked:")
    kinds = {e["kind"]: e for e in blocked["evidence"]}
    assert kinds["blocker"]["ok"] is False

    failed = client.get("/missions/msn_failed/report").json()
    assert failed["verified"] is False
    assert failed["status_line"] == "Not done — the mission failed: loop died"
    assert {e["kind"]: e for e in failed["evidence"]}["error"]["ok"] is False


def test_unknown_mission_is_404_like_the_detail_route(client, home):
    assert client.get("/missions/msn_missing/report").status_code == 404
    detail = client.get("/missions/msn_missing")
    report = client.get("/missions/msn_missing/report")
    assert detail.status_code == report.status_code == 404
    assert "not found" in report.json()["error"]
    # Path-ish ids can never escape the missions folder.
    for bad in ("..", "..%2Fsecrets", "msn..done", "bad%20id"):
        assert client.get(f"/missions/{bad}/report").status_code == 404, bad


def test_corrupt_mission_file_answers_200_with_empty_evidence_and_mirrors_detail(client, home):
    storage = home["home"] / "missions"
    storage.mkdir(parents=True, exist_ok=True)
    (storage / "msn_corrupt.json").write_text("{not valid json", encoding="utf-8")
    r = client.get("/missions/msn_corrupt/report")
    assert r.status_code == 200
    body = r.json()
    assert body["verified"] is False and body["evidence"] == []
    assert body["unreadable"] is True
    assert "not confirmed done" in body["status_line"]
    assert client.get("/missions/msn_corrupt").status_code == 404, "existing detail route stays untouched"


def test_report_tolerates_corrupt_jobs_log_and_manifest(client, home):
    _seed_mission(home, _mission_dict("msn_tolerant", state="verifying"))
    jobs_dir = home["data"] / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    (jobs_dir / "jobs.jsonl").write_text("not json\n{\"no_job_id\": true}\n\n", encoding="utf-8")
    artifacts_dir = home["home"] / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    (artifacts_dir / "manifest.json").write_text("[1, 2, 3]", encoding="utf-8")
    r = client.get("/missions/msn_tolerant/report")
    assert r.status_code == 200
    assert r.json()["evidence"] == []
    # A listed artifact that no longer exists is reported as not ok, never assumed fine.
    _seed_mission(home, _mission_dict("msn_ghost", state="completed", artifacts=[str(home["tmp"] / "gone.md")]))
    ghost = client.get("/missions/msn_ghost/report").json()
    art = next(e for e in ghost["evidence"] if e["kind"] == "artifact")
    assert art["ok"] is False and "missing" in art["detail"]
    assert ghost["verified"] is False


# --------------------------------------------------------------- learned page
def test_learned_aggregates_lessons_skills_and_proposals(client, home):
    _seed_lessons(home["data"] / "memory.db", [
        "Tool shell_execute failed: permission denied. Prefer a fallback path.",
        "User correction: 'that is not the right folder' - verify this area carefully.",
        "Reflection: ran tests before saving the file.",
    ])
    _seed_registry(home["skills"], {
        "search_the_web": {
            "path": "/x/search_the_web",
            "title": "Search the web",
            "description": "Search the web for the latest release notes",
            "tools": ["web_search"],
            "created": "2026-12-21T18:25:35",
            "source_session": "api",
            "hash": "abc123",
            "evaluation": {"metrics": {"verified": True}},
            "status": "active",
            "version": 2,
            "runs": 5,
            "successes": 4,
        },
        "make_a_note": {
            "path": "/x/make_a_note",
            "title": "Make a note",
            "description": "Write a note",
            "tools": ["file_write"],
            "status": "quarantined",
            "version": 1,
            "runs": 1,
            "successes": 0,
        },
    })
    _seed_proposals(home["data"], [
        _proposal("proposal_a", "pending", "First pending"),
        _proposal("proposal_b", "approved", "Approved one"),
        _proposal("proposal_c", "dismissed", "Dismissed one"),
        _proposal("proposal_d", "pending", "Second pending"),
        _proposal("proposal_e", "queued", "Queued approval"),
    ])

    r = client.get("/api/v1/learned")
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert set(body) >= {"generated_at", "lessons", "skills", "proposals", "proposal_counts", "counts"}

    # lessons: newest first, full text plus plain fields, no approval workflow invented
    assert body["counts"]["lessons"] == 3
    assert len(body["lessons"]) == 3
    assert body["lessons"][0]["text"].startswith("Reflection: ran tests")
    assert [row["id"] for row in body["lessons"]] == sorted((row["id"] for row in body["lessons"]), reverse=True)
    for row in body["lessons"]:
        assert set(row) == {"id", "title", "text", "category", "created_at", "status", "times_applied", "outcome_improved"}
        assert row["status"] == "active"
        assert "approve_path" not in row and "reject_path" not in row

    # skills: registry data + provenance, newest first
    assert body["counts"]["skills"] == 2
    skills = {s["name"]: s for s in body["skills"]}
    web = skills["search_the_web"]
    assert web["title"] == "Search the web" and web["status"] == "active" and web["version"] == 2
    assert web["provenance"] == {
        "source": "harvested",
        "session": "api",
        "verified": True,
        "created": "2026-12-21T18:25:35",
    }
    assert web["tools"] == ["web_search"] and web["runs"] == 5 and web["successes"] == 4
    note = skills["make_a_note"]
    assert note["status"] == "quarantined" and note["provenance"]["source"] == "installed"
    assert note["provenance"]["verified"] is False

    # proposals: counts by bucket, newest first, existing approve/dismiss paths offered
    assert body["proposal_counts"] == {"pending": 2, "approved": 2, "rejected": 1, "total": 5}
    assert body["counts"]["proposals"] == 5
    assert body["counts"]["pending_proposals"] == 2
    assert [p["id"] for p in body["proposals"]] == ["proposal_e", "proposal_d", "proposal_c", "proposal_b", "proposal_a"]
    for prop in body["proposals"]:
        assert set(prop) == {
            "id", "title", "summary", "status", "category", "confidence", "created_at", "approve_path", "reject_path",
        }
        assert prop["approve_path"] == f"/personal-space/proposals/{prop['id']}/approve"
        assert prop["reject_path"] == f"/personal-space/proposals/{prop['id']}/dismiss"


def test_learned_limit_caps_lists_but_not_counts(client, home):
    _seed_lessons(home["data"] / "memory.db", [f"Lesson number {i} about testing carefully." for i in range(6)])
    _seed_proposals(home["data"], [_proposal(f"proposal_{i}", "pending", f"Idea {i}") for i in range(6)])
    _seed_registry(home["skills"], {f"skill_{i}": {"title": f"Skill {i}", "status": "active"} for i in range(6)})
    body = client.get("/api/v1/learned?limit=2").json()
    assert len(body["lessons"]) == 2 and body["counts"]["lessons"] == 6
    assert len(body["skills"]) == 2 and body["counts"]["skills"] == 6
    assert len(body["proposals"]) == 2 and body["proposal_counts"]["pending"] == 6
    assert client.get("/api/v1/learned?limit=0").status_code == 422
    assert client.get("/api/v1/learned?limit=500").status_code == 422


def test_learned_is_empty_when_stores_are_missing(client, home):
    r = client.get("/api/v1/learned")
    assert r.status_code == 200
    body = r.json()
    assert body["lessons"] == [] and body["skills"] == [] and body["proposals"] == []
    assert body["counts"] == {"lessons": 0, "skills": 0, "proposals": 0, "pending_proposals": 0}
    assert body["proposal_counts"] == {"pending": 0, "approved": 0, "rejected": 0, "total": 0}
    assert not (home["data"] / "memory.db").exists(), "reading lessons never creates the database"
    assert list(home["skills"].iterdir()) == [], "reading skills never writes the registry"
    assert not (home["data"] / "personal_space.json").exists()


def test_learned_tolerates_corrupt_stores_without_500(client, home):
    (home["data"] / "memory.db").write_bytes(b"this is not a sqlite database at all")
    (home["skills"] / "registry.json").write_text("{broken json", encoding="utf-8")
    (home["data"] / "personal_space.json").write_text("{broken json", encoding="utf-8")
    r = client.get("/api/v1/learned")
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert body["lessons"] == [] and body["skills"] == [] and body["proposals"] == []
    assert body["counts"]["lessons"] == 0 and body["counts"]["skills"] == 0

    # Wrong-shaped but valid JSON also degrades to empty.
    (home["skills"] / "registry.json").write_text(json.dumps({"skills": ["not", "a", "dict"]}), encoding="utf-8")
    (home["data"] / "personal_space.json").write_text(json.dumps({"proposals": "nope"}), encoding="utf-8")
    again = client.get("/api/v1/learned")
    assert again.status_code == 200
    assert again.json()["skills"] == [] and again.json()["proposals"] == []


def test_learned_database_without_lessons_table_reads_empty(client, home):
    conn = sqlite3.connect(str(home["data"] / "memory.db"))
    conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.commit()
    conn.close()
    r = client.get("/api/v1/learned")
    assert r.status_code == 200
    assert r.json()["lessons"] == [] and r.json()["counts"]["lessons"] == 0


def test_learned_does_not_mutate_proposal_store(client, home):
    _seed_proposals(home["data"], [_proposal("proposal_a", "pending")])
    path = home["data"] / "personal_space.json"
    before = path.read_bytes()
    assert client.get("/api/v1/learned").status_code == 200
    assert path.read_bytes() == before, "the summary endpoint is read-only"


# ---------------------------------------------------------------------- auth
def test_remote_without_token_is_refused_on_both_routes(home, no_token):
    from gateway.gateway import app

    _seed_mission(home, _mission_dict("msn_auth", state="executing"))
    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/learned").status_code == 403
    assert remote.get("/missions/msn_auth/report").status_code == 403
    # A loopback peer carrying a forwarded remote hop is treated as remote.
    local = TestClient(app, client=LOCAL)
    forwarded = {"X-Forwarded-For": "192.168.4.90"}
    assert local.get("/api/v1/learned", headers=forwarded).status_code == 403
    assert local.get("/missions/msn_auth/report", headers=forwarded).status_code == 403
    # The same machine without a forwarded hop is served.
    assert local.get("/api/v1/learned").status_code == 200
    assert local.get("/missions/msn_auth/report").status_code == 200


def test_token_set_requires_the_header(home, no_token, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    from gateway.gateway import app

    _seed_mission(home, _mission_dict("msn_auth", state="executing"))
    local = TestClient(app, client=LOCAL)
    remote = TestClient(app, client=LAN)
    for path in ("/api/v1/learned", "/missions/msn_auth/report"):
        assert local.get(path).status_code == 401, path
        assert local.get(f"{path}?token={TOKEN}").status_code == 401, f"?token= is ignored on {path}"
        assert local.get(path, headers={"X-Rover-Token": "wrong"}).status_code == 401, path
        assert remote.get(path).status_code == 401, path
        ok = local.get(path, headers={"X-Rover-Token": TOKEN})
        assert ok.status_code == 200, (path, ok.text[:200])
        assert remote.get(path, headers={"X-Rover-Token": TOKEN}).status_code == 200, path


def test_report_and_learned_never_echo_environment_secrets(client, home, monkeypatch):
    # Split so the fake key is not a credential-shaped literal in the repo.
    secret = "sk-" + "test-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("ROVER_SECRET_CANARY", secret)
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN_UNUSED", secret)
    _seed_mission(home, _mission_dict("msn_plain", state="executing"))
    _seed_lessons(home["data"] / "memory.db", ["Always run the tests before saying the work is done."])
    for path in ("/missions/msn_plain/report", "/api/v1/learned"):
        r = client.get(path)
        assert r.status_code == 200
        assert secret not in r.text, f"{path} leaked an environment secret"


# --------------------------------------------------------------------- wiring
def test_routes_are_wired_and_gated():
    source = (ROOT / "gateway" / "gateway.py").read_text(encoding="utf-8")
    assert "from gateway.routes_learned import router as _learned_router" in source
    assert "app.include_router(_learned_router, dependencies=_gate_control)" in source
    learned_router = (ROOT / "gateway" / "routes_learned.py").read_text(encoding="utf-8")
    assert 'router = APIRouter(prefix="/api/v1"' in learned_router
    assert '@router.get("/learned")' in learned_router

    realtime = (ROOT / "gateway" / "realtime.py").read_text(encoding="utf-8")
    assert '@router.get("/missions/{mission_id}/report")' in realtime
    assert "build_mission_report" in realtime


def test_routes_are_live_on_the_routers(client, home):
    from gateway.realtime import router as realtime_router
    from gateway.routes_learned import router as learned_router

    assert [r.path for r in learned_router.routes] == ["/api/v1/learned"]
    assert "/missions/{mission_id}/report" in {r.path for r in realtime_router.routes}
    # ...and the mounted app really serves them.
    _seed_mission(home, _mission_dict("msn_live", state="executing"))
    assert client.get("/api/v1/learned").status_code == 200
    assert client.get("/missions/msn_live/report").status_code == 200


def test_learned_and_report_modules_make_no_network_client_and_never_touch_env_secrets():
    banned = {"urllib", "requests", "httpx", "socket", "http", "aiohttp", "websocket", "websockets"}
    for rel in ("core/learned_report.py", "gateway/routes_learned.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not (imported & banned), f"{rel} imports a network client: {sorted(imported & banned)}"
        assert "os.environ" not in source and "getenv" not in source, f"{rel} must not read process env directly"
