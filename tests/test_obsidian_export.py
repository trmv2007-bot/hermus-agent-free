"""Obsidian vault export + personal-memory import (roadmap item 18).

Covers ``core/obsidian_export.py``, ``gateway/routes_obsidian.py`` and the
``rover obsidian`` CLI group against isolated ``ROVER_HOME`` + ``ROVER_DATA_DIR``
+ skills + vault folders under ``tmp_path``: nothing here reads or writes the
person's own home, the repo's ``data/`` or ``skills/``, or a real Obsidian vault.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52000)
LAN = ("192.168.4.90", 52090)
TOKEN = "obsidian-export-test-token-18"
IST = timezone(timedelta(hours=5, minutes=30))

DAY = "2026-12-24"


def _at(hour: int, minute: int = 0, day: int = 24) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "rover-home"
    h.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    skills = tmp_path / "skills"
    skills.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("ROVER_HOME", str(h))
    monkeypatch.setenv("ROVER_DATA_DIR", str(data))
    monkeypatch.setattr("core.config.config.skills_dir", str(skills), raising=False)
    from gateway import routes_feedback

    routes_feedback.reset_rate_limiter()
    yield {"root": tmp_path, "home": h, "data": data, "skills": skills, "vault": vault, "tmp": tmp_path}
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
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")


def _memories(data: Path) -> None:
    conn = sqlite3.connect(str(data / "memory2.db"))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                project TEXT DEFAULT 'default',
                importance REAL DEFAULT 5,
                ts TEXT NOT NULL,
                access_count REAL DEFAULT 0,
                archived INTEGER DEFAULT 0,
                pinned INTEGER DEFAULT 0
            )
            """
        )
        rows = [
            ("semantic", "Pinned fact about tea", "default", 7.0, "2026-12-20T10:00:00", 2, 0, 1),
            ("semantic", "High importance fact", "default", 9.0, "2026-12-21T10:00:00", 1, 0, 0),
            ("episodic", "Recent thing happened", "default", 3.0, "2026-12-23T10:00:00", 0, 0, 0),
            ("semantic", "Pinned fact about tea", "default", 7.0, "2026-12-19T10:00:00", 2, 0, 1),
            ("semantic", "ARCHIVED SECRET", "default", 10.0, "2026-12-22T10:00:00", 0, 1, 0),
            ("procedural", "Older memory", "default", 5.0, "2026-12-18T10:00:00", 0, 0, 0),
        ]
        conn.executemany(
            "INSERT INTO memories (kind, content, project, importance, ts, access_count, archived, pinned)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _seed_full(env: dict) -> None:
    data, root, skills = env["data"], env["home"], env["skills"]
    _write(
        data / "personal_os.json",
        [
            {
                "id": "t1",
                "title": "Pay rent",
                "status": "open",
                "priority": "urgent",
                "due": "2026-12-30",
                "area": "home",
                "project": "Home",
                "created_at": 1.0,
            },
            {
                "id": "t2",
                "title": "Buy milk",
                "status": "open",
                "priority": "normal",
                "area": "general",
                "created_at": 2.0,
            },
            {"id": "t3", "title": "Done already", "status": "done", "priority": "urgent", "created_at": 3.0},
        ],
    )
    _write(
        data / "notes.json",
        [
            {"id": "n1", "text": "Old idea", "created_at": _at(9, day=23).timestamp()},
            {"id": "n2", "text": "Fresh idea", "created_at": _at(9, day=24).timestamp()},
            {"id": "n3", "text": "Line one\r\nline two", "created_at": _at(10, day=24).timestamp()},
        ],
    )
    _write(data / "user_model.json", {"about_you": "Lives in India.\r\nLikes tea.", "last_updated": "2026-12-20"})
    _write(
        data / "personal_space.json",
        {
            "enabled": True,
            "proposals": [
                {
                    "id": "prop1",
                    "title": "SECRET PROPOSAL",
                    "summary": "hidden",
                    "status": "pending",
                    "created_at": "2026-12-20T10:00:00",
                }
            ],
        },
    )
    _memories(data)
    _write(root / "missions" / "msn_1.json", {"mission_id": "msn_1", "goal": "Ship the roadmap", "state": "executing"})
    _write(
        root / "missions" / "msn_2.json",
        {"mission_id": "msn_2", "goal": "Fix the leak", "state": "blocked", "blocker_reason": "Needs a part"},
    )
    _write(
        root / "missions" / "msn_3.json",
        {
            "mission_id": "msn_3",
            "goal": "Old finished goal",
            "state": "completed",
            "finished_at": "2026-12-20T10:00:00",
        },
    )
    _write(root / "missions" / "list.json", [1, 2, 3])
    _write(root / "missions" / "broken.json", "{not json")

    from core.reasoning.lessons import LessonsStore

    store = LessonsStore(db_path=str(data / "memory.db"))
    added = store.add("Check the path before opening it", category="tool_failure", source="test", dedupe=False)
    assert added["success"] is True
    added = store.add("Ask before deleting a file", category="user_correction", source="test", dedupe=False)
    assert added["success"] is True

    _write(
        skills / "registry.json",
        {
            "version": 1,
            "updated": "2026-12-20T10:00:00",
            "skills": {
                "weekly_review": {
                    "title": "Weekly review",
                    "description": "Summarizes the week.",
                    "status": "active",
                    "runs": 3,
                    "successes": 2,
                }
            },
        },
    )


def _build(env: dict, now: datetime | None = None) -> dict[str, str]:
    from core.obsidian_export import build_export

    return build_export(
        now or _at(12),
        data_dir=env["data"],
        home=env["home"],
        skills_dir=env["skills"],
    )


_UNSET = object()


def _export(env: dict, vault=_UNSET, **kwargs):
    from core.obsidian_export import export_to_vault

    return export_to_vault(
        env["vault"] if vault is _UNSET else vault,
        now=kwargs.pop("now", _at(12)),
        data_dir=env["data"],
        home=env["home"],
        skills_dir=env["skills"],
        **kwargs,
    )


# -------------------------------------------------------------------- build
def test_build_export_paths_frontmatter_and_content(home):
    _seed_full(home)
    files = _build(home)
    names = list(files)
    assert names == [
        "Rover/Briefs/2026-12-24.md",
        "Rover/Notes.md",
        "Rover/Memory.md",
        "Rover/Goals.md",
        "Rover/Learned.md",
    ]

    for name, text in files.items():
        assert "\r" not in text, f"{name} must use LF only"
        assert text.endswith("\n") and not text.endswith("\n\n"), name
        assert text.startswith("---\n"), name
        assert f"date: {DAY}\n" in text, name
        assert "source: rover\n" in text, name
        assert "tags: [rover, " in text, name
        assert "\n# " in text, name

    briefs = files[f"Rover/Briefs/{DAY}.md"]
    assert "# Briefs - 2026-12-24" in briefs
    assert "## Morning brief" in briefs and "## Evening digest" in briefs
    assert briefs.index("## Morning brief") < briefs.index("## Evening digest")
    assert "- 2 open tasks - next: Pay rent" in briefs
    assert "- 1 goal is blocked." in briefs and "- 1 goal is in progress." in briefs
    assert "- You saved 2 notes today." in briefs, "two notes were saved earlier on the export day"
    assert "Awareness" not in briefs and "Battery" not in briefs, "PC lines stay opt-in and are not asked for"

    notes = files["Rover/Notes.md"]
    assert "tags: [rover, notes]" in notes
    assert "Line one line two" in notes and "Line one\r" not in notes
    assert notes.index("Fresh idea") < notes.index("Old idea"), "notes are newest first"
    assert "Fresh idea (2026-12-24)" in notes and "Old idea (2026-12-23)" in notes
    assert "_3 notes, newest first._" in notes

    memory = files["Rover/Memory.md"]
    assert "tags: [rover, memory]" in memory
    assert "## About you" in memory and "Lives in India.\nLikes tea." in memory
    assert "## Pinned" in memory and "## Important" in memory and "## Recent" in memory
    assert memory.index("## Pinned") < memory.index("## Important") < memory.index("## Recent")
    assert memory.count("Pinned fact about tea") == 1, "duplicate memories are listed once"
    assert "(importance 9)" in memory and "High importance fact" in memory
    assert "Recent thing happened (2026-12-23)" in memory
    assert "ARCHIVED SECRET" not in memory

    goals = files["Rover/Goals.md"]
    assert "tags: [rover, goals]" in goals
    assert "## Open tasks" in goals
    assert goals.index("Pay rent") < goals.index("Buy milk"), "urgent task sorts first"
    assert "Pay rent (priority: urgent, due: 2026-12-30, project: Home, area: home)" in goals
    assert "Done already" not in goals
    assert "## Goals in progress" in goals and "Ship the roadmap (state: executing)" in goals
    assert "## Blocked goals" in goals and "Fix the leak (blocked: Needs a part)" in goals
    assert "## Recently completed goals" in goals and "Old finished goal (done 2026-12-20)" in goals

    learned = files["Rover/Learned.md"]
    assert "tags: [rover, learned]" in learned
    assert "## Lessons" in learned and "- [tool_failure] Check the path before opening it" in learned
    assert "- [user_correction] Ask before deleting a file" in learned
    assert "## Skills" in learned
    assert "Weekly review: Summarizes the week. (status: active, 2 of 3 runs succeeded)" in learned
    assert "SECRET PROPOSAL" not in learned and "Proposals" not in learned


def test_build_export_is_deterministic_and_dates_the_brief(home):
    _seed_full(home)
    first = _build(home, _at(12))
    second = _build(home, _at(12))
    assert first == second
    assert list(first) == list(second)

    tomorrow = _build(home, _at(12, day=25))
    assert "Rover/Briefs/2026-12-25.md" in tomorrow
    assert "Rover/Briefs/2026-12-24.md" not in tomorrow
    assert tomorrow["Rover/Notes.md"].startswith("---\ntitle: \"Notes\"\ndate: 2026-12-25\n")


def test_build_export_missing_stores_is_honest_and_creates_nothing(home):
    files = _build(home)
    assert list(files) == [
        f"Rover/Briefs/{DAY}.md",
        "Rover/Notes.md",
        "Rover/Memory.md",
        "Rover/Goals.md",
        "Rover/Learned.md",
    ]
    briefs = files[f"Rover/Briefs/{DAY}.md"]
    assert "## Morning brief" in briefs and "Nothing new since yesterday." in briefs
    assert "## Evening digest" in briefs and "Nothing new today." in briefs
    assert "Nothing saved yet as of 2026-12-24." in files["Rover/Notes.md"]
    assert "Nothing saved yet." in files["Rover/Memory.md"]
    assert "Nothing saved yet as of 2026-12-24." in files["Rover/Goals.md"]
    assert "Nothing learned yet." in files["Rover/Learned.md"]

    assert list(home["home"].iterdir()) == [], "reading never creates a home store"
    assert list(home["data"].iterdir()) == [], "reading never creates a data store or memory DB"
    assert list(home["skills"].iterdir()) == []


def test_build_export_tolerates_corrupt_stores(home):
    data, root, skills = home["data"], home["home"], home["skills"]
    _write(data / "personal_os.json", "{not json")
    _write(data / "notes.json", "[[[")
    _write(data / "user_model.json", "nope")
    _write(data / "memory2.db", "this is not a sqlite database")
    _write(data / "personal_space.json", "000")
    _write(root / "missions" / "broken.json", "{oops")
    _write(data / "memory.db", "not sqlite either")
    _write(skills / "registry.json", "not json")

    files = _build(home)
    assert list(files) == [
        f"Rover/Briefs/{DAY}.md",
        "Rover/Notes.md",
        "Rover/Memory.md",
        "Rover/Goals.md",
        "Rover/Learned.md",
    ]
    assert "Nothing new since yesterday." in files[f"Rover/Briefs/{DAY}.md"]
    assert "Nothing saved yet as of 2026-12-24." in files["Rover/Notes.md"]
    assert "Nothing saved yet." in files["Rover/Memory.md"]
    assert "Nothing saved yet as of 2026-12-24." in files["Rover/Goals.md"]
    assert "Nothing learned yet." in files["Rover/Learned.md"]


def test_build_export_reads_explicit_roots_and_ignores_env_skills(home):
    # Skills in the repo checkout must not leak into an explicit-root export.
    _seed_full(home)
    from core.obsidian_export import build_export

    files = build_export(now=_at(12), data_dir=home["data"], home=home["home"])
    assert "Weekly review" not in files["Rover/Learned.md"], "explicit roots use <home>/skills, not repo skills"
    assert "Rover/Learned.md" in files


# ------------------------------------------------------------ export writer
def test_dry_run_validates_and_lists_files_without_touching_the_vault(home):
    _seed_full(home)
    keep = home["vault"] / "Keep.md"
    keep.write_text("my own note", encoding="utf-8")

    result = _export(home)
    assert result["dry_run"] is True and result["applied"] is False
    assert result["written"] == [] and result["skipped"] == []
    assert result["count"] == 5 and result["folder"] == "Rover"
    assert [p["path"] for p in result["planned"]] == list(_build(home))
    assert all(p["action"] == "create" and p["bytes"] > 0 for p in result["planned"])
    assert not (home["vault"] / "Rover").exists(), "a dry-run never creates the Rover folder"
    assert sorted(p.name for p in home["vault"].iterdir()) == ["Keep.md"]
    assert keep.read_text(encoding="utf-8") == "my own note"


def test_apply_writes_only_under_rover_and_leaves_unrelated_files_alone(home):
    _seed_full(home)
    (home["vault"] / "Keep.md").write_text("my own note", encoding="utf-8")
    (home["vault"] / "Other").mkdir()
    (home["vault"] / "Other" / "Notes.md").write_text("unrelated Notes.md", encoding="utf-8")
    expected = _build(home)

    result = _export(home, apply=True)
    assert result["applied"] is True and result["dry_run"] is False
    assert result["written"] == list(expected)
    assert result["skipped"] == []

    for rel, text in expected.items():
        target = home["vault"] / rel
        assert target.is_file(), rel
        assert target.read_bytes() == text.encode("utf-8")
        assert "\r" not in target.read_text(encoding="utf-8")
    assert (home["vault"] / "Keep.md").read_text(encoding="utf-8") == "my own note"
    assert (home["vault"] / "Other" / "Notes.md").read_text(encoding="utf-8") == "unrelated Notes.md"
    written_files = sorted(p.relative_to(home["vault"]).as_posix() for p in (home["vault"] / "Rover").rglob("*") if p.is_file())
    assert written_files == sorted(
        [
            "Rover/Briefs/2026-12-24.md",
            "Rover/Notes.md",
            "Rover/Memory.md",
            "Rover/Goals.md",
            "Rover/Learned.md",
        ]
    )
    assert not list((home["vault"] / "Rover").rglob("*.tmp")), "no temp files left behind"


def test_apply_is_idempotent_and_updates_only_changed_files(home):
    _seed_full(home)
    first = _export(home, apply=True)
    assert len(first["written"]) == 5

    second = _export(home, apply=True)
    assert second["applied"] is True
    assert second["written"] == [] and second["skipped"] == list(_build(home))
    assert all(p["action"] == "unchanged" for p in second["planned"])

    hand = home["vault"] / "Rover" / "Notes.md"
    hand.write_text("hand edit", encoding="utf-8")
    preview = _export(home)  # dry-run
    actions = {p["path"]: p["action"] for p in preview["planned"]}
    assert actions["Rover/Notes.md"] == "update"
    assert all(a == "unchanged" for path, a in actions.items() if path != "Rover/Notes.md")
    assert hand.read_text(encoding="utf-8") == "hand edit", "a dry-run never repairs the file"

    third = _export(home, apply=True)
    assert third["written"] == ["Rover/Notes.md"]
    assert len(third["skipped"]) == 4
    assert hand.read_text(encoding="utf-8") == _build(home)["Rover/Notes.md"]

    # apply=True with dry_run=True is still only a preview.
    hand.write_text("another edit", encoding="utf-8")
    preview_only = _export(home, apply=True, dry_run=True)
    assert preview_only["dry_run"] is True and preview_only["written"] == []
    assert hand.read_text(encoding="utf-8") == "another edit"


def test_vault_validation_rejects_bad_paths(home):
    from core.obsidian_export import resolve_vault

    vault = home["vault"]
    a_file = vault / "plain.txt"
    a_file.write_text("x", encoding="utf-8")
    bad = [
        "",
        "   ",
        None,
        123,
        "x" * 2000,
        "bad\x00path",
        "bad\npath",
        str(vault / "missing-folder"),
        str(a_file),
        f"{vault}{os.sep}..{os.sep}vault",
        "..",
    ]
    for value in bad:
        with pytest.raises(ValueError):
            resolve_vault(value)
        with pytest.raises(ValueError):
            _export(home, vault=value, apply=True)
    assert not (vault / "Rover").exists()


def test_vault_validation_turns_an_unexpandable_home_into_a_clear_error(home, monkeypatch):
    from core.obsidian_export import resolve_vault

    def boom(self):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "expanduser", boom)
    with pytest.raises(ValueError, match="does not exist"):
        resolve_vault(f"~{os.sep}somebody-vault")


