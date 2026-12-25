"""The Room's live rail data + the shared Rover browser (/browse, /browser/*).

Covers, against an isolated ROVER_HOME / ROVER_DATA_DIR:

* normalize_url - only http and https are ever produced; unsafe schemes are
  refused, local hosts get http, bare public hosts get https, anything else is
  a DuckDuckGo search, and nonsense is refused with one plain sentence.
* GET /missions/summary - the slim list the rail refreshes on events is
  registered before /missions/{mission_id}, carries only the small fields
  and counts open states honestly.
* /browse + its assets are served, the room markup references them, and
  the /browser/* routes sit behind the gateway token like every other
  control-plane router (header only; no query token).
"""

from __future__ import annotations

from urllib.parse import quote_plus

import pytest
from fastapi.testclient import TestClient

LOCAL = ("127.0.0.1", 52100)
LAN = ("192.168.4.90", 52190)
TOKEN = "rover-browser-test-token-21"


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
    monkeypatch.setattr("core.config.config.memory_db_path", str(data / "memory.db"), raising=False)
    monkeypatch.setattr("core.config.config.personal_space_state_path", str(data / "personal_space.json"), raising=False)
    monkeypatch.setattr("core.config.config.gateway_jobs_log", str(data / "jobs" / "jobs.jsonl"), raising=False)
    return {"home": h, "data": data, "skills": skills, "tmp": tmp_path}


@pytest.fixture()
def no_token(monkeypatch):
    monkeypatch.delenv("ROVER_GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)


@pytest.fixture()
def client(home, no_token):
    from gateway.gateway import app

    return TestClient(app, client=LOCAL)


# --------------------------------------------------------------- normalize_url
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("example.com", "https://example.com"),
        ("example.com/path?q=1", "https://example.com/path?q=1"),
        ("https://example.com/a", "https://example.com/a"),
        ("http://example.com:8080/a", "http://example.com:8080/a"),
        ("localhost:8000", "http://localhost:8000"),
        ("127.0.0.1:8000/x", "http://127.0.0.1:8000/x"),
        ("192.168.1.5", "http://192.168.1.5"),
        ("   example.com   ", "https://example.com"),
    ],
)
def test_normalize_url_gives_a_navigable_address(raw, expected):
    from core.browser_session import normalize_url

    url, error = normalize_url(raw)
    assert error is None
    assert url == expected


def test_normalize_url_turns_plain_words_into_a_search():
    from core.browser_session import SEARCH_URL, normalize_url

    url, error = normalize_url("capital of france")
    assert error is None
    assert url == SEARCH_URL + quote_plus("capital of france")


@pytest.mark.parametrize(
    "raw",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "file:///C:/Windows/win.ini",
        "data:text/html,<h1>x</h1>",
        "ftp://example.com/x",
        "chrome://settings",
        "mailto:someone@example.com",
        "http://",
        "https://",
        "example.com" + chr(10) + "next",
    ],
)
def test_normalize_url_refuses_what_is_not_http(raw):
    from core.browser_session import normalize_url

    url, error = normalize_url(raw)
    assert url is None
    assert error, "a refusal always explains itself"
    if raw.startswith(("http://", "https://")) or chr(10) in raw:
        assert "not supported" not in error, "plain http with a missing host or a line break is not a scheme refusal"
    else:
        assert "not supported" in error or "line breaks" in error


def test_normalize_url_refuses_empty_and_overlong():
    from core.browser_session import normalize_url

    for raw in ("", "   ", None, "x" * 3000):
        url, error = normalize_url(raw)
        assert url is None and error


def test_normalize_url_only_ever_produces_http_https_or_search():
    from core.browser_session import SEARCH_URL, normalize_url

    for raw in ("example.com", "localhost:1", "a b c", "http://x.y", "192.168.0.2:5000"):
        url, _ = normalize_url(raw)
        assert url.startswith(("http://", "https://", SEARCH_URL))


