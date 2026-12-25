"""Run stream resume: unknown runs are 404, Last-Event-ID resumes, cursor replay is complete."""

from __future__ import annotations

import asyncio

from core.run_events import RunBus


def _request(headers: dict[str, str] | None = None):
    from starlette.requests import Request

    raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})


def test_streaming_an_unknown_run_is_404_and_never_invents_one(monkeypatch):
    from fastapi import HTTPException

    from gateway import realtime

    bus = RunBus()
    monkeypatch.setattr(realtime, "run_bus", bus)
    try:
        asyncio.run(realtime.stream_run("ghost", _request()))
        raise AssertionError("unknown run should not stream")
    except HTTPException as exc:
        assert exc.status_code == 404
    assert bus.get("ghost") is None
    assert bus.runs() == []


def test_after_cursor_prefers_the_larger_of_query_and_last_event_id():
    from gateway.realtime import _after_from_request

    assert _after_from_request(_request({"Last-Event-ID": "7"}), 3) == 7
    assert _after_from_request(_request({"Last-Event-ID": "2"}), 5) == 5
    assert _after_from_request(_request({}), 4) == 4
    assert _after_from_request(_request({"Last-Event-ID": "not-a-number"}), 0) == 0


def test_resuming_from_a_cursor_replays_everything_missed_not_just_the_last_500():
    bus = RunBus()
    bus.start("run_resume")
    for i in range(620):
        bus.publish("run_resume", "llm_delta", {"text": str(i)})

    async def drain(after):
        aq, unsubscribe = bus.subscribe("run_resume", after=after, replay=True)
        out = []
        while not aq.empty():
            out.append(aq.get_nowait())
        unsubscribe()
        return out

    all_ids = [int(e["id"]) for e in bus.history("run_resume", after=0, limit=2000)]
    assert len(all_ids) >= 620
    resumed = asyncio.run(drain(0))
    assert len(resumed) == 500, "a fresh reader still gets a bounded recent tail"
    assert asyncio.run(drain(all_ids[-1])) == [], "cursor at the end has nothing left to replay"
    early = asyncio.run(drain(all_ids[-11]))
    assert [e["data"]["text"] for e in early if "text" in e["data"]] == [str(i) for i in range(610, 620)]
    full = asyncio.run(drain(all_ids[0]))
    assert len(full) == len(all_ids) - 1, "cursor replay is not silently cut at 500"
    assert len(full) > 500