def test_export_refuses_files_and_folders_in_the_way(home):
    _seed_full(home)
    rover_root = home["vault"] / "Rover"
    rover_root.write_text("a file where the folder should be", encoding="utf-8")
    with pytest.raises(ValueError, match="in the way"):
        _export(home, apply=True)
    assert rover_root.read_text(encoding="utf-8") == "a file where the folder should be"

    rover_root.unlink()
    (rover_root / "Notes.md").mkdir(parents=True)
    with pytest.raises(ValueError, match="folder is in the way"):
        _export(home, apply=True)
    assert (rover_root / "Notes.md").is_dir()


def _symlink_or_skip(link: Path, target: Path, *, is_dir: bool) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:  # Windows without symlink privilege
        pytest.skip(f"symlinks unavailable here: {exc}")


def test_export_refuses_symlinked_rover_folder_and_target(home):
    _seed_full(home)
    outside = home["tmp"] / "outside"
    outside.mkdir()
    _symlink_or_skip(home["vault"] / "Rover", outside, is_dir=True)
    with pytest.raises(ValueError, match="link"):
        _export(home, apply=True)
    assert list(outside.iterdir()) == [], "nothing is written through a linked Rover folder"

    (home["vault"] / "Rover").unlink()
    rover_root = home["vault"] / "Rover"
    rover_root.mkdir()
    outside_file = outside / "outside.md"
    outside_file.write_text("outside original", encoding="utf-8")
    _symlink_or_skip(rover_root / "Notes.md", outside_file, is_dir=False)
    with pytest.raises(ValueError, match="link"):
        _export(home, apply=True)
    assert outside_file.read_text(encoding="utf-8") == "outside original"
    assert not (rover_root / "Memory.md").exists(), "a refused export preflights before writing anything"