class _FakePage:
    """Just enough of a Playwright page to prove the history logic alone."""

    def __init__(self, url="https://a.test/"):
        self.url = url
        self.calls = []
        self.back_to = None
        self.forward_to = None

    def go_back(self, **kwargs):
        self.calls.append("go_back")
        if self.back_to is not None:
            self.url = self.back_to
            self.back_to = None

    def go_forward(self, **kwargs):
        self.calls.append("go_forward")
        if self.forward_to is not None:
            self.url = self.forward_to
            self.forward_to = None

    def goto(self, url, **kwargs):
        self.calls.append(("goto", url))
        self.url = url

    def wait_for_timeout(self, ms):
        pass

    def title(self):
        return "Fake"

    def screenshot(self, **kwargs):
        return b"\xff\xd8\xff" + b"0" * 64


def test_back_at_the_first_page_never_steps_onto_about_blank():
    """page.go_back() from the first page lands on the browser's about:blank;
    the rail's Back must do nothing there instead of leaving the page."""
    from core.browser_session import BrowserSession

    session = BrowserSession()
    page = _FakePage("https://a.test/")
    session._page = page
    session._open = True
    session._history = ["https://a.test/"]
    session._index = 0
    session._url = "https://a.test/"

    res = session._step_history(-1)
    assert res["success"] is True and res["changed"] is False
    assert "already at the first page" in res["detail"]
    assert "go_back" not in page.calls, "the browser was never asked to step past the first page"
    assert session._url == "https://a.test/" and session._index == 0

    fwd = session._step_history(1)
    assert fwd["changed"] is False and "no later page" in fwd["detail"]
    assert "go_forward" not in page.calls


def test_back_and_forward_move_along_the_recorded_history():
    from core.browser_session import BrowserSession

    session = BrowserSession()
    page = _FakePage("https://b.test/")
    page.back_to = "https://a.test/"
    page.forward_to = "https://b.test/"
    session._page = page
    session._open = True
    session._history = ["https://a.test/", "https://b.test/"]
    session._index = 1
    session._url = "https://b.test/"

    back = session._step_history(-1)
    assert back["success"] and back["changed"] is True
    assert back["url"] == "https://a.test/" and session._index == 0
    assert session.status()["can_back"] is False and session.status()["can_forward"] is True

    fwd = session._step_history(1)
    assert fwd["changed"] is True and fwd["url"] == "https://b.test/" and session._index == 1


def test_history_repairs_itself_when_the_browser_lands_elsewhere():
    """If the browser steps somewhere other than the recorded neighbour (for
    example its own about:blank), the recorded address is opened instead."""
    from core.browser_session import BrowserSession

    session = BrowserSession()
    page = _FakePage("https://b.test/")
    page.back_to = "about:blank"
    session._page = page
    session._open = True
    session._history = ["https://a.test/", "https://b.test/"]
    session._index = 1
    session._url = "https://b.test/"

    back = session._step_history(-1)
    assert back["changed"] is True and back["url"] == "https://a.test/"
    assert ("goto", "https://a.test/") in page.calls
    assert session._index == 0


def test_browser_actions_are_a_closed_list():
    from core.browser_session import ACTION_KINDS

    assert set(ACTION_KINDS) == {"click", "type", "key", "scroll", "back", "forward", "reload", "text"}
    assert "eval" not in ACTION_KINDS and "execute" not in ACTION_KINDS and "goto" not in ACTION_KINDS


# ------------------------------------------------------------ /missions/summary
class _FakeReport:
    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return dict(self._data)


def test_missions_summary_is_slim_and_counts_open_states(client, monkeypatch):
    from core.mission import mission_engine

    rows = [
        {"mission_id": "m1", "goal": "G" * 400, "state": "executing", "progress_pct": 40, "subgoals": [1, 2, 3], "evidence": ["x"] * 5, "blocker_reason": None},
        {"mission_id": "m2", "goal": "Blocked one", "state": "blocked", "progress_pct": 10, "subgoals": [], "blocker_reason": "needs a password " + "z" * 300},
        {"mission_id": "m3", "goal": "Done one", "state": "completed", "progress_pct": 100, "subgoals": [], "resumable": False},
        {"mission_id": "m4", "goal": "Paused one", "state": "paused", "progress_pct": 0, "subgoals": []},
    ]
    monkeypatch.setattr(mission_engine, "list_missions", lambda: [_FakeReport(r) for r in rows])

    res = client.get("/missions/summary?limit=2")
    assert res.status_code == 200, res.text
    body = res.json()
    assert set(body) == {"missions", "counts", "active", "total"}
    assert body["total"] == 4
    assert len(body["missions"]) == 2, "limit caps the rows"
    assert body["counts"]["executing"] == 1 and body["counts"]["blocked"] == 1
    assert body["counts"]["completed"] == 1 and body["counts"]["paused"] == 1
    assert body["active"] == 3, "executing, blocked and paused are open; completed is not"
    slim_keys = {"mission_id", "goal", "state", "progress_pct", "started_at", "finished_at", "blocker_reason", "resumable"}
    for row in body["missions"]:
        assert set(row) == slim_keys, row
        assert len(row["goal"]) <= 160
        assert len(row["blocker_reason"]) <= 160
        assert "subgoals" not in row and "evidence" not in row


