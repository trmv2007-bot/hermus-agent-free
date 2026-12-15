"""Tests for the sentinel (always-alert core) + its harness driver + CLI wiring."""

from __future__ import annotations

import json

from core.events.bus import EventBus
from core.harness.tasks import Task
from core.sentinel import Sentinel, envelope_from_dict, run_sentinel_task, thresholds


def _sentinel(tmp_path, **kw):
    bus = EventBus(log_path=tmp_path / "events.jsonl")
    calls = {"enqueued": [], "notified": [], "recorded": []}

    def enqueue(kind, payload):
        calls["enqueued"].append({"kind": kind, "payload": payload})
        return {"ok": True}

    def notify(text, severity):
        calls["notified"].append({"text": text, "severity": severity})
        return {"ok": True}

    s = Sentinel(
        bus=bus,
        enqueue=enqueue,
        notify=notify,
        recorder=calls["recorded"].append,
        focus_provider=lambda: [],
        **kw,
    )
    return s, bus, calls


def _ev(**kw):
    return envelope_from_dict(kw)


# --------------------------------------------------------------------------- salience / decisions


def test_thresholds_from_config():
    th = thresholds()
    assert th["alert"] == 0.75 and th["enqueue"] == 0.5 and th["note"] == 0.25
    from core.config import config

    assert config.sentinel_alert_threshold == 0.75


def test_critical_incident_alerts_and_enqueues(tmp_path):
    s, bus, calls = _sentinel(tmp_path)
    s.subscribe()  # wire inline reactions, as the daemon does
    d = s.handle_event(_ev(type="incident", command="circuit_open", status="failed", args={"severity": "critical"}))
    assert d["action"] == "alert" and d["salience"] >= 0.75
    assert calls["enqueued"] and calls["notified"] and calls["recorded"]
    # decision event published on the bus, and handling it does not recurse
    types = [getattr(e, "type", "") for e in bus.recent(limit=10)]
    assert "sentinel.decision" in types
    # ...and the decision event coming back is not recorded as a decision of its
    # own: one row per decision, not two
    assert len(s.decisions) == 1
    assert all(row["type"] != "sentinel.decision" for row in calls["recorded"])


def test_heartbeat_ignored(tmp_path):
    s, _, calls = _sentinel(tmp_path)
    d = s.handle_event(_ev(type="presence.heartbeat", command="beat", args={"n": 1}))
    assert d["action"] == "ignore"
    assert not calls["enqueued"] and not calls["notified"]


def test_mid_severity_enqueues_without_alert(tmp_path):
    s, _, calls = _sentinel(tmp_path)
    d = s.handle_event(_ev(type="watchdog.fix_failed", command="repair", args={"severity": "warn", "pattern": "X"}))
    assert d["action"] == "enqueue"
    assert calls["enqueued"] and not calls["notified"]


def test_duplicate_event_deescalates(tmp_path):
    s, _, _ = _sentinel(tmp_path)
    ev = _ev(type="incident", command="disk_full", status="failed", args={"severity": "critical"})
    d1 = s.handle_event(ev)
    d2 = s.handle_event(ev)
    assert d1["action"] == "alert" and d2["action"] == "note" and d2["duplicate"] is True


def test_focus_boost(tmp_path):
    bus = EventBus(log_path=tmp_path / "e.jsonl")
    s = Sentinel(bus=bus, enqueue=lambda k, p: {"ok": True}, notify=lambda t, x: {"ok": True}, focus_provider=lambda: ["deploy"])
    # base default 0.2 + failed 0.15 = 0.35 (note) -> +focus 0.2 = 0.55 (enqueue)
    d = s.handle_event(_ev(type="custom.event", command="deploy failed", status="failed", args={"text": "deploy failed"}))
    assert d["action"] == "enqueue"
    assert any("focus_match" in r for r in d["reasons"])


def test_llm_triage_with_mock_falls_back_to_note(tmp_path):
    from core.sentinel import build_llm

    llm, res = build_llm("mock/mock")
    assert res["ok"] and llm is not None
    s, _, _ = _sentinel(tmp_path, llm=llm, model="mock/mock", use_llm_triage=True)
    # signal.* base weight 0.45 lands in the LLM-triage band [0.45, 0.5)
    d = s.handle_event(_ev(type="signal.new", command="triage_me", args={"title": "x"}))
    assert any("llm_triage" in r for r in d["reasons"])
    assert d["action"] == "note"  # mock echo is not JSON -> conservative fallback, never auto-act