def test_safe_target_rejects_traversal_and_absolute_paths(home):
    from core.obsidian_export import _safe_target

    vault = home["vault"].resolve()
    for rel in ("../escape.md", "Rover/../../escape.md", "Rover/./Notes.md", "", str(home["tmp"] / "abs.md")):
        with pytest.raises(ValueError):
            _safe_target(vault, rel)
    ok = _safe_target(vault, "Rover/Briefs/2026-12-24.md")
    assert ok == vault / "Rover" / "Briefs" / "2026-12-24.md"


# ------------------------------------------------------------------- import
SAMPLE_MARKDOWN = """---
title: private frontmatter title
tags: [a, b]
---
# Personal facts

- Lives in [[India|Bharat]]
- Likes `tea` and [green tea](https://example.com)

<!-- hidden comment -->
```python
secret code line
```
---
1. Works on Rover
1. Works on Rover
Single
"""


def test_parse_import_strips_metadata_links_and_code():
    from core.obsidian_export import parse_import

    entries = parse_import({"Facts.md": SAMPLE_MARKDOWN})
    texts = [e["text"] for e in entries]
    assert texts == ["Lives in Bharat", "Likes `tea` and green tea", "Works on Rover", "Single"]
    assert all(e["title"] == "Personal facts" and e["source"] == "Facts.md" for e in entries)
    joined = "\n".join(texts)
    for leaked in ("private frontmatter title", "hidden comment", "secret code line", "https://example.com", "[[", "---"):
        assert leaked not in joined, leaked

    # No heading: the file stem is the title.
    plain = parse_import({"Shopping list.md": "- Apples\n- Pears\n"})
    assert [(e["title"], e["text"]) for e in plain] == [("Shopping list", "Apples"), ("Shopping list", "Pears")]

    # The first real heading wins even when the filename stem needed normalising.
    odd = parse_import({"  spaced name .md": "# Real title\n- fact one\n"})
    assert [(e["title"], e["text"]) for e in odd] == [("Real title", "fact one")]