def test_missions_summary_is_not_swallowed_by_the_mission_lookup(client):
    res = client.get("/missions/summary")
    assert res.status_code == 200
    assert "missions" in res.json()


def test_limit_is_clamped_to_a_sane_range(client, monkeypatch):
    from core.mission import mission_engine

    many = [{"mission_id": f"m{i}", "goal": f"goal {i}", "state": "completed"} for i in range(60)]
    monkeypatch.setattr(mission_engine, "list_missions", lambda: [_FakeReport(r) for r in many])
    assert len(client.get("/missions/summary?limit=999").json()["missions"]) == 40
    assert len(client.get("/missions/summary?limit=0").json()["missions"]) == 1


# --------------------------------------------------- pages, assets, gating
def test_browse_page_and_assets_are_served(client):
    page = client.get("/browse")
    assert page.status_code == 200
    assert "/static/browse.js" in page.text and "/static/browse.css" in page.text
    for asset, kind in (("/static/browse.js", "javascript"), ("/static/browse.css", "text/css"), ("/static/room-live.js", "javascript")):
        res = client.get(asset)
        assert res.status_code == 200, asset
        assert kind in res.headers.get("content-type", ""), asset


def test_the_room_references_the_rail_and_its_script(client):
    res = client.get("/companion")
    assert res.status_code == 200
    assert 'id="liveRail"' in res.text
    assert "/static/room-live.js" in res.text
    assert 'src="/browse?embed=1"' in res.text


def test_browser_routes_refuse_a_closed_page_without_launching_anything(client):
    status = client.get("/browser/status")
    assert status.status_code == 200
    body = status.json()
    assert body["open"] is False and "available" in body and "viewport" in body

    frame = client.get("/browser/frame")
    assert frame.status_code == 204, "no page open -> no frame bytes"

    bad = client.post("/browser/open", json={"url": "file:///C:/Windows/win.ini"})
    assert bad.status_code == 400
    assert "only http and https" in bad.json()["error"]
    empty = client.post("/browser/open", json={})
    assert empty.status_code == 400

    unknown = client.post("/browser/action", json={"action": "eval"})
    assert unknown.status_code == 400
    closed = client.post("/browser/action", json={"action": "click", "x": 0.5, "y": 0.5})
    assert closed.status_code == 409, closed.text
    assert "No page is open" in closed.json()["error"]

    done = client.post("/browser/close")
    assert done.status_code == 200 and done.json()["success"] is True


def test_browser_routes_need_the_header_token_on_the_network(home, no_token, monkeypatch):
    from gateway.gateway import app

    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", TOKEN)
    remote = TestClient(app, client=LAN)
    assert remote.get("/browser/status").status_code == 401
    assert remote.get("/browser/status?token=" + TOKEN).status_code == 401, "query tokens never unlock ordinary routes"
    ok = remote.get("/browser/status", headers={"X-Rover-Token": TOKEN})
    assert ok.status_code == 200
    assert remote.post("/browser/close", headers={"X-Rover-Token": TOKEN}).status_code == 200
    # With a token configured, even this machine must present it - loopback is not a bypass.
    assert TestClient(app, client=LOCAL).get("/browser/status").status_code == 401
    assert TestClient(app, client=LOCAL).get("/browser/frame?token=" + TOKEN).status_code == 401