# --------------------------------------------------------------------------- harness driver


def test_run_sentinel_task_writes_artifacts(tmp_path):
    task = Task(
        id="t",
        prompt="critical incident",
        driver="sentinel",
        event={"type": "incident", "command": "db_down", "status": "failed", "args": {"severity": "critical"}},
        checks=[],
    )
    out = run_sentinel_task(task, tmp_path / "ws", model="mock/mock")
    ws = tmp_path / "ws"
    assert (ws / "sentinel_decisions.jsonl").is_file()
    assert (ws / "enqueued.jsonl").is_file() and (ws / "alerts.jsonl").is_file()
    assert out["decisions"][0]["action"] == "alert"
    parsed = json.loads(out["response"])
    assert parsed["decisions"][0]["action"] == "alert"


def test_harness_sentinel_suite_passes_offline(tmp_path):
    from core.harness.runner import HarnessRunner, RunOptions

    runner = HarnessRunner(runs_dir=tmp_path / "runs")
    report = runner.run_suite("sentinel", RunOptions(model="mock/mock", timeout_s=30, tag="sentinel-test"))
    s = report["summary"]
    assert s["runs"] == 6, [t["id"] for t in report["tasks"] if not t["success"]]
    assert s["passed"] == 6 and s["success_rate"] == 1.0
    # artifacts per task
    for t in report["tasks"]:
        assert (tmp_path / "runs" / report["run_id"] / "tasks" / t["id"] / "result.json").is_file()


# --------------------------------------------------------------------------- CLI


def test_cli_sentinel_subcommands_parse():
    from rover_cli import COMMANDS, build_parser

    assert "sentinel" in COMMANDS
    parser = build_parser()
    assert parser.parse_args(["sentinel", "run", "--once", "--model", "mock/mock"]).sentinel_action == "run"
    t = parser.parse_args(["sentinel", "test", '{"type": "incident"}'])
    assert t.sentinel_action == "test" and t.event.startswith("{")
    assert parser.parse_args(["sentinel", "status"]).sentinel_action == "status"
    assert parser.parse_args(["sentinel", "install"]).sentinel_action == "install"


def test_cli_sentinel_test_prints_decision(capsys):
    from rover_cli import build_parser, g_runtime
    from rover_cli._common import CLIContext

    parser = build_parser()
    ctx = CLIContext(parser=parser)
    ev = json.dumps({"type": "incident", "command": "circuit_open", "status": "failed", "args": {"severity": "critical"}})
    g_runtime._run_sentinel(parser.parse_args(["sentinel", "test", ev]), ctx)
    out = capsys.readouterr().out
    assert '"action": "alert"' in out and "salience" in out


# --------------------------------------------------------------------------- decision log


def test_kept_open_recorder_is_durable_before_it_returns(tmp_path):
    """A decision must be on disk by the time the recorder returns.

    The daemon keeps the log open instead of opening and closing it per event;
    that is only acceptable while the durability of a recorded decision is the
    same as before, so an abrupt exit right after a row must not lose it.
    """
    from core.sentinel import default_recorder

    path = tmp_path / "decisions.jsonl"
    rec = default_recorder(path, keep_open=True)
    rec({"i": 1, "action": "ignore"})
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    rec({"i": 2, "action": "note"})
    assert [json.loads(line)["i"] for line in path.read_text(encoding="utf-8").splitlines()] == [1, 2]
    rec.close()