def test_parse_import_ignores_non_markdown_binary_empty_and_bad_values():
    from core.obsidian_export import parse_import

    files = {
        "ok.md": "# Title\n- Remember this\n",
        "second.markdown": "Another plain line",
        "notes.txt": "- not markdown",
        "binary.md": b"- has\x00nul\n- second line\n",
        "badutf.md": b"\xff\xfe\xfa",
        "empty.md": "---\ntitle: only frontmatter\n---\n",
        "tiny.md": "- a\n-\n",
    }
    entries = parse_import(files)
    assert [e["text"] for e in entries] == ["Remember this", "Another plain line"]
    assert [e["source"] for e in entries] == ["ok.md", "second.markdown"]
    assert parse_import(None) == []
    assert parse_import({}) == []
    assert parse_import("not a mapping") == []  # type: ignore[arg-type]


def test_parse_import_caps_item_count_and_keeps_titles_with_their_sections():
    from core.obsidian_export import IMPORT_ITEMS_LIMIT, parse_import

    body = "# First\n- alpha\n## Second\n- beta\n"
    entries = parse_import({"sections.md": body})
    assert [(e["title"], e["text"]) for e in entries] == [("First", "alpha"), ("Second", "beta")]

    many = "\n".join(f"- item {index}" for index in range(IMPORT_ITEMS_LIMIT + 25))
    capped = parse_import({"many.md": many})
    assert len(capped) == IMPORT_ITEMS_LIMIT


