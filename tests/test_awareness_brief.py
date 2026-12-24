"""PC-awareness lines in the Room brief (roadmap item 16).

Everything here runs against an isolated ``ROVER_HOME`` + ``ROVER_DATA_DIR``
(tmp_path) and a journal written by the test: nothing reads the real desktop,
battery, clipboard or the repo's ``data/`` directory.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52100)
IST = timezone(timedelta(hours=5, minutes=30))
DAY = datetime(2026, 12, 24, tzinfo=IST)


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
    yield {"home": h, "data": data, "awareness": data / "awareness"}


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(home, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


# ------------------------------------------------------------------- seeders
def _sample(ts: datetime, *, process: str = "Code.exe", idle: float | None = 5.0,
            on_ac: bool | None = None, percent: int | None = None) -> dict:
    return {
        "ts": ts.timestamp(),
        "kind": "sample",
        "data": {"process": process, "idle": idle, "on_ac": on_ac, "percent": percent},
    }


def _write_journal(home: dict, rows: list[dict]) -> Path:
    folder = home["awareness"]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "journal.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _write_settings(home: dict, payload: dict) -> None:
    folder = home["awareness"]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "settings.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


# ----------------------------------------------------------- journal aggregate
def test_journal_activity_between_counts_active_samples_and_last_power(home):
    from core.awareness.journal import AwarenessJournal

    path = _write_journal(home, [
        _sample(_at(9, 0), idle=5.0, on_ac=True, percent=100),
        _sample(_at(9, 0) + timedelta(seconds=30), idle=10.0, on_ac=False, percent=18),
        _sample(_at(9, 1), idle=999.0, on_ac=False, percent=17),   # idle: not active
        _sample(_at(9, 1) + timedelta(seconds=30), idle=1.0, on_ac=False, percent=None),  # desktop: no percentage
        _sample(_at(8, 0), idle=1.0, on_ac=False, percent=5),     # before the window
        _sample(_at(23, 0), idle=1.0, on_ac=False, percent=3),    # after the window
        {"ts": _at(9, 2).timestamp(), "kind": "suggestion_offered", "data": {"pattern": "power.low_battery"}},
    ])
    out = AwarenessJournal(path).activity_between(_at(9, 0).timestamp(), _at(10, 0).timestamp())
    assert out["active_minutes"] == 1.5, "three active samples at 30 s each"
    assert out["last_power"] == {"on_ac": False, "percent": 17}, "latest sample that had a percentage"
    assert set(out) == {"active_minutes", "last_power"}
    assert "Code.exe" not in json.dumps(out), "app names never leave the aggregate"


def test_journal_activity_between_caps_at_the_window_and_survives_junk(home):
    from core.awareness.journal import AwarenessJournal

    rows = [_sample(_at(9, 0) + timedelta(seconds=5 * i)) for i in range(20)]
    rows += [
        {"ts": "nan", "kind": "sample", "data": {}},
        {"ts": _at(9, 10).timestamp(), "kind": "sample", "data": "not a dict"},
        {"ts": _at(9, 11).timestamp(), "kind": "sample", "data": {"idle": True, "on_ac": "yes", "percent": True}},
        {"ts": _at(9, 12).timestamp(), "kind": "sample", "data": {"idle": 0, "on_ac": False, "percent": 42}},
    ]
    path = _write_journal(home, rows)
    journal = AwarenessJournal(path)
    narrow = journal.activity_between(_at(9, 0).timestamp(), (_at(9, 0) + timedelta(minutes=2)).timestamp())
    assert narrow["active_minutes"] == 2.0, "twenty active samples would be 10 min; the 2 min window caps it"
    assert narrow["last_power"] is None
    wide = journal.activity_between(_at(9, 0).timestamp(), (_at(9, 12) + timedelta(seconds=1)).timestamp())
    assert wide["last_power"] == {"on_ac": False, "percent": 42}


# -------------------------------------------------------------- line building
def test_format_duration_is_plain_and_rounds_down():
    from core.awareness.brief_feed import format_duration

    assert format_duration(1) == "1 minute"
    assert format_duration(45.9) == "45 minutes"
    assert format_duration(59) == "59 minutes"
    assert format_duration(60) == "1 hour"
    assert format_duration(119) == "1 hour"
    assert format_duration(120) == "2 hours"
    assert format_duration(599) == "9 hours"


def test_lines_from_snapshot_evening_and_morning_wording():
    from core.awareness.brief_feed import lines_from_snapshot

    snap = {"active_minutes": 125.0, "on_ac": True, "percent": 80}
    assert lines_from_snapshot("evening", snap) == ["You have been at the PC for 2 hours today."]
    assert lines_from_snapshot("morning", snap) == ["Yesterday you were at the PC for 2 hours."]
    assert lines_from_snapshot("evening", {"active_minutes": 25.0}) == ["You have been at the PC for 25 minutes today."]
    assert lines_from_snapshot("evening", {"active_minutes": 59.0}) == ["You have been at the PC for 59 minutes today."]


def test_low_battery_line_only_when_on_battery_below_threshold():
    from core.awareness.brief_feed import lines_from_snapshot

    low = {"active_minutes": 0, "on_ac": False, "percent": 18}
    assert lines_from_snapshot("evening", low) == ["Battery is at 18% and not charging."]
    assert lines_from_snapshot("evening", {**low, "percent": 20}) == ["Battery is at 20% and not charging."], "threshold inclusive"
    assert lines_from_snapshot("evening", {**low, "percent": 21}) == []
    assert lines_from_snapshot("evening", {**low, "on_ac": True}) == [], "charging or plugged in: no line"
    assert lines_from_snapshot("evening", {**low, "on_ac": None}) == []
    assert lines_from_snapshot("evening", {**low, "percent": None}) == []
    assert lines_from_snapshot("evening", {**low, "percent": True}) == [], "a bool is not a percentage"
    assert lines_from_snapshot("evening", {**low, "battery_warn_percent": 10}) == []
    assert lines_from_snapshot("evening", {"active_minutes": True}) == []


def test_battery_line_comes_before_the_minutes_line():
    from core.awareness.brief_feed import lines_from_snapshot

    snap = {"active_minutes": 120.0, "on_ac": False, "percent": 15}
    assert lines_from_snapshot("evening", snap) == [
        "Battery is at 15% and not charging.",
        "You have been at the PC for 2 hours today.",
    ]


def test_no_data_or_bad_snapshot_gives_no_lines():
    from core.awareness.brief_feed import lines_from_snapshot

    assert lines_from_snapshot("evening", None) == []
    assert lines_from_snapshot("evening", {}) == []
    assert lines_from_snapshot("evening", {"active_minutes": 0.4}) == []
    assert lines_from_snapshot("evening", {"active_minutes": "lots"}) == []


# -------------------------------------------------------------------- collect
def test_collect_reads_today_for_evening_and_yesterday_for_morning(home):
    from core.awareness.brief_feed import collect

    rows = [
        _sample(_at(10, 0, day=23), idle=2.0, on_ac=True, percent=90) for _ in range(4)  # yesterday: 2 min
    ] + [
        _sample(_at(9, 0), idle=2.0, on_ac=False, percent=18) for _ in range(6)  # today: 3 min
    ]
    _write_journal(home, rows)

    evening = collect(home["data"], now=_at(18, 0), day_start=DAY, kind="evening")
    assert evening["active_minutes"] == 3.0
    assert (evening["on_ac"], evening["percent"]) == (False, 18)

    morning = collect(home["data"], now=_at(7, 0), day_start=DAY, kind="morning")
    assert morning["active_minutes"] == 2.0
    assert (morning["on_ac"], morning["percent"]) == (True, 90)


def test_collect_respects_turned_off_or_paused_awareness(home):
    from core.awareness.brief_feed import brief_lines, collect

    _write_journal(home, [_sample(_at(9, 0), on_ac=False, percent=10) for _ in range(10)])
    assert collect(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") is not None

    _write_settings(home, {"enabled": False})
    assert collect(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") is None
    assert brief_lines(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") == []

    _write_settings(home, {"paused": True})
    assert collect(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") is None

    _write_settings(home, {"enabled": True, "paused": False, "battery_warn_percent": 10})
    out = collect(home["data"], now=_at(18, 0), day_start=DAY, kind="evening")
    assert out["battery_warn_percent"] == 10


def test_collect_uses_the_configured_battery_threshold(home):
    from core.awareness.brief_feed import brief_lines

    _write_journal(home, [_sample(_at(9, 0), on_ac=False, percent=25) for _ in range(4)])
    assert brief_lines(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") == [
        "You have been at the PC for 2 minutes today."
    ]
    _write_settings(home, {"battery_warn_percent": 30})
    assert brief_lines(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") == [
        "Battery is at 25% and not charging.",
        "You have been at the PC for 2 minutes today.",
    ]


def test_collect_creates_nothing_and_tolerates_a_missing_or_broken_journal(home):
    from core.awareness.brief_feed import brief_lines, collect

    assert collect(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") is None
    folder = home["awareness"]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "journal.jsonl").write_text("not json\n{\"broken\": \n", encoding="utf-8")
    (folder / "settings.json").write_text("{oops", encoding="utf-8")
    assert brief_lines(home["data"], now=_at(18, 0), day_start=DAY, kind="evening") == []
    assert sorted(p.name for p in folder.iterdir()) == ["journal.jsonl", "settings.json"], "nothing created"


# ---------------------------------------------------------- brief integration
def test_brief_without_awareness_flag_is_unchanged_even_with_journal_data(home):
    from core.brief import build_brief

    _write_journal(home, [_sample(_at(9, 0), on_ac=False, percent=10) for _ in range(10)])
    _write_json(home["data"] / "personal_os.json", [{"id": "t1", "title": "Buy milk", "status": "open"}])
    out = build_brief(now=_at(18, 0))
    assert out["lines"] == ["1 open task - next: Buy milk"]
    out = build_brief(now=_at(18, 0), awareness=False)
    assert out["lines"] == ["1 open task - next: Buy milk"]


def test_evening_brief_with_awareness_reads_today_from_the_journal(home):
    from core.brief import MAX_LINES, build_brief

    _write_journal(home, [
        *[_sample(_at(9, 0) + timedelta(seconds=30 * i), on_ac=False, percent=18) for i in range(8)],  # 4 min, last 18%
        _sample(_at(8, 0), on_ac=True, percent=100),  # earlier sample with percentage: latest wins
    ])
    out = build_brief(now=_at(18, 0), awareness=True)
    assert out["kind"] == "evening"
    assert out["lines"] == [
        "Battery is at 18% and not charging.",
        "You have been at the PC for 4 minutes today.",
    ]
    assert len(out["lines"]) <= MAX_LINES


def test_morning_brief_with_awareness_reports_yesterday_only(home):
    from core.brief import build_brief

    _write_journal(home, [
        *[_sample(_at(16, 0, day=23) + timedelta(seconds=30 * i), idle=1.0, on_ac=True, percent=80) for i in range(4)],  # 2 min yesterday
        *[_sample(_at(9, 0, day=24), idle=1.0, on_ac=False, percent=12) for i in range(20)],  # today: must not leak into morning
    ])
    out = build_brief(now=_at(7, 0), awareness=True)
    assert out["kind"] == "morning"
    assert out["lines"] == ["Yesterday you were at the PC for 2 minutes."]


def test_brief_accepts_an_injected_snapshot(home):
    from core.brief import build_brief

    snap = {"active_minutes": 125.0, "on_ac": False, "percent": 18}
    evening = build_brief(now=_at(18, 0), awareness=snap)
    assert evening["lines"] == [
        "Battery is at 18% and not charging.",
        "You have been at the PC for 2 hours today.",
    ]
    morning = build_brief(now=_at(7, 0), awareness=snap)
    assert morning["lines"] == [
        "Battery is at 18% and not charging.",
        "Yesterday you were at the PC for 2 hours.",
    ]
    assert build_brief(now=_at(7, 0), awareness={})["lines"] == ["Nothing new since yesterday."]


def test_no_awareness_data_keeps_the_existing_fallback_and_line_lists(home):
    from core.brief import build_brief

    _write_json(home["data"] / "personal_os.json", [
        {"id": "t1", "title": "Buy milk", "status": "open", "priority": "normal", "created_at": 1},
    ])
    assert build_brief(now=_at(18, 0), awareness=True)["lines"] == ["1 open task - next: Buy milk"]
    assert build_brief(now=_at(7, 0), awareness=True)["lines"] == ["1 open task - next: Buy milk"]
    empty_evening = build_brief(now=_at(18, 0), awareness=True)
    assert empty_evening["lines"] == ["1 open task - next: Buy milk"]
    (home["data"] / "personal_os.json").unlink()
    assert build_brief(now=_at(18, 0), awareness=True)["lines"] == ["Nothing new today."]
    _write_journal(home, [])
    assert build_brief(now=_at(18, 0), awareness=True)["lines"] == ["Nothing new today."]
    assert build_brief(now=_at(7, 0), awareness=True)["lines"] == ["Nothing new since yesterday."]


def test_paused_awareness_produces_no_brief_lines(home):
    from core.brief import build_brief

    _write_journal(home, [_sample(_at(9, 0), on_ac=False, percent=10) for _ in range(10)])
    _write_settings(home, {"paused": True})
    assert build_brief(now=_at(18, 0), awareness=True)["lines"] == ["Nothing new today."]
    _write_settings(home, {"enabled": False})
    assert build_brief(now=_at(18, 0), awareness=True)["lines"] == ["Nothing new today."]


def test_pc_line_never_displaces_the_existing_last_five_and_cap_holds(home):
    from core.brief import MAX_LINES, build_brief

    _write_json(home["data"] / "personal_os.json", [
        {"id": "t1", "title": "Buy milk", "status": "open", "priority": "normal", "created_at": 1},
    ])
    _write_json(home["home"] / "memory" / "approval_requests.json", {
        "requests": [{"id": "a1", "status": "pending", "created_at": _at(8).isoformat()}],
    })
    missions = home["home"] / "missions"
    missions.mkdir(parents=True, exist_ok=True)
    (missions / "msn_0000.json").write_text(json.dumps({"mission_id": "msn_0000", "state": "blocked"}), encoding="utf-8")
    jobs = home["data"] / "jobs" / "jobs.jsonl"
    jobs.parent.mkdir(parents=True, exist_ok=True)
    jobs.write_text(
        json.dumps({"ts": _at(9, 0, day=23).isoformat(), "job_id": "job_brief0001", "event": "queued", "kind": "runtime.turn"}) + "\n",
        encoding="utf-8",
    )
    _write_journal(home, [
        *[_sample(_at(10, 0, day=23) + timedelta(seconds=30 * i), on_ac=False, percent=18) for i in range(8)],
    ])

    # Yesterday 10:00 samples: low battery + 4 minutes at the PC, both in the
    # morning brief's window. The reflective PC line is the one dropped at the cap.
    morning = build_brief(now=_at(7, 0), awareness=True)
    assert len(morning["lines"]) == MAX_LINES
    assert morning["lines"] == [
        "1 open task - next: Buy milk",
        "You have 1 approval waiting.",
        "Battery is at 18% and not charging.",
        "1 goal is blocked.",
        "Yesterday you asked Rover 1 thing.",
    ]

    # Same journal, evening digest: those samples were yesterday, so only the
    # existing open items remain and no PC line leaks across the day boundary.
    evening = build_brief(now=_at(18, 0), awareness=True)
    assert evening["lines"] == [
        "1 open task - next: Buy milk",
        "You have 1 approval waiting.",
        "1 goal is blocked.",
    ]


def test_quiet_hours_and_windows_still_apply_with_awareness(home):
    from core.brief import build_brief

    snap = {"active_minutes": 120.0, "on_ac": False, "percent": 10}
    for hour, minute in ((22, 0), (23, 30), (0, 0), (4, 59), (11, 0), (13, 0), (16, 59)):
        out = build_brief(now=_at(hour, minute), awareness=snap)
        assert out["kind"] == "none" and out["lines"] == [] and out["title"] == ""


def test_no_window_title_app_name_or_clipboard_text_reaches_a_brief_line(home):
    from core.brief import build_brief

    _write_journal(home, [
        _sample(_at(9, 0) + timedelta(seconds=30 * i), process="BankingApp.exe", idle=1.0, on_ac=True, percent=90)
        for i in range(4)
    ])
    out = build_brief(now=_at(18, 0), awareness=True)
    text = json.dumps(out)
    assert "BankingApp" not in text and "BankingApp" not in " ".join(out["lines"])
    assert out["lines"] == ["You have been at the PC for 2 minutes today."]

    injected = {
        "active_minutes": 60.0,
        "on_ac": False,
        "percent": 15,
        "title": "PRIVATE-TITLE - online banking",
        "process": "chrome.exe",
        "clipboard_hash": "deadbeefcafebabe",
        "clipboard": "PRIVATE-CLIPBOARD-TEXT",
    }
    leaked = build_brief(now=_at(18, 0), awareness=injected)
    blob = json.dumps(leaked)
    for secret in ("PRIVATE-TITLE", "chrome.exe", "deadbeef", "PRIVATE-CLIPBOARD-TEXT"):
        assert secret not in blob
    assert leaked["lines"] == [
        "Battery is at 15% and not charging.",
        "You have been at the PC for 1 hour today.",
    ]


# ---------------------------------------------------------------------- route
def test_route_passes_awareness_and_returns_pc_lines_from_the_journal(client, home):
    from gateway import routes_brief

    source = (ROOT / "gateway" / "routes_brief.py").read_text(encoding="utf-8")
    assert "awareness=True" in source
    assert routes_brief.router is not None

    empty = client.get("/api/v1/brief/today?at=2026-12-24T18:00:00%2B05:30").json()
    assert empty["lines"] == ["Nothing new today."], "no journal: the brief is unchanged"

    _write_journal(home, [
        _sample(_at(9, 0) + timedelta(seconds=30 * i), on_ac=False, percent=18) for i in range(8)
    ])
    r = client.get("/api/v1/brief/today?at=2026-12-24T18:00:00%2B05:30")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert set(body) == {"kind", "title", "lines", "quiet", "generated_at", "local_date"}
    assert body["kind"] == "evening"
    assert body["lines"] == [
        "Battery is at 18% and not charging.",
        "You have been at the PC for 4 minutes today.",
    ]
    assert len(body["lines"]) <= 5


# -------------------------------------------------- existing perception reuse
def test_existing_desktop_provider_is_the_snapshot_source_and_clipboard_is_hash_only():
    from core.connectors.desktop import DesktopProvider, read_desktop

    raw_text = "PRIVATE-CLIPBOARD-TEXT"

    class Fake(DesktopProvider):
        def focused_window(self):
            return {"title": "x" * 500, "process": "Code.exe", "pid": 1, "rect": None, "fullscreen": False}, None

        def visible_windows(self, limit: int = 40):
            return [], None

        def power(self):
            return {"on_ac": False, "percent": 18, "seconds_left": 600, "source": "fake"}, None

        def idle_seconds(self):
            return 12.5, None

        def displays(self):
            return [], None

        def clipboard(self):
            return {"kind": "text", "hash": "a" * 64, "length": len(raw_text)}, None

    snap = read_desktop(Fake())
    assert snap["idle"]["value"]["seconds"] == 12.5
    assert snap["power"]["value"]["percent"] == 18 and snap["power"]["value"]["on_ac"] is False
    assert len(snap["focused"]["value"]["title"]) <= 125, "titles are capped (limit 120 plus a mark)"
    clipboard = snap["clipboard"]["value"]
    assert clipboard["kind"] == "text" and "hash" in clipboard
    assert raw_text not in json.dumps(snap), "clipboard text never enters a snapshot"


# ------------------------------------------------------- poller -> brief feed
def test_poller_journals_samples_the_brief_can_read(tmp_path, monkeypatch):
    """The gateway's poller writes only coarse fields and the brief feed reads them."""
    import time as _time

    from core.awareness.journal import AwarenessJournal
    from core.awareness.service import AwarenessService
    from core.awareness.settings import SettingsStore
    from core.connectors.desktop import DesktopProvider

    class Fake(DesktopProvider):
        def focused_window(self):
            return {"title": "PRIVATE-WINDOW-TITLE", "process": "Code.exe", "pid": 1, "rect": None, "fullscreen": False}, None

        def visible_windows(self, limit: int = 40):
            return [], None

        def power(self):
            return {"on_ac": False, "percent": 18, "seconds_left": 600, "source": "fake"}, None

        def idle_seconds(self):
            return 4.0, None

        def displays(self):
            return [], None

        def clipboard(self):
            return {"kind": "text", "hash": "b" * 64, "length": 13}, None

    monkeypatch.setenv("ROVER_AWARENESS_POLLER", "1")
    folder = tmp_path / "awareness"
    folder.mkdir()
    journal_path = folder / "journal.jsonl"
    # No proactive suggestions here: this test only covers sampling -> brief.
    (folder / "settings.json").write_text(json.dumps({"proactive": False}), encoding="utf-8")
    # A fake journal clock ticks 30s per call so two polls are two sample
    # intervals (one observed minute of activity) without sleeping, pinned
    # inside 2026-12-24 so the evening window is deterministic.
    base_ts = DAY.timestamp() + 16 * 3600.0
    ticks = iter(range(10_000))
    journal = AwarenessJournal(journal_path, clock=lambda: base_ts + 30.0 * next(ticks))
    svc = AwarenessService(
        provider=Fake(),
        store=SettingsStore(folder / "settings.json"),
        journal=journal,
        poll_interval=0.05,
        autostart=True,
    )
    svc.ensure_poller()
    try:
        deadline = _time.time() + 5
        agg = {"active_minutes": 0.0}
        while _time.time() < deadline:
            agg = AwarenessJournal(journal_path).activity_between(DAY.timestamp(), _at(18, 0).timestamp())
            if agg.get("active_minutes", 0.0) >= 1.0:
                break
            _time.sleep(0.02)
    finally:
        svc.stop_poller()
    assert agg["active_minutes"] >= 1.0, agg
    assert agg["last_power"] == {"on_ac": False, "percent": 18}
    assert not svc.poller_running
    raw = journal_path.read_text(encoding="utf-8")
    assert "PRIVATE-WINDOW-TITLE" not in raw and "title" not in raw
    assert "clipboard" not in raw and "b" * 64 not in raw

    from core.awareness.brief_feed import brief_lines

    lines = brief_lines(tmp_path, now=_at(18, 0), day_start=DAY, kind="evening")
    assert "Battery is at 18% and not charging." in lines
    assert any(line.startswith("You have been at the PC for ") for line in lines), lines


def test_gateway_lifespan_starts_and_stops_the_awareness_poller():
    src = (ROOT / "gateway" / "gateway.py").read_text(encoding="utf-8")
    start = src.index("async def lifespan")
    body_start = src.index("_get_awareness().ensure_poller()")
    body_end = src.index("_get_awareness().stop_poller()")
    finally_at = src.index("finally:", start)
    assert start < body_start < finally_at < body_end, "poller starts in lifespan and stops on shutdown"