def test_kept_open_recorder_keeps_order_across_threads(tmp_path):
    import threading

    from core.sentinel import default_recorder

    path = tmp_path / "decisions.jsonl"
    rec = default_recorder(path, keep_open=True)

    def write(tag):
        for i in range(20):
            rec({"tag": tag, "i": i})

    threads = [threading.Thread(target=write, args=(tag,)) for tag in ("a", "b", "c")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 60
    for tag in ("a", "b", "c"):
        assert [row["i"] for row in rows if row["tag"] == tag] == list(range(20))
    rec.close()


def test_a_decision_is_audited_once_not_twice(tmp_path):
    """One row per decision, whatever the bus does with the decision event.

    The daemon subscribes the sentinel to every bus event, and each decision
    republishes ``sentinel.decision`` - which the sentinel then saw as an input
    event and recorded again. On one install that was 6,114 of 12,229 rows: half
    the audit trail telling itself it had ignored itself.
    """
    from core.sentinel import default_recorder

    log = tmp_path / "decisions.jsonl"
    bus = EventBus(log_path=tmp_path / "events.jsonl")
    s = Sentinel(
        bus=bus,
        enqueue=lambda kind, payload: {"ok": True},
        notify=lambda text, severity: {"ok": True},
        recorder=default_recorder(log),
        focus_provider=lambda: [],
    )
    s.subscribe()
    s.handle_event(_ev(type="incident", command="circuit_open", status="failed", args={"severity": "critical"}))

    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["type"] for row in rows] == ["incident"]
    assert s.decisions and all(row["type"] != "sentinel.decision" for row in s.decisions)
    # the event itself is still on the bus: the gateway's check-in consumer and
    # the proactive trigger both read it there, and neither reads the log
    assert any(getattr(e, "type", "") == "sentinel.decision" for e in bus.recent(limit=10))


def _log_lines(path):
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_decisions_log_rotates_by_size_and_keeps_every_row_whole(tmp_path):
    from core.sentinel import default_recorder, rotated_decisions_paths

    log = tmp_path / "decisions.jsonl"
    # ~100 bytes a row inside a 2 KB cap and 8 kept generations: every row these
    # two hundred write fits inside the retention, so "no row lost" is a real claim
    rec = default_recorder(log, keep_open=True, max_bytes=2048, keep=8)
    for i in range(120):
        rec({"i": i, "action": "note", "pad": "x" * 60})
    rec.close()

    files = [log, *rotated_decisions_paths(log, 8)]
    sizes = {p.name: (p.stat().st_size if p.is_file() else 0) for p in files}
    rotations = sum(1 for p in rotated_decisions_paths(log, 8) if p.is_file())
    assert rotations >= 3, sizes
    assert not (tmp_path / "decisions.jsonl.9").exists(), "retention is exactly `keep` files"
    assert all(size <= 2048 + 200 for size in sizes.values()), sizes

    seen = []
    for path in files:
        for line in _log_lines(path):
            seen.append(json.loads(line)["i"])  # a spliced line would raise here
    assert sorted(seen) == list(range(120)), "no row lost, none duplicated, none spliced"


def test_rotation_while_a_turn_holds_the_log_open_loses_nothing(tmp_path):
    """A running turn keeps one handle; sleep 8 MiB of decisions land beside it.

    The turn's own appends must survive another writer rotating the file out from
    under it: the handle is re-opened on the live path instead of continuing to
    write into the archived generation.
    """
    from core.sentinel import default_recorder, read_decisions_tail, rotated_decisions_paths

    log = tmp_path / "decisions.jsonl"
    turn = default_recorder(log, keep_open=True, max_bytes=2048, keep=4)
    turn({"i": "turn-before", "action": "note"})

    # a second writer, the way `rover sentinel run --once` appends: open per row
    other = default_recorder(log, keep_open=False, max_bytes=2048, keep=4)
    for i in range(60):
        other({"i": f"other-{i}", "action": "note", "pad": "y" * 50})
    turn({"i": "turn-after", "action": "note"})
    turn.close()

    files = [log, *rotated_decisions_paths(log, 4)]
    assert sum(1 for p in rotated_decisions_paths(log, 4) if p.is_file()) >= 1
    rows = []
    for path in files:
        for line in _log_lines(path):
            rows.append(json.loads(line))
    ids = [row["i"] for row in rows]
    assert len(ids) == len(set(ids)) == 62, ids
    assert "turn-before" in ids and "turn-after" in ids
    # the in-flight turn's last row is in the live file, not an archived one
    assert "turn-after" in [json.loads(line)["i"] for line in _log_lines(log)]
    tail = read_decisions_tail(3, path=log)
    assert [row["i"] for row in tail][-1] == "turn-after"


def test_decisions_tail_spans_rotated_files(tmp_path):
    from core.sentinel import default_recorder, read_decisions_tail

    log = tmp_path / "decisions.jsonl"
    rec = default_recorder(log, keep_open=True, max_bytes=1024, keep=3)
    for i in range(80):
        rec({"i": i, "action": "note", "pad": "z" * 40})
    rec.close()
    tail = read_decisions_tail(12, path=log)
    assert len(tail) == 12
    assert [row["i"] for row in tail] == list(range(68, 80))