def test_read_inbox_reads_only_inbox_and_import_files(home):
    from core.obsidian_export import read_inbox

    vault = home["vault"]
    assert read_inbox(vault) == {}
    assert read_inbox(vault / "missing") == {}
    _write(vault / "Rover" / "Inbox" / "b.md", "# B\n- beta\n")
    _write(vault / "Rover" / "Inbox" / "a.md", "# A\n- alpha\n")
    _write(vault / "Rover" / "Inbox" / "ignored.txt", "- nope\n")
    _write(vault / "Rover" / "Import.md", "- single import\n")
    _write(vault / "Rover" / "Notes.md", "- exported notes are not inbox\n")
    _write(vault / "Loose.md", "- loose vault note\n")

    files = read_inbox(vault)
    assert sorted(files) == ["Import.md", "a.md", "b.md"]
    assert "- alpha" in files["a.md"] and "- single import" in files["Import.md"]
    entries = __import__("core.obsidian_export", fromlist=["parse_import"]).parse_import(files)
    assert [e["text"] for e in entries] == ["alpha", "beta", "single import"], "inbox files sort, then Import.md"


# -------------------------------------------------------------------- routes
def test_preview_route_lists_files_without_writing(client, home):
    _seed_full(home)
    r = client.get("/api/v1/obsidian/preview")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["folder"] == "Rover" and body["count"] == 5
    assert "vault" not in body and "vault_dir" not in body
    paths = [f["path"] for f in body["files"]]
    assert paths[0].startswith("Rover/Briefs/") and paths[0].endswith(".md")
    assert paths[1:] == ["Rover/Notes.md", "Rover/Memory.md", "Rover/Goals.md", "Rover/Learned.md"]
    for item in body["files"]:
        assert set(item) == {"path", "bytes", "title", "preview"}
        assert item["bytes"] > 0 and item["title"]
    notes = body["files"][1]
    assert notes["title"] == "Notes" and "Fresh idea" in notes["preview"]
    assert "Lives in India." in body["files"][2]["preview"]
    assert not (home["vault"] / "Rover").exists()
    assert list(home["vault"].iterdir()) == []


def test_export_route_is_dry_run_by_default_and_writes_only_on_apply(client, home):
    _seed_full(home)
    (home["vault"] / "Keep.md").write_text("my own note", encoding="utf-8")

    dry = client.post("/api/v1/obsidian/export", json={"vault_dir": str(home["vault"])})
    assert dry.status_code == 200, dry.text[:300]
    body = dry.json()
    assert body["ok"] is True and body["dry_run"] is True and body["applied"] is False
    assert body["count"] == 5 and body["written"] == [] and body["planned"]
    assert all(p["action"] == "create" and p["bytes"] > 0 for p in body["planned"])
    assert "vault" not in body and str(home["root"]) not in dry.text
    assert not (home["vault"] / "Rover").exists()

    applied = client.post(
        "/api/v1/obsidian/export", json={"vault_dir": str(home["vault"]), "apply": True}
    )
    assert applied.status_code == 200, applied.text[:300]
    body = applied.json()
    assert body["applied"] is True and body["dry_run"] is False
    assert len(body["written"]) == 5
    assert (home["vault"] / "Rover" / "Notes.md").is_file()
    assert "Fresh idea" in (home["vault"] / "Rover" / "Notes.md").read_text(encoding="utf-8")
    assert (home["vault"] / "Keep.md").read_text(encoding="utf-8") == "my own note"

    again = client.post("/api/v1/obsidian/export", json={"vault_dir": str(home["vault"]), "apply": True})
    assert again.status_code == 200
    assert again.json()["written"] == [] and len(again.json()["skipped"]) == 5


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"vault_dir": ""},
        {"vault_dir": "   "},
        {"vault_dir": "x" * 2000},
        {"vault_dir": None},
        {"vault_dir": 7},
        {"apply": True},
        {"apply": "yes"},
    ],
)
def test_export_route_rejects_bad_bodies(client, home, payload):
    r = client.post("/api/v1/obsidian/export", json=payload)
    assert r.status_code == 422, (payload, r.status_code, r.text[:200])
    assert not (home["vault"] / "Rover").exists()


