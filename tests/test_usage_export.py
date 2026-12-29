"""Local usage export with redaction + one-time survey + opt-out (feedback design, Slice 3).

Covers ``core/usage_export.py``, the export/survey/settings routes in
``gateway/routes_feedback.py`` and the survey state in ``core/usage_log.py``.
Everything runs against synthetic stores in an isolated ``ROVER_HOME`` +
``ROVER_DATA_DIR``; the person's own home and the repo's ``data/`` are never read.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "usage-export-test-token-23"

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=IST)
PROMPT_SECRET = "SECRET-PROMPT-7f3a9c never copy the prompt"
NOTE_PLAIN = "it said local when it was cloud"
# Built at runtime so the committed fixture is not itself a credential-shaped
# token; the test still hands the redactor the exact fake "sk-..." string.
SK_FAKE = "sk-" + "or-v1-FAKEfakeFAKE1234567890abcdef"
GH_FAKE = "ghp_FAKEfakeFAKE1234567890"
HOME_PATH = r"C:\Users\rishi\notes\todo.txt"
EMAIL_FAKE = "rishi@example.com"


def _ts(day: int, hour: int, minute: int = 0) -> str:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST).isoformat()


def _job(job_id: str, queued_ts: str, *, status: str = "succeeded", text: str = PROMPT_SECRET) -> list[dict]:
    return [
        {
            "ts": queued_ts,
            "job_id": job_id,
            "event": "queued",
            "kind": "runtime.turn",
            "session_key": "web:local",
            "run_id": "run_" + job_id[-10:],
            "data": {"text": text, "platform": "web"},
        },
        {"ts": queued_ts, "job_id": job_id, "event": "finished", "status": status, "error": "", "duration_ms": 900},
    ]


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    home = tmp_path / "rover-home"
    data = tmp_path / "data"
    home.mkdir()
    (data / "jobs").mkdir(parents=True)
    monkeypatch.setenv("ROVER_HOME", str(home))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()

    # Three in-window turns; data.text is the prompt and must never reach the export.
    jobs: list[dict] = []
    jobs += _job("job_exp00001", _ts(24, 9, 15))
    jobs += _job("job_exp00002", _ts(23, 22, 10), status="failed")
    jobs += _job("job_exp00003", _ts(22, 8, 0))
    (data / "jobs" / "jobs.jsonl").write_text("\n".join(json.dumps(row) for row in jobs) + "\n", encoding="utf-8")

    con = sqlite3.connect(str(data / "memory.db"))
    con.execute(
        """CREATE TABLE token_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT, timestamp TEXT, model TEXT,
            prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
            cost REAL, is_free BOOLEAN
        )"""
    )
    con.execute(
        "INSERT INTO token_usage (session_id, timestamp, model, prompt_tokens, completion_tokens, total_tokens, cost, is_free) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("web_1", datetime(2026, 12, 24, 9, 15).isoformat(), "pooled/pooled-model", 100, 50, 150, 0.0, 1),
    )
    con.commit()
    con.close()

    usage = home / "usage"
    usage.mkdir()
    events = [
        {"ts": _ts(24, 8, 0), "kind": "rating", "run_id": "run_aaaa1111", "surface": "room", "rating": "up", "note": "clear answer"},
        {
            "ts": _ts(24, 8, 5),
            "kind": "rating",
            "run_id": "run_bbbb2222",
            "surface": "room",
            "rating": "down",
            "tags": ["wrong", "slow"],
            "note": f"key {SK_FAKE} in {HOME_PATH} mail {EMAIL_FAKE}",
        },
        {
            "ts": _ts(23, 10, 0),
            "kind": "rating",
            "run_id": "run_cccc3333",
            "surface": "room",
            "rating": "down",
            "tags": ["slow"],
            "note": NOTE_PLAIN,
        },
    ]
    (usage / "usage_events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    logs = home / "logs"
    logs.mkdir()
    perms = [
        {"ts": _ts(24, 9, 0), "tool": "computer_task", "decision": "ask"},
        {"ts": _ts(24, 9, 1), "tool": "computer_task", "decision": "allow"},
        {"ts": _ts(24, 9, 2), "tool": "web_search", "decision": "deny"},
    ]
    (logs / "permissions.jsonl").write_text("\n".join(json.dumps(p) for p in perms) + "\n", encoding="utf-8")
    issues = [{"ts": _ts(24, 9, 0), "component": "memory", "error": "database is locked at " + HOME_PATH}]
    (logs / "runtime_issues.jsonl").write_text("\n".join(json.dumps(r) for r in issues) + "\n", encoding="utf-8")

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


def _post(client, path, body, **headers):
    return client.post(path, json=body, headers=headers or None)


# ------------------------------------------------------------------ redaction
SECRET_CASES = [
    ("openai-style key", "sk-" + "or-v1-FAKEfakeFAKE1234567890abcdef", "sk-or-v1-FAKEfakeFAKE"),
    ("github pat", "ghp_FAKEfakeFAKE1234567890", "ghp_FAKEfakeFAKE"),
    ("github oauth", "gho_FAKEfakeFAKE1234567890", "gho_FAKEfakeFAKE"),
    ("github fine-grained", "github_pat_" + "11FAKEfake_1234567890abcdef", "github_pat_11FAKEfake"),
    ("aws key id", "AKIA" + "IOSFODNN7EXAMPLE", "AKIA" + "IOSFODNN7EXAMPLE"),
    ("slack token", "xoxb-" + "1234567890-FAKEfakeFAKE", "xoxb-" + "1234567890"),
    ("bearer header", "Bearer eyJhbGciOiJIUzI1NiJ9.FAKEpayload.sig", "eyJhbGciOiJIUzI1NiJ9"),
    ("token equals", "token=abcd1234efgh5678", "abcd1234efgh5678"),
    ("password equals", "password=hunter2secret", "hunter2secret"),
    ("key equals", "api_key=abc123def456", "abc123def456"),
    ("40-char hex run", "0123456789abcdef0123456789abcdef01234567", "0123456789abcdef01234567"),
    ("base64 run", "QWxhZGRpbjpvcGVuIHNlc2FtZSBhbmQgbW9yZQ==", "QWxhZGRpbjpvcGVuIHNlc2Ft"),
]


@pytest.mark.parametrize("label,raw,needle", SECRET_CASES)
def test_redact_scrubs_each_secret_shape(label, raw, needle):
    from core import usage_export

    out = usage_export.redact(f"my note had {raw} inside it")
    assert "[redacted]" in out, (label, out)
    assert needle not in out and raw not in out, (label, out)
    assert usage_export.redact(out) == out, "redact is idempotent"


def test_redact_scrubs_pem_private_key_blocks():
    from core import usage_export

    pem = (
        "-----BEGIN RSA " + "PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAFakefakefakebodyline\n"
        "AAAAfakefakefakefakefakefakefake\n"
        "-----END RSA PRIVATE KEY-----"
    )
    out = usage_export.redact(f"before\n{pem}\nafter")
    assert "[redacted]" in out
    assert "MIIEowIBAAKCAQEA" not in out and "BEGIN RSA PRIVATE KEY" not in out
    assert out.startswith("before") and out.endswith("after")
    # An unclosed key block is scrubbed to the end of the text too.
    open_out = usage_export.redact("oops -----BEGIN " + "PRIVATE KEY-----\nMIIEvQIBADANBgkq")
    assert "MIIEvQIBADANBgkq" not in open_out and "[redacted]" in open_out


def test_redact_collapses_home_paths_keeps_rover_home_and_scrubs_other_paths_and_emails():
    from core import usage_export

    assert usage_export.redact(HOME_PATH) == r"~\notes\todo.txt"
    assert usage_export.redact("see C:/Users/rishi/work/app.py now") == r"see ~/work/app.py now"
    assert usage_export.redact("file /home/rishi/projects/x.log") == "file ~/projects/x.log"
    assert usage_export.redact("config ~/.rover/usage/settings.json stays") == "config ~/.rover/usage/settings.json stays"
    assert "rishi" not in usage_export.redact(HOME_PATH)
    for win in (r"D:\Projects\secret\plan.txt", r"\\?\C:\long\path\file.bin", r"\\fileserver\share\doc.md"):
        out = usage_export.redact(f"opened {win} ok")
        assert "[path]" in out and "secret" not in out and "fileserver" not in out, (win, out)
    mail = usage_export.redact(f"reach me at {EMAIL_FAKE} please")
    assert mail == "reach me at [email] please"
    # Plain prose and periods are untouched.
    assert usage_export.redact("38 turns, 3 failed, median 1.2 s.") == "38 turns, 3 failed, median 1.2 s."


# ------------------------------------------------------------------- builders
def test_markdown_export_has_counts_footer_redacts_notes_and_never_carries_prompt_text(seeded):
    from core import usage_export, usage_log

    assert usage_log.record("ui_survey", version="v1", answer="useful")
    built = usage_export.build_export_text(7, "md", now=NOW)
    text = built["text"]
    assert built["bytes"] == len(text.encode("utf-8"))
    assert built["includes"] and built["excluded"]
    assert text.startswith("# Rover usage export")
    assert "Window: last 7 days" in text
    assert "Generated locally by Rover. Nothing was uploaded." in text
    assert "Included: " in text and "Excluded: " in text
    assert "3 turns: 2 succeeded, 1 failed" in text
    assert "pooled/pooled-model: 1 turn, 150 tokens, free (not metered)" in text
    assert "Helpful 1, not helpful 2." in text
    assert "Tags: slow x2, wrong x1." in text
    assert "computer_task: 2 uses (ask 1, allow 1, deny 0)" in text
    assert "Survey answer: useful." in text
    assert "## Storage on this PC" in text
    # Owner-typed note is present, but scrubbed.
    assert NOTE_PLAIN in text
    assert "[redacted]" in text and "~\\notes\\todo.txt" in text and "[email]" in text
    assert SK_FAKE not in text and HOME_PATH not in text and EMAIL_FAKE not in text
    # Prompt text from jobs.jsonl never enters the export by construction.
    assert PROMPT_SECRET not in text and "SECRET-PROMPT" not in text
    # The error cluster that embedded a home path was redacted too.
    assert "database is locked at ~\\notes\\todo.txt" in text
    assert "rishi" not in text


def test_json_export_is_valid_after_redaction_and_scrubs_every_string(seeded):
    from core import usage_export, usage_log

    assert usage_log.record("ui_survey", version="v1", answer="useful")
    built = usage_export.build_export_text(7, "json", now=NOW)
    text = built["text"]
    doc = json.loads(text)
    assert doc["window_days"] == 7
    assert doc["footer"]["note"] == "Generated locally by Rover. Nothing was uploaded."
    assert doc["footer"]["included"] == built["includes"]
    assert doc["footer"]["excluded"] == built["excluded"]
    assert doc["feedback"]["up"] == 1 and doc["feedback"]["down"] == 2
    assert doc["feedback"]["survey"] == {"version": "v1", "answer": "useful"}
    notes = doc["feedback"]["notes"]
    assert len(notes) == 3
    newest = notes[0]["note"]
    assert notes[1]["note"] == "clear answer" and notes[2]["note"] == NOTE_PLAIN
    assert "[redacted]" in newest and "~\\notes\\todo.txt" in newest and "[email]" in newest
    for raw in (SK_FAKE, HOME_PATH, EMAIL_FAKE, PROMPT_SECRET):
        assert raw not in text
    assert "SECRET-PROMPT" not in text
    assert built["bytes"] == len(text.encode("utf-8"))


def test_empty_stores_still_build_a_plain_export(tmp_path, monkeypatch):
    from core import usage_export

    monkeypatch.setenv("ROVER_HOME", str(tmp_path / "empty-home"))
    monkeypatch.setenv("ROVER_DATA_DIR", str(tmp_path / "empty-data"))
    built = usage_export.build_export_text(7, "md", now=NOW)
    text = built["text"]
    assert "No turns in the last 7 days." in text
    assert "No ratings in this window." in text
    assert "Survey answer: not answered." in text
    assert "Generated locally by Rover. Nothing was uploaded." in text
    assert not (tmp_path / "empty-home").exists(), "building the text writes nothing"


@pytest.mark.parametrize("days", [0, 91, -1, "7.5", True, None])
def test_build_rejects_bad_days(days):
    from core import usage_export

    with pytest.raises(ValueError):
        usage_export.build_export_text(days, "md", now=NOW)


def test_build_rejects_unknown_format(seeded):
    from core import usage_export

    with pytest.raises(ValueError):
        usage_export.build_export_text(7, "pdf", now=NOW)


# --------------------------------------------------------------------- saving
def test_save_writes_under_home_exports_and_keeps_newest_ten(tmp_path, monkeypatch):
    from core import usage_export

    home = tmp_path / "rover-home"
    monkeypatch.setenv("ROVER_HOME", str(home))
    monkeypatch.setenv("ROVER_DATA_DIR", str(tmp_path / "data"))

    first = usage_export.save_export(7, "md", now=NOW)
    path = Path(first["path"])
    assert path.parent == home / "exports"
    assert path.name == "rover-usage-2026-12-24.md"
    assert path.exists() and path.stat().st_size == first["bytes"]
    assert "Generated locally by Rover. Nothing was uploaded." in path.read_text(encoding="utf-8")
    assert not list((home / "exports").glob("*.tmp")), "no temp file is left behind"

    # Seed 12 older exports with strictly increasing mtimes, then save one more.
    folder = home / "exports"
    base = time.time() - 20 * 3600
    seeded_files = []
    for index in range(12):
        old = folder / f"rover-usage-2026-11-{index + 1:02d}.md"
        old.write_text(f"old export {index}\n", encoding="utf-8")
        stamp = base + index * 3600
        os.utime(old, (stamp, stamp))
        seeded_files.append(old)
    assert len(list(folder.glob("rover-usage-*"))) == 13

    newest = usage_export.save_export(7, "json", now=NOW)
    assert Path(newest["path"]).exists()
    kept = sorted(p.name for p in folder.glob("rover-usage-*"))
    assert len(kept) == usage_export.MAX_EXPORTS == 10
    assert "rover-usage-2026-12-24.json" in kept
    assert "rover-usage-2026-12-24.md" in kept
    # The four oldest seeded files were dropped; the newer ones survived.
    assert not seeded_files[0].exists() and not seeded_files[3].exists()
    assert seeded_files[4].exists() and seeded_files[-1].exists()


def test_save_failure_raises_a_plain_export_error(tmp_path, monkeypatch):
    from core import usage_export

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("ROVER_HOME", str(blocker))
    monkeypatch.setenv("ROVER_DATA_DIR", str(tmp_path / "data"))
    with pytest.raises(usage_export.ExportError) as info:
        usage_export.save_export(7, "md", now=NOW)
    assert str(info.value).startswith("Could not save the export:")


# --------------------------------------------------------------------- routes
def test_preview_is_read_only_and_returns_text_lists_and_bytes(client, seeded):
    home = seeded["home"]
    r = client.get("/api/v1/usage/export/preview?days=7&format=md")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert set(body) == {"text", "includes", "excluded", "bytes"}
    assert body["bytes"] == len(body["text"].encode("utf-8"))
    assert "Generated locally by Rover. Nothing was uploaded." in body["text"]
    assert "[redacted]" in body["text"] and SK_FAKE not in body["text"] and PROMPT_SECRET not in body["text"]
    assert body["includes"] and body["excluded"]

    as_json = client.get("/api/v1/usage/export/preview?days=7&format=json")
    assert as_json.status_code == 200
    parsed = json.loads(as_json.json()["text"])
    assert parsed["window_days"] == 7
    assert SK_FAKE not in as_json.text and HOME_PATH.replace("\\", "\\\\") not in as_json.text
    # Preview never creates the exports folder or any file.
    assert not (home / "exports").exists()
    assert sorted(p.name for p in home.iterdir()) == ["logs", "usage"]

    default = client.get("/api/v1/usage/export/preview")
    assert default.status_code == 200
    assert default.json()["text"].startswith("# Rover usage export")
    assert "Window: last 7 days" in default.json()["text"]


@pytest.mark.parametrize("query", ["days=0", "days=91", "days=abc", "days=7.5", "format=pdf", "format=html"])
def test_preview_rejects_bad_query_with_422(client, query):
    r = client.get(f"/api/v1/usage/export/preview?{query}")
    assert r.status_code == 422, (query, r.status_code, r.text[:200])


def test_save_route_writes_the_file_and_returns_path_and_bytes(client, seeded):
    home = seeded["home"]
    r = _post(client, "/api/v1/usage/export", {"days": 7, "format": "md"})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert set(body) == {"ok", "path", "bytes"}
    assert body["ok"] is True
    path = Path(body["path"])
    assert path.exists()
    assert path.parent == home / "exports"
    assert re.fullmatch(r"rover-usage-\d{4}-\d{2}-\d{2}\.md", path.name)
    text = path.read_text(encoding="utf-8")
    assert len(text.encode("utf-8")) == body["bytes"]
    assert SK_FAKE not in text and PROMPT_SECRET not in text and "[redacted]" in text

    as_json = _post(client, "/api/v1/usage/export", {"days": 7, "format": "json"})
    assert as_json.status_code == 200
    json_path = Path(as_json.json()["path"])
    assert json_path.suffix == ".json" and json.loads(json_path.read_text(encoding="utf-8"))["window_days"] == 7
    # The markdown file from the same day was kept alongside it.
    assert path.exists()


@pytest.mark.parametrize(
    "payload",
    [
        {"days": 0},
        {"days": 91},
        {"days": "seven"},
        {"format": "pdf"},
        {"days": 7, "format": "md", "path": "C:/evil.md"},
        {"days": 7, "bogus": True},
    ],
)
def test_save_route_rejects_bad_bodies_with_422_and_writes_nothing(client, seeded, payload):
    r = _post(client, "/api/v1/usage/export", payload)
    assert r.status_code == 422, (payload, r.status_code, r.text[:200])
    assert not (seeded["home"] / "exports").exists()


def test_save_route_failure_is_a_plain_500(tmp_path, monkeypatch, no_token):
    from gateway.gateway import app
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("ROVER_HOME", str(blocker))
    monkeypatch.setenv("ROVER_DATA_DIR", str(tmp_path / "data"))
    c = TestClient(app, client=LOCAL)
    r = _post(c, "/api/v1/usage/export", {"days": 7, "format": "md"})
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail.startswith("Could not save the export:")


def test_export_routes_are_gated_by_token_and_loopback_and_ignore_query_token(seeded, no_token, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    from gateway.gateway import app

    c = TestClient(app, client=LOCAL)
    assert c.get("/api/v1/usage/export/preview").status_code == 401
    assert c.get(f"/api/v1/usage/export/preview?token={TOKEN}").status_code == 401
    assert c.post(f"/api/v1/usage/export?token={TOKEN}", json={"days": 7, "format": "md"}).status_code == 401
    ok = c.get("/api/v1/usage/export/preview?days=7", headers={"X-Rover-Token": TOKEN})
    assert ok.status_code == 200
    saved = c.post("/api/v1/usage/export", json={"days": 7, "format": "md"}, headers={"X-Rover-Token": TOKEN})
    assert saved.status_code == 200 and Path(saved.json()["path"]).exists()
    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/usage/export/preview").status_code == 401
    assert remote.post("/api/v1/usage/export", json={"days": 7}).status_code == 401
    assert remote.get("/api/v1/usage/export/preview", headers={"X-Rover-Token": TOKEN}).status_code == 200


def test_export_preview_respects_loopback_without_token(client, seeded, tmp_path, monkeypatch):
    r = client.get("/api/v1/usage/export/preview", headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})
    assert r.status_code == 403
    r2 = _post(client, "/api/v1/usage/export", {"days": 7, "format": "md"}, **{"X-Forwarded-For": LAN[0]})
    assert r2.status_code == 403
    assert not (seeded["home"] / "exports").exists()


def test_export_write_guards_cross_origin_content_type_and_rate_limit(client, seeded):
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    blocked = _post(client, "/api/v1/usage/export", {"days": 7, "format": "md"}, Origin="http://evil.example")
    assert blocked.status_code == 403
    assert not (seeded["home"] / "exports").exists()
    assert client.post("/api/v1/usage/export", content="days=7", headers={"Content-Type": "text/plain"}).status_code == 415
    form = client.post("/api/v1/usage/export", data={"days": "7", "format": "md"})
    assert form.status_code == 415
    ok = _post(client, "/api/v1/usage/export", {"days": 7, "format": "md"}, Origin="http://127.0.0.1:8000")
    assert ok.status_code == 200

    routes_feedback.reset_rate_limiter()
    for index in range(30):
        r = _post(client, "/api/v1/usage/export", {"days": 7, "format": "md"})
        assert r.status_code == 200, (index, r.status_code, r.text[:200])
    over = _post(client, "/api/v1/usage/export", {"days": 7, "format": "md"})
    assert over.status_code == 429 and int(over.headers.get("Retry-After", "0")) >= 1
    # Reads stay unlimited.
    assert client.get("/api/v1/usage/export/preview").status_code == 200


def test_export_module_imports_no_network_client():
    banned = {"urllib", "requests", "httpx", "socket", "http", "aiohttp", "websocket", "websockets"}
    for rel in ("core/usage_export.py", "core/usage_report.py", "core/usage_log.py", "gateway/routes_feedback.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not (imported & banned), f"{rel} imports a network client: {sorted(imported & banned)}"


def test_export_source_never_references_forbidden_stores():
    source = (ROOT / "core" / "usage_export.py").read_text(encoding="utf-8")
    # Skip the module docstring (it names what is excluded); the code below must
    # never open or name any of these stores.
    code = source.split('"""', 2)[2]
    for needle in ("api_keys", ".env", "trajectories", "awareness", "memory2", "jobs.jsonl", "data.text"):
        assert needle not in code, needle
    # "sessions" appears only in the Excluded sentence the footer prints.
    assert code.count("sessions") == 1