def test_export_route_bad_or_missing_vault_is_422_and_writes_nothing(client, home):
    missing = home["vault"] / "does-not-exist"
    as_file = home["vault"] / "plain.txt"
    as_file.write_text("x", encoding="utf-8")
    for bad in (str(missing), str(as_file), f"{home['vault']}{os.sep}..{os.sep}vault", "  "):
        r = client.post("/api/v1/obsidian/export", json={"vault_dir": bad, "apply": True})
        assert r.status_code == 422, (bad, r.status_code, r.text[:200])
        detail = r.json()["detail"]
        assert isinstance(detail, str) and "vault" in detail.lower()
    assert not (home["vault"] / "Rover").exists()
    assert as_file.read_text(encoding="utf-8") == "x"


def test_export_route_write_failure_is_503_not_a_false_saved(client, home, monkeypatch):
    _seed_full(home)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("core.obsidian_export.atomic_write_text", boom)
    r = client.post("/api/v1/obsidian/export", json={"vault_dir": str(home["vault"]), "apply": True})
    assert r.status_code == 503
    assert "may be incomplete" in r.json()["detail"]
    assert not (home["vault"] / "Rover").exists()


def test_import_preview_route_parses_pasted_files_and_writes_nothing(client, home):
    r = client.post(
        "/api/v1/obsidian/import/preview",
        json={"files": {"Facts.md": SAMPLE_MARKDOWN, "skip.txt": "- nope"}},
    )
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["ok"] is True and body["applied"] is False
    assert body["saved"] == 0 and body["skipped_existing"] == 0
    assert [e["text"] for e in body["entries"]] == ["Lives in Bharat", "Likes `tea` and green tea", "Works on Rover", "Single"]
    assert all(set(e) == {"title", "text", "source"} for e in body["entries"])
    assert not (home["data"] / "notes.json").exists(), "a preview never saves notes"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"vault_dir": ""},
        {"files": {"a.md": "ok"}, "bogus": 1},
        {"files": [1, 2]},
        {"files": {"": "text"}},
        {"files": {"a.md": 7}},
        {"files": {"a.md": "x" * 200_001}},
    ],
)
def test_import_route_rejects_bad_bodies(client, home, payload):
    r = client.post("/api/v1/obsidian/import/preview", json=payload)
    assert r.status_code == 422, (payload, r.status_code, r.text[:200])
    assert not (home["data"] / "notes.json").exists()


def test_import_route_invalid_vault_is_422(client, home):
    r = client.post("/api/v1/obsidian/import/preview", json={"vault_dir": str(home["vault"] / "nope")})
    assert r.status_code == 422
    assert "vault" in r.json()["detail"].lower()


def test_import_route_reads_vault_inbox_and_saves_entries_as_notes_on_apply(client, home):
    inbox = home["vault"] / "Rover" / "Inbox"
    _write(inbox / "facts.md", "# About me\n- Plays chess\n- Reads sci-fi\n")
    _write(inbox / "skip.txt", "- ignored\n")
    _write(home["data"] / "notes.json", [{"id": "note_existing", "text": "Plays chess", "created_at": 1.0}])

    preview = client.post("/api/v1/obsidian/import/preview", json={"vault_dir": str(home["vault"])})
    assert preview.status_code == 200, preview.text[:300]
    body = preview.json()
    assert body["applied"] is False and [e["text"] for e in body["entries"]] == ["Plays chess", "Reads sci-fi"]
    assert json.loads((home["data"] / "notes.json").read_text(encoding="utf-8")) == [
        {"id": "note_existing", "text": "Plays chess", "created_at": 1.0}
    ]

    applied = client.post(
        "/api/v1/obsidian/import/preview", json={"vault_dir": str(home["vault"]), "apply": True}
    )
    assert applied.status_code == 200, applied.text[:300]
    body = applied.json()
    assert body["applied"] is True and body["saved"] == 1 and body["skipped_existing"] == 1
    rows = json.loads((home["data"] / "notes.json").read_text(encoding="utf-8"))
    assert [r["text"] for r in rows] == ["Plays chess", "Reads sci-fi"]
    assert rows[1]["id"].startswith("note_")

    again = client.post(
        "/api/v1/obsidian/import/preview", json={"vault_dir": str(home["vault"]), "apply": True}
    )
    assert again.status_code == 200
    assert again.json()["saved"] == 0 and again.json()["skipped_existing"] == 2
    assert len(json.loads((home["data"] / "notes.json").read_text(encoding="utf-8"))) == 2


def test_import_route_write_failure_is_503_and_leaves_no_temp_file(client, home):
    (home["data"] / "notes.json").mkdir()  # a folder where the notes file should be
    r = client.post(
        "/api/v1/obsidian/import/preview",
        json={"files": {"a.md": "- one entry\n"}, "apply": True},
    )
    assert r.status_code == 503
    assert "may be incomplete" in r.json()["detail"]
    assert sorted(p.name for p in home["data"].iterdir()) == ["notes.json"], "no temp file left behind"
    assert client.post("/api/v1/obsidian/import/preview", json={"files": {"a.md": "- one entry\n"}}).status_code == 200


# ----------------------------------------------------------------------- auth
def test_without_a_token_only_this_machine_is_served(client, home):
    assert client.get("/api/v1/obsidian/preview").status_code == 200
    assert client.post("/api/v1/obsidian/export", json={"vault_dir": str(home["vault"])}).status_code == 200

    proxied = client.get("/api/v1/obsidian/preview", headers={"X-Forwarded-For": f"{LAN[0]}, 127.0.0.1"})
    assert proxied.status_code == 403
    proxied_write = client.post(
        "/api/v1/obsidian/export",
        json={"vault_dir": str(home["vault"]), "apply": True},
        headers={"X-Forwarded-For": LAN[0]},
    )
    assert proxied_write.status_code == 403

    from gateway.gateway import app

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/obsidian/preview").status_code == 403
    assert remote.post("/api/v1/obsidian/export", json={"vault_dir": str(home["vault"]), "apply": True}).status_code == 403
    assert remote.post("/api/v1/obsidian/import/preview", json={"files": {"a.md": "- x\n"}, "apply": True}).status_code == 403
    assert not (home["vault"] / "Rover").exists(), "refused requests wrote nothing"
    assert not (home["data"] / "notes.json").exists()


def test_token_set_requires_the_header_for_local_and_remote(home, no_token, monkeypatch):
    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    from gateway.gateway import app

    local = TestClient(app, client=LOCAL)
    vault_arg = str(home["vault"])
    assert local.get("/api/v1/obsidian/preview").status_code == 401
    assert local.get(f"/api/v1/obsidian/preview?token={TOKEN}").status_code == 401, "?token= is ignored on JSON routes"
    assert local.get("/api/v1/obsidian/preview", headers={"X-Rover-Token": "wrong"}).status_code == 401
    assert local.post("/api/v1/obsidian/export", json={"vault_dir": vault_arg, "apply": True}).status_code == 401
    assert (
        local.post(
            "/api/v1/obsidian/export", json={"vault_dir": vault_arg}, headers={"X-Rover-Token": "wrong"}
        ).status_code
        == 401
    )
    assert not (home["vault"] / "Rover").exists()

    ok = local.post(
        "/api/v1/obsidian/export",
        json={"vault_dir": vault_arg, "apply": True},
        headers={"X-Rover-Token": TOKEN},
    )
    assert ok.status_code == 200 and ok.json()["applied"] is True
    assert local.get("/api/v1/obsidian/preview", headers={"X-Rover-Token": TOKEN}).status_code == 200
    assert (
        local.post(
            "/api/v1/obsidian/import/preview",
            json={"files": {"a.md": "- needs token\n"}},
            headers={"X-Rover-Token": TOKEN},
        ).status_code
        == 200
    )

    remote = TestClient(app, client=LAN)
    assert remote.get("/api/v1/obsidian/preview").status_code == 401
    assert remote.post("/api/v1/obsidian/export", json={"vault_dir": vault_arg}).status_code == 401
    assert remote.get("/api/v1/obsidian/preview", headers={"X-Rover-Token": TOKEN}).status_code == 200
    assert (
        remote.post(
            "/api/v1/obsidian/export",
            json={"vault_dir": vault_arg},
            headers={"X-Rover-Token": TOKEN},
        ).status_code
        == 200
    )