# ------------------------------------------------------------- survey + opt-out
def _seed_replies(data: Path, count: int) -> None:
    rows: list[dict] = []
    for index in range(count):
        rows += _job(f"job_rep{index:05d}", _ts(24, 9, index % 60))
    (data / "jobs").mkdir(parents=True, exist_ok=True)
    (data / "jobs" / "jobs.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_survey_waits_for_eight_replies_then_records_once_forever(client, seeded, tmp_path):
    home = seeded["home"]
    data = seeded["data"]
    # The fixture has 2 succeeded replies -> no prompt yet.
    first = client.get("/api/v1/usage/survey")
    assert first.status_code == 200
    body = first.json()
    assert body["threshold"] == 8 and body["replies"] == 2
    assert body["needs_prompt"] is False

    _seed_replies(data, 8)
    state = client.get("/api/v1/usage/survey").json()
    assert state["replies"] == 8 and state["needs_prompt"] is True
    assert state["version"] == "v1" and state["answered"] is False and state["answer"] is None

    # Unknown answers and loose bodies are a plain 422 and write nothing.
    assert _post(client, "/api/v1/usage/survey", {"answer": "bogus"}).status_code == 422
    assert _post(client, "/api/v1/usage/survey", {"answer": "useful", "extra": 1}).status_code == 422
    assert _post(client, "/api/v1/usage/survey", {"answer": "useful", "note": "x" * 281}).status_code == 422
    assert _post(client, "/api/v1/usage/survey", {}).status_code == 422
    events = [json.loads(line) for line in (home / "usage" / "usage_events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [e for e in events if e["kind"] == "ui_survey" and e["version"] == "v2"] == []

    answered = _post(client, "/api/v1/usage/survey", {"answer": "too_complicated", "note": "too many settings"})
    assert answered.status_code == 200, answered.text[:200]
    assert answered.json() == {"ok": True, "saved": True, "already": False, "version": "v1", "answer": "too_complicated"}
    after = client.get("/api/v1/usage/survey").json()
    assert after["answered"] is True and after["answer"] == "too_complicated" and after["needs_prompt"] is False

    # A later post (including a dismissal) never overwrites the real answer.
    again = _post(client, "/api/v1/usage/survey", {"answer": "dismissed"})
    assert again.status_code == 200
    assert again.json() == {"ok": True, "saved": False, "already": True, "version": "v1", "answer": "too_complicated"}
    lines = [json.loads(line) for line in (home / "usage" / "usage_events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    v1_surveys = [e for e in lines if e["kind"] == "ui_survey" and e["version"] == "v1"]
    assert len(v1_surveys) == 1, "the first POST writes one line; the second adds nothing"
    assert v1_surveys[0]["answer"] == "too_complicated" and v1_surveys[0]["note"] == "too many settings"
    settings = json.loads((home / "usage" / "settings.json").read_text(encoding="utf-8"))
    assert settings["survey_answers"] == {"v1": "too_complicated"}


def test_survey_dismissal_counts_as_answered_and_never_reappears(tmp_path, monkeypatch, no_token):
    home = tmp_path / "rover-home"
    data = tmp_path / "data"
    home.mkdir()
    monkeypatch.setenv("ROVER_HOME", str(home))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    _seed_replies(data, 9)
    from gateway.gateway import app
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    c = TestClient(app, client=LOCAL)
    assert c.get("/api/v1/usage/survey").json()["needs_prompt"] is True
    dismissed = _post(c, "/api/v1/usage/survey", {"answer": "dismissed"})
    assert dismissed.status_code == 200 and dismissed.json()["saved"] is True
    state = c.get("/api/v1/usage/survey").json()
    assert state["answered"] is True and state["answer"] == "dismissed" and state["needs_prompt"] is False
    # A later real answer cannot replace the dismissal: the card never comes back.
    late = _post(c, "/api/v1/usage/survey", {"answer": "useful"})
    assert late.json() == {"ok": True, "saved": False, "already": True, "version": "v1", "answer": "dismissed"}
    # Even if the event log is wiped, settings.json remembers the dismissal.
    (home / "usage" / "usage_events.jsonl").write_text("", encoding="utf-8")
    state = c.get("/api/v1/usage/survey").json()
    assert state["answered"] is True and state["answer"] == "dismissed" and state["needs_prompt"] is False


def test_survey_reset_from_settings_moves_to_the_next_version(client, seeded):
    home = seeded["home"]
    data = seeded["data"]
    _seed_replies(data, 8)
    assert client.get("/api/v1/usage/survey").json()["needs_prompt"] is True
    assert _post(client, "/api/v1/usage/survey", {"answer": "useful"}).status_code == 200
    assert client.get("/api/v1/usage/survey").json()["needs_prompt"] is False

    reset = _post(client, "/api/v1/usage/settings", {"reset_survey": True})
    assert reset.status_code == 200
    assert reset.json() == {"ok": True, "enabled": True, "survey_version": "v2"}
    state = client.get("/api/v1/usage/survey").json()
    assert state["version"] == "v2" and state["answered"] is False and state["needs_prompt"] is True
    saved = _post(client, "/api/v1/usage/survey", {"answer": "not_sure"})
    assert saved.json() == {"ok": True, "saved": True, "already": False, "version": "v2", "answer": "not_sure"}
    settings = json.loads((home / "usage" / "settings.json").read_text(encoding="utf-8"))
    assert settings["survey_version"] == "v2"
    assert settings["survey_answers"]["v1"] == "useful" and settings["survey_answers"]["v2"] == "not_sure"


def test_settings_toggle_persists_and_stops_turn_marks(client, seeded):
    from core import usage_log

    home = seeded["home"]
    data = seeded["data"]
    _seed_replies(data, 8)
    current = client.get("/api/v1/usage/settings")
    assert current.status_code == 200
    assert current.json() == {"enabled": True, "survey_version": "v1"}

    off = _post(client, "/api/v1/usage/settings", {"enabled": False})
    assert off.status_code == 200 and off.json() == {"ok": True, "enabled": False, "survey_version": "v1"}
    saved = json.loads((home / "usage" / "settings.json").read_text(encoding="utf-8"))
    assert saved["enabled"] is False

    before = (home / "usage" / "usage_events.jsonl").read_text(encoding="utf-8")
    assert usage_log.record("turn_mark", run_id="run_mark0001", ttft_ms=120, total_ms=400, tier="pooled") is False
    assert (home / "usage" / "usage_events.jsonl").read_text(encoding="utf-8") == before, "no turn_mark line while off"
    # While off the survey does not ask; explicit ratings are still accepted.
    survey = client.get("/api/v1/usage/survey").json()
    assert survey["enabled"] is False and survey["needs_prompt"] is False
    rated = client.post("/api/v1/feedback", json={"run_id": "run_off00001", "rating": "down", "tags": ["slow"]})
    assert rated.status_code == 200 and rated.json()["saved"] is True
    assert usage_log.record("turn_mark", run_id="run_mark0001", ttft_ms=120, total_ms=400) is False

    on = _post(client, "/api/v1/usage/settings", {"enabled": True})
    assert on.json()["enabled"] is True
    assert usage_log.record("turn_mark", run_id="run_mark0002", ttft_ms=90, total_ms=300) is True
    assert client.get("/api/v1/usage/survey").json()["needs_prompt"] is True

    # Nothing to change, unknown keys and non-boolean values are 422.
    assert _post(client, "/api/v1/usage/settings", {}).status_code == 422
    assert _post(client, "/api/v1/usage/settings", {"reset_survey": False}).status_code == 422
    assert _post(client, "/api/v1/usage/settings", {"enabled": "no"}).status_code == 422
    assert _post(client, "/api/v1/usage/settings", {"enabled": True, "bogus": 1}).status_code == 422


def test_survey_and_settings_posts_use_the_same_guards(client, seeded):
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    assert _post(client, "/api/v1/usage/survey", {"answer": "useful"}, Origin="http://evil.example").status_code == 403
    assert _post(client, "/api/v1/usage/settings", {"enabled": False}, Origin="http://evil.example").status_code == 403
    assert client.post("/api/v1/usage/survey", data={"answer": "useful"}).status_code == 415
    assert client.post("/api/v1/usage/settings", content="enabled=false", headers={"Content-Type": "text/plain"}).status_code == 415
    remote = _post(client, "/api/v1/usage/survey", {"answer": "useful"}, **{"X-Forwarded-For": LAN[0]})
    assert remote.status_code == 403
    assert (seeded["home"] / "usage" / "settings.json").exists() is False