def test_cross_origin_wrong_content_type_and_rate_limit_are_refused(client, home):
    vault_arg = str(home["vault"])
    for origin in ("http://evil.example", "https://evil.example", "null", "file://"):
        r = client.post(
            "/api/v1/obsidian/export",
            json={"vault_dir": vault_arg, "apply": True},
            headers={"Origin": origin},
        )
        assert r.status_code == 403, origin
    ok = client.post(
        "/api/v1/obsidian/export",
        json={"vault_dir": vault_arg},
        headers={"Origin": "http://127.0.0.1:8000"},
    )
    assert ok.status_code == 200

    payload = json.dumps({"vault_dir": vault_arg})
    assert client.post("/api/v1/obsidian/export", content=payload, headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post("/api/v1/obsidian/import/preview", data={"files": "x"}).status_code == 415
    assert not (home["vault"] / "Rover").exists()

    # One same-origin write was already counted above; the next 29 pass and the 31st is 429.
    from gateway.routes_feedback import WRITES_PER_MINUTE

    for _ in range(WRITES_PER_MINUTE - 1):
        assert client.post("/api/v1/obsidian/import/preview", json={"files": {}}).status_code == 200
    limited = client.post("/api/v1/obsidian/import/preview", json={"files": {}})
    assert limited.status_code == 429
    assert limited.headers.get("Retry-After")


# --------------------------------------------------------------------- wiring
def test_routes_are_wired_under_the_gateway_gate():
    source = (ROOT / "gateway" / "gateway.py").read_text(encoding="utf-8")
    assert "from gateway.routes_obsidian import router as _obsidian_router" in source
    assert "app.include_router(_obsidian_router, dependencies=_gate_control)" in source
    router_source = (ROOT / "gateway" / "routes_obsidian.py").read_text(encoding="utf-8")
    assert 'router = APIRouter(prefix="/api/v1"' in router_source
    for fragment in (
        '@router.get("/obsidian/preview")',
        '@router.post("/obsidian/export", dependencies=[Depends(_guard_write)])',
        '@router.post("/obsidian/import/preview", dependencies=[Depends(_guard_write)])',
    ):
        assert fragment in router_source, fragment


def test_export_is_read_only_over_stores_and_imports_no_network_client():
    banned_network = {"urllib", "requests", "httpx", "socket", "http", "aiohttp", "websocket", "websockets"}
    for rel in ("core/obsidian_export.py", "gateway/routes_obsidian.py", "rover_cli/g_obsidian.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert not (imported & banned_network), f"{rel} imports a network client: {sorted(imported & banned_network)}"

    core_source = (ROOT / "core" / "obsidian_export.py").read_text(encoding="utf-8")
    for banned in ("get_summary(", "MemoryFacade", "PersonalOS(", "subprocess", "eval(", "exec(", "os.system"):
        assert banned not in core_source, f"core/obsidian_export.py must stay a pure read ({banned})"
    assert "?mode=ro" in core_source and "atomic_write_text" in core_source


# ------------------------------------------------------------------------ CLI
def test_cli_obsidian_preview_export_and_import(home, capsys):
    _seed_full(home)
    from rover_cli import build_parser
    from rover_cli.g_obsidian import _run_obsidian

    parser = build_parser()
    ctx = type("Ctx", (), {"parser": parser})()

    args = parser.parse_args(["obsidian", "preview"])
    assert _run_obsidian(args, ctx) == 0
    out = capsys.readouterr().out
    assert "Rover/Notes.md" in out and "Nothing was written" in out
    assert not (home["vault"] / "Rover").exists()

    args = parser.parse_args(["obsidian", "export", "--vault", str(home["vault"])])
    assert _run_obsidian(args, ctx) == 0
    out = capsys.readouterr().out
    assert "Preview only" in out and not (home["vault"] / "Rover").exists()

    args = parser.parse_args(["obsidian", "export", "--vault", str(home["vault"]), "--apply"])
    assert _run_obsidian(args, ctx) == 0
    out = capsys.readouterr().out
    assert "Wrote 5 file(s) under Rover/ in the vault" in out
    assert (home["vault"] / "Rover" / "Notes.md").is_file()

    args = parser.parse_args(["obsidian", "export", "--vault", str(home["vault"] / "missing")])
    assert _run_obsidian(args, ctx) == 1
    assert "Not exported" in capsys.readouterr().out

    inbox = home["vault"] / "Rover" / "Inbox"
    _write(inbox / "facts.md", "# Facts\n- Plays chess\n")
    seed_notes = (home["data"] / "notes.json").read_text(encoding="utf-8")
    args = parser.parse_args(["obsidian", "import", "--vault", str(home["vault"])])
    assert _run_obsidian(args, ctx) == 0
    out = capsys.readouterr().out
    assert "Plays chess" in out and "Preview only" in out
    assert (home["data"] / "notes.json").read_text(encoding="utf-8") == seed_notes, "a preview never changes notes"

    args = parser.parse_args(["obsidian", "import", "--vault", str(home["vault"]), "--apply"])
    assert _run_obsidian(args, ctx) == 0
    out = capsys.readouterr().out
    assert "Saved 1 note(s); skipped 0" in out
    rows = json.loads((home["data"] / "notes.json").read_text(encoding="utf-8"))
    assert [r["text"] for r in rows] == ["Old idea", "Fresh idea", "Line one\r\nline two", "Plays chess"]

    args = parser.parse_args(["obsidian", "import", "--vault", str(home["vault"]), "--apply"])
    assert _run_obsidian(args, ctx) == 0
    assert "Saved 0 note(s); skipped 1" in capsys.readouterr().out
    assert len(json.loads((home["data"] / "notes.json").read_text(encoding="utf-8"))) == 4

    args = parser.parse_args(["obsidian", "import", "--vault", str(home["vault"] / "missing")])
    assert _run_obsidian(args, ctx) == 1
    assert "Not imported" in capsys.readouterr().out


def test_cli_import_write_failure_returns_nonzero(home, capsys):
    _seed_full(home)
    inbox = home["vault"] / "Rover" / "Inbox"
    _write(inbox / "facts.md", "- Plays chess\n")
    (home["data"] / "notes.json").unlink()
    (home["data"] / "notes.json").mkdir()  # a folder where the notes file should be
    from rover_cli import build_parser
    from rover_cli.g_obsidian import _run_obsidian

    parser = build_parser()
    args = parser.parse_args(["obsidian", "import", "--vault", str(home["vault"]), "--apply"])
    assert _run_obsidian(args, type("Ctx", (), {"parser": parser})()) == 1
    assert "Not saved" in capsys.readouterr().out


def test_cli_help_lists_obsidian_under_developers_and_bare_command_parses():
    from rover_cli import COMMANDS, build_parser

    assert "obsidian" in COMMANDS
    text = build_parser().format_help()
    first = text.split("Start here:", 1)[1].split("Developers -", 1)[0]
    assert "obsidian" not in first, "obsidian stays out of the three normal commands"
    assert "  obsidian " in text
    parser = build_parser()
    assert parser.parse_args(["obsidian"]).obsidian_action is None
    assert parser.parse_args(["obsidian", "preview"]).obsidian_action == "preview"
    assert parser.parse_args(["obsidian", "export", "--vault", "x"]).apply is False
    assert parser.parse_args(["obsidian", "export", "--vault", "x", "--apply"]).apply is True
    assert parser.parse_args(["obsidian", "import", "--vault", "x", "--apply"]).apply is True
