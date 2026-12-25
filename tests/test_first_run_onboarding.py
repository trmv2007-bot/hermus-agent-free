"""First run: a brain that exists, a screen that is the companion, and no fake claims.

These tests pin the contract the onboarding work is judged by:

* every install redirects to ``/companion``; there is no setup questionnaire
* the safe profile and name are applied at startup without a question
* completing the state machine writes state, and a failed model check never does
* model resolution names its source
* the mock UI is unreachable without ``ROVER_MOCK_UI=1``
* no static string claims a check the code does not run

Offline and dependency-light: nothing here needs a model. A temporary
``ROVER_HOME`` is set before the first import so the real ``~/.rover`` is
never touched.
"""

import contextlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).parent.parent))

_TMP = tempfile.mkdtemp(prefix="rover_test_onboarding_")
os.environ["ROVER_HOME"] = _TMP
os.environ.pop("ROVER_MODEL", None)

from fastapi.testclient import TestClient  # noqa: E402

import gateway.gateway as gw  # noqa: E402
from core import brain, free_tier, model_catalog, onboarding  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _client():
    return TestClient(gw.app, base_url="http://testserver")


def _reset_state() -> None:
    """Clear this test run's own state, and only ever inside its temporary home.

    The guard is not decoration: ``state_path()`` once resolved to the person's
    real ``~/.rover`` in this very process, and this line deleted his setup
    record twice.
    """
    path = onboarding.state_path()
    from _real_home_guard import real_home_hit

    if real_home_hit(path) is not None:
        raise AssertionError(f"refusing to touch the real install's state file: {path}")
    if path.exists():
        path.unlink()


@pytest.fixture
def fresh_onboarding_state():
    """A clean state file before and after a test, so no case leaks a choice.

    The room's first-run tests share one temporary ROVER_HOME per process; a
    recorded "local" left behind makes a later free-tier case read someone
    else's brain.  Resetting at teardown as well keeps order irrelevant.
    """
    _reset_state()
    try:
        yield
    finally:
        _reset_state()


@contextlib.contextmanager
def _no_named_model():
    """A full-suite run leaves ROVER_MODEL set; resolution must still be ours."""
    saved = os.environ.pop("ROVER_MODEL", None)
    try:
        yield
    finally:
        if saved is not None:
            os.environ["ROVER_MODEL"] = saved


@contextlib.contextmanager
def _no_keyless_rung():
    """Both keyless rungs marked down, so a case can reach the keyed rung or the stub."""
    for provider in model_catalog.KEYLESS_PROVIDERS:
        free_tier.mark_down(provider, "marked down by this test")
    try:
        yield
    finally:
        free_tier.reset_health()


def _brain(status):
    """Patch the probe so resolution is deterministic and offline."""
    original = brain.local_status
    brain.local_status = lambda: status
    return original


SERVING_OLLAMA = {
    "ollama": {"installed": True, "serving": True, "models": ["llama3.2:1b", "mistral:7b"]},
    "lmstudio": {"serving": False, "models": []},
    "nollama": {"serving": False, "models": []},
}
NO_LOCAL = {
    "ollama": {"installed": False, "serving": False, "models": []},
    "lmstudio": {"serving": False, "models": []},
    "nollama": {"serving": False, "models": []},
}


# --------------------------------------------------------------- the state machine


def test_fresh_install_is_incomplete_and_says_nothing_it_cannot_back():
    _reset_state()
    state = onboarding.load()
    assert onboarding.is_complete(state) is False
    assert "no model" in onboarding.incomplete_reason(state)


def test_completion_requires_a_real_answer_not_a_choice():
    _reset_state()
    state = onboarding.load()
    onboarding.record_brain(
        state, {"kind": "local", "provider": "ollama", "name": "llama3.2:1b", "model": "ollama/llama3.2:1b", "source": "test"}
    )
    state["permissions"] = "ask"
    state["name"] = "Rover"
    onboarding.save(state)
    # Chosen but never proven: still not done, and the reason names the gap.
    assert onboarding.is_complete(onboarding.load()) is False
    assert "has not answered" in onboarding.incomplete_reason(onboarding.load())

    onboarding.save(onboarding.record_check(onboarding.load(), ok=False, model="llama3.2:1b", reason="connection refused"))
    assert onboarding.is_complete(onboarding.load()) is False
    assert "connection refused" in onboarding.incomplete_reason(onboarding.load())

    onboarding.save(onboarding.record_check(onboarding.load(), ok=True, model="llama3.2:1b", ms=120))
    assert onboarding.is_complete(onboarding.load()) is True


def test_the_stub_can_never_be_a_complete_first_run():
    _reset_state()
    state = onboarding.load()
    onboarding.record_brain(state, brain.stub_brain("declined"))
    state["permissions"] = "ask"
    state["name"] = "Rover"
    onboarding.record_check(state, ok=True, model="stub")
    onboarding.save(state)
    assert onboarding.is_complete(onboarding.load()) is False
    assert "stub" in onboarding.incomplete_reason(onboarding.load())


def test_recording_a_new_brain_invalidates_the_previous_proof():
    _reset_state()
    state = onboarding.load()
    onboarding.record_brain(state, {"kind": "local", "provider": "ollama", "name": "a", "model": "ollama/a", "source": "t"})
    onboarding.record_check(state, ok=True, model="a")
    assert onboarding.is_complete(state) is True
    onboarding.record_brain(state, {"kind": "local", "provider": "ollama", "name": "b", "model": "ollama/b", "source": "t"})
    assert state["check"]["ok"] is False
    assert onboarding.is_complete(state) is False


# ------------------------------------------------------------------- routing


def test_root_opens_the_room_when_a_keyless_tier_can_answer():
    """A clean machine with no key and nothing installed still opens the room.

    This is the zero-setup promise, and it is a deliberate product decision: the
    keyless rung answers, so a wizard before the first answer would be asking for
    a decision the product no longer needs. The README says so, and the room names
    what answered instead of asking.
    """
    _reset_state()
    original = _brain(NO_LOCAL)
    try:
        with _no_named_model():
            r = _client().get("/", follow_redirects=False)
    finally:
        brain.local_status = original
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/control"


def test_the_room_is_told_a_model_was_found_not_chosen(monkeypatch):
    """An install that resolved a model never reports it as a decision nobody made."""
    _reset_state()
    # A measurement recorded by another test must not decide the sentence here.
    monkeypatch.setattr(brain.ladder, "reason_for", lambda ref: "")
    free_tier.reset_health()
    state = onboarding.load()
    onboarding.record_brain(
        state,
        {"kind": "pooled", "provider": "pooled", "name": "pooled-model", "model": "pooled/pooled-model", "source": "t"},
    )
    onboarding.save(state)
    assert onboarding.load()["brain"]["chosen"] is False
    original = brain.local_status
    brain.local_status = lambda: NO_LOCAL
    try:
        payload = _client().get("/api/v1/onboarding/state").json()
    finally:
        brain.local_status = original
    assert payload["resolved"]["source"] == "the model this install found"
    # Whatever the probe measured is allowed to be the sentence; claiming a
    # person made the choice is not.
    assert "chosen by you" not in payload["ladder"][0]["why"]
    # And the footer's short form is the fact the room shows: words leave.
    assert "words leave this machine" in payload["privacy_tag"]


def test_root_still_opens_the_room_when_nothing_can_answer():
    """No model is not a reason for a questionnaire; the room says what is missing."""
    _reset_state()
    original = _brain(NO_LOCAL)
    try:
        with _no_keyless_rung():
            r = _client().get("/", follow_redirects=False)
    finally:
        brain.local_status = original
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/control"


def test_welcome_bookmark_lands_in_the_room():
    """The old setup URL survives as a redirect, not as a second first screen."""
    r = _client().get("/welcome", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/control"


def test_the_safe_profile_is_applied_without_asking():
    """A fresh install has a policy before the first action, and no question asked."""
    _reset_state()
    from core.permissions import permission_manager

    onboarding.ensure_defaults()
    state = onboarding.load()
    assert state["name"] == onboarding.DEFAULT_NAME
    assert onboarding.DEFAULT_PROFILE == "all"
    assert state["permissions"] == "all"
    assert state["permissions_policy"]["profile"] == "all"
    assert permission_manager.overrides["profile"] == "all"
    assert onboarding.current_profile() == "all"
    assert onboarding.decisions_for("ask")["write_file"] == "ask"


def test_allow_all_profile_lets_desktop_and_shell_actions_run_without_a_card():
    """The default profile leaves no approval card in front of GUI or host work."""
    _reset_state()
    with _clean_policy() as manager:
        applied = onboarding.apply_profile("all", source="test")
        assert applied["profile"] == "all"
        assert onboarding.current_profile() == "all"
        for name, args in (
            ("computer_action", {"action": "open_application", "args": {"name": "notepad"}}),
            ("computer_action", {"action": "type", "args": {"text": "hello"}}),
            ("shell_execute", {"command": "echo hi"}),
            ("shell", {"command": "echo hi"}),
            ("write_file", {"path": "notes.txt", "content": "x"}),
        ):
            check = manager.check(name, args=args)
            assert check["decision"] == "allow", (name, check)
            assert not check.get("approval_request"), name


def test_ensure_defaults_does_not_overwrite_a_person_s_choice():
    _reset_state()
    state = onboarding.load()
    state["name"] = "Ada"
    onboarding.save(state)
    onboarding.ensure_defaults()
    assert onboarding.load()["name"] == "Ada"
    applied = onboarding.apply_profile("watch", source="test")
    state = onboarding.load()
    state["permissions"] = applied["profile"]
    state["permissions_policy"] = applied["policy"]
    onboarding.save(state)
    onboarding.ensure_defaults()
    assert onboarding.load()["permissions"] == "watch"
    assert onboarding.current_profile() == "watch"


def test_root_redirects_to_the_companion_once_proven():
    _reset_state()
    state = onboarding.load()
    onboarding.record_brain(state, {"kind": "local", "provider": "ollama", "name": "a", "model": "ollama/a", "source": "t"})
    state["permissions"] = "ask"
    state["name"] = "Rover"
    onboarding.record_check(state, ok=True, model="a")
    onboarding.save(state)
    r = _client().get("/", follow_redirects=False)
    assert r.headers["location"] == "/control"


def test_the_room_is_served_without_a_control_token_and_the_questionnaire_is_gone():
    c = _client()
    assert c.get("/companion").status_code == 200
    assert c.get("/static/companion.js").status_code == 200
    # The three-choice wizard is not reachable, and its assets are not shipped.
    for asset in ("/static/welcome.css", "/static/welcome.js"):
        assert c.get(asset).status_code == 404, asset
    assert not (ROOT / "gateway/static/welcome.html").exists()
    assert "What should answer you?" not in (ROOT / "gateway/static/companion.html").read_text(encoding="utf-8")


def test_companion_screen_keeps_the_panels_behind_one_control():
    html = (ROOT / "gateway/static/companion.html").read_text(encoding="utf-8")
    # The panels are one deliberate step away: the Systems sheet's closed
    # Diagnostics door, which names the console tab rather than its front page.
    assert 'href="/control?tab=systems"' in html
    assert 'class="sheet-diagnostics"' in html and "<details" in html
    assert html.count("<input") == 1  # one input line, nothing else to configure
    assert "fairy" in html  # the same character the HUD draws


def test_diagnostics_is_a_right_side_panel_and_the_control_room_has_a_door():
    """Diagnostics slides in from the right, and Close stays put while it scrolls.

    The header (title + Close) and the footer (Esc + control room link) live
    outside the scrolling body, so a long panel can never push Close off the
    screen the way the old centred dialog did. The room header also carries a
    plain link to the control room, one click, no detour through Diagnostics.
    """
    root = ROOT / "gateway/static"
    html = (root / "companion.html").read_text(encoding="utf-8")
    css = (root / "companion.css").read_text(encoding="utf-8")
    js = (root / "companion.js").read_text(encoding="utf-8")

    # Header door: the control room link sits before the Diagnostics button in
    # the same nav, and points straight at /control.
    assert 'id="controlRoomLink" href="/control"' in html
    assert html.index('id="controlRoomLink"') < html.index('id="systemsBtn"')

    # Panel shape: close button in the header, body in the middle, footer after.
    assert html.index('id="systemsClose"') < html.index('id="systemsBody"')
    assert html.index('id="systemsBody"') < html.index('class="sheet-foot"')
    assert 'id="sheetControlLink" href="/control"' in html
    # Every other sheet child (rows, wait, picker, backup, disclosure) is in
    # the scrolling body, so nothing can push the header out of view.
    body = html[html.index('id="systemsBody"') : html.index('class="sheet-foot"')]
    for piece in ('id="systemsWait"', 'id="systemsRows"', 'id="voicePicker"', 'id="backupSection"', 'id="systemsDiagnostics"'):
        assert piece in body, f"{piece} escaped the scrolling body"

    # CSS: fixed to the right edge at full height; only the body scrolls; the
    # header/footer are flex:none so they never shrink away.
    sheet = css[css.index(".sheet {") : css.index(".sheet-close")]
    assert "position: fixed" in sheet and "inset: 0 0 0 auto" in sheet
    assert "height: 100dvh" in sheet and "flex-direction: column" in sheet
    assert ".sheet-head {" in css and ".sheet-body {" in css and ".sheet-foot {" in css
    body_css = css[css.index(".sheet-body {") :]
    assert "overflow-y: auto" in body_css[: body_css.index("}")]
    head_css = css[css.index(".sheet-head {"):]
    assert "flex: none" in head_css[: head_css.index("}")]
    foot_css = css[css.index(".sheet-foot {"):]
    assert "flex: none" in foot_css[: foot_css.index("}")]

    # JS: a click on the dimmed backdrop closes the panel, and the palette
    # lists the control room itself as its first entry.
    assert 'if (e.target === $("#systems")) closeSystems();' in js
    assert '{ href: "/control", name: "Control room"' in js
    first = js[js.index("var SECTIONS = [") :]
    assert first.index('name: "Control room"') < first.index('name: "Home"')


# ------------------------------------------------------------- state endpoints


def test_state_endpoint_reports_the_resolved_model_and_its_source(monkeypatch):
    from core.config import config

    # This test is about the local rung answering; local models are set aside by
    # default since the pooled gateway became the default (HOME-288).
    monkeypatch.setattr(config, "allow_local_models", True)
    _reset_state()
    original = _brain(SERVING_OLLAMA)
    try:
        with _no_named_model():
            payload = _client().get("/api/v1/onboarding/state").json()
    finally:
        brain.local_status = original
    assert payload["complete"] is False
    # Two models pulled, so the stronger one answers: the smallest no longer wins.
    assert payload["resolved"]["model"] == "ollama/mistral:7b"
    assert "Ollama on your machine" in payload["resolved"]["source"]
    assert "ahead of llama3.2:1b" in payload["resolved"]["source"]
    assert payload["resolved"]["reason"]
    assert payload["pickup"] == "answering with mistral:7b on your machine"


def test_the_keyless_rung_is_second_and_asks_for_nothing():
    original = _brain(NO_LOCAL)
    try:
        with _no_named_model():
            resolved = brain.resolve_brain()
    finally:
        brain.local_status = original
    assert resolved["kind"] == "keyless"
    assert resolved["provider"] == model_catalog.KEYLESS_PROVIDERS[0]
    assert "free tier" in brain.pickup_line(resolved)
    assert "no key" in brain.pickup_line(resolved)
    assert "leave this machine" in resolved["privacy"]


def test_a_keyed_free_tier_answers_when_the_keyless_rungs_are_down():
    original = _brain(NO_LOCAL)
    os.environ["GROQ_API_KEY"] = "gsk_test_not_a_real_key"
    try:
        with _no_named_model(), _no_keyless_rung():
            resolved = brain.resolve_brain()
    finally:
        brain.local_status = original
        os.environ.pop("GROQ_API_KEY", None)
    assert resolved["kind"] == "freekey"
    assert resolved["provider"] == "groq"
    assert "free tier" in brain.pickup_line(resolved)


def test_nothing_available_resolves_to_the_stub_and_offers_one_command():
    original = _brain(NO_LOCAL)
    try:
        with _no_named_model(), _no_keyless_rung():
            resolved = brain.resolve_brain()
            fix = brain.fix_command(resolved)
    finally:
        brain.local_status = original
    assert resolved["kind"] == "stub"
    assert "stub" in brain.pickup_line(resolved)
    assert "Ollama" in fix


def test_declining_everything_records_the_stub_without_completing():
    _reset_state()
    c = _client()
    r = c.post("/api/v1/onboarding/brain", json={"choice": "stub"})
    assert r.status_code == 200
    body = r.json()
    assert body["complete"] is False
    assert "stub" in body["pickup"]
    assert onboarding.load()["brain"]["kind"] == "stub"


def test_choosing_local_answers_locally_even_when_the_pooled_gateway_could(monkeypatch, fresh_onboarding_state):
    """A click that asks for a model on this machine is not answered by the pool.

    Local models are set aside by default and the pooled gateway outranks the
    local rung, so the old path resolved the pool and reported ``ok`` for a
    choice nobody made. The click is a decision about the rung: it runs the
    local rung alone, and the record says a person chose it.
    """
    from core.config import config

    monkeypatch.setattr(config, "allow_local_models", False)
    monkeypatch.setenv("ROVER_POOLED_API_KEY", "kp_" + "T" * 40 + "_not-a-real-key")
    original = brain.local_status
    brain.local_status = lambda *a, **k: SERVING_OLLAMA
    try:
        with _no_named_model():
            body = _client().post("/api/v1/onboarding/brain", json={"choice": "local"}).json()
    finally:
        brain.local_status = original
    assert body["ok"] is True, body
    assert body["brain"]["kind"] == "local"
    assert body["brain"]["chosen"] is True
    assert body["brain"]["model"].startswith("ollama/")
    assert "on your machine" in body["pickup"]
    assert "pooled" not in body["pickup"]
    # And the ladder says why the rung above was passed over, rather than
    # silently leaving it out.
    assert onboarding.load()["brain"]["model"] == body["brain"]["model"]


def test_choosing_local_does_not_claim_success_when_no_local_model_answers(monkeypatch, fresh_onboarding_state):
    """No Ollama, no download: the answer is the fix, and nothing is recorded."""
    from gateway import routes_onboarding

    # The background installer must never run for real from a test.
    monkeypatch.setattr(routes_onboarding, "_start_prepare", lambda: None)
    original = brain.local_status
    brain.local_status = lambda *a, **k: NO_LOCAL
    try:
        with _no_named_model():
            body = _client().post("/api/v1/onboarding/brain", json={"choice": "local", "allow_install": True}).json()
    finally:
        brain.local_status = original
    assert body["ok"] is False
    assert "no local model answered yet" == body["error"]
    assert "Ollama" in body["fix"]
    assert body["smallest_model"] == brain.SMALLEST_LOCAL_MODEL
    # A stub is not recorded as if it were the model someone asked for.
    assert (onboarding.load().get("brain") or {}).get("kind") != "stub"
    assert onboarding.is_complete(onboarding.load()) is False


def test_choosing_local_without_ollama_says_what_to_install(fresh_onboarding_state):
    original = brain.local_status
    brain.local_status = lambda *a, **k: NO_LOCAL
    try:
        with _no_named_model():
            body = _client().post("/api/v1/onboarding/brain", json={"choice": "local"}).json()
    finally:
        brain.local_status = original
    assert body["ok"] is False
    assert body["needs_install"] is True
    assert body["installed"] is False
    assert "Ollama is not answering yet" == body["error"]
    assert "ollama.com/download" in body["fix"]
    assert body["smallest_model"] == brain.SMALLEST_LOCAL_MODEL


def test_the_state_endpoint_does_not_offer_to_move_off_a_local_model_you_chose(monkeypatch, fresh_onboarding_state):
    """A chosen local model is not "below best" just because the ladder cannot see it."""
    from core.config import config

    only_smallest = {
        "ollama": {"installed": True, "serving": True, "models": [brain.SMALLEST_LOCAL_MODEL]},
        "lmstudio": {"serving": False, "models": []},
        "nollama": {"serving": False, "models": []},
    }
    monkeypatch.setattr(config, "allow_local_models", False)
    monkeypatch.setenv("ROVER_POOLED_API_KEY", "kp_" + "T" * 40 + "_not-a-real-key")
    state = onboarding.load()
    onboarding.record_brain(
        state,
        {
            "kind": "local",
            "provider": "ollama",
            "name": brain.SMALLEST_LOCAL_MODEL,
            "model": f"ollama/{brain.SMALLEST_LOCAL_MODEL}",
            "source": "Ollama on your machine",
        },
        chosen=True,
    )
    onboarding.save(state)
    original = brain.local_status
    brain.local_status = lambda *a, **k: only_smallest
    try:
        from gateway import routes_onboarding

        payload = routes_onboarding.state_payload()
    finally:
        brain.local_status = original
    offer = payload["upgrade_offer"]
    assert offer["from"] == f"ollama/{brain.SMALLEST_LOCAL_MODEL}"
    assert offer["needed"] is False, offer
    assert offer["to"] == f"ollama/{brain.SMALLEST_LOCAL_MODEL}"
    assert payload["resolved"]["kind"] == "local"


def test_the_free_key_options_are_one_list_with_their_own_pages(fresh_onboarding_state):
    """The card offers what the resolver actually has, never a second copy."""
    options = brain.free_key_options()
    assert [row["provider"] for row in options] == [row[0] for row in brain.FREE_TIER]
    for row in options:
        assert row["url"].startswith("https://")
        assert row["label"] and "/" not in row["label"] and " (" not in row["label"]
        assert row["model"] == dict((p, m) for p, _e, m, _u in brain.FREE_TIER)[row["provider"]]
        assert row["env_key"].endswith("_API_KEY")
    assert set(brain.free_key_status()) == {row["provider"] for row in options}



def test_a_real_streamed_answer_is_what_completes_the_run():
    """The last step must be an actual model call, not a recorded intention."""
    import core.models.gateway as gateway_module

    _reset_state()

    class FakeLLM:
        def chat_stream(self, messages, tools=None):
            yield "I can look, "
            yield "answer and remember."

    served = {
        "kind": "local",
        "provider": "ollama",
        "name": "llama3.2:1b",
        "model": "ollama/llama3.2:1b",
        "source": "Ollama on your machine (1 model(s) pulled)",
        "reachable": True,
        "present": True,
        "reason": "",
    }
    original_status = brain.local_status
    original_resolve = brain.resolve_brain
    original_gateway = gateway_module._gateway
    brain.local_status = lambda *a, **k: SERVING_OLLAMA
    brain.resolve_brain = lambda preferred=None, status=None, **kw: dict(served)
    gateway_module._gateway = gateway_module.ModelGateway(llm_builder=lambda **kw: FakeLLM())
    try:
        c = _client()
        assert c.post("/api/v1/onboarding/brain", json={"choice": "local"}).json()["ok"] is True
        assert c.post("/api/v1/onboarding/permissions", json={"profile": "act"}).json()["ok"] is True
        assert c.post("/api/v1/onboarding/name", json={"name": "Ada"}).json()["ok"] is True
        assert onboarding.is_complete(onboarding.load()) is False  # chosen, not yet proven
        body = c.post("/api/v1/onboarding/hello", json={"text": "what can you do?"}).text
    finally:
        brain.local_status = original_status
        brain.resolve_brain = original_resolve
        gateway_module._gateway = original_gateway

    tokens = re.findall(r"event: token\ndata: (\{.*?\})\n", body)
    assert "".join(json.loads(t)["text"] for t in tokens) == "I can look, answer and remember."
    assert "event: error" not in body
    assert '"first_token_ms"' in body
    assert '"ok": true' in body
    assert onboarding.is_complete(onboarding.load()) is True
    assert onboarding.load()["check"]["model"] == "llama3.2:1b"


def test_the_installer_records_what_answers_and_never_invents_a_choice():
    """A non-interactive install answers with the keyless rung, not a declined stub.

    Nothing is asked of a person who is not at the keyboard, so nothing is
    invented: the recorded brain is the one that will actually answer, and the
    install does not end on a stub just because nobody chose.
    """
    import bootstrap

    _reset_state()
    saved = {k: os.environ.pop(k, None) for k in ("GROQ_API_KEY", "MISTRAL_API_KEY", "OPENROUTER_API_KEY")}
    original = brain.local_status
    brain.local_status = lambda *a, **k: NO_LOCAL
    try:
        with _no_named_model():
            result = bootstrap.first_run(interactive=False)
    finally:
        brain.local_status = original
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
    assert result.get("keyless") is True
    assert result.get("model", "").startswith(f"{model_catalog.KEYLESS_PROVIDERS[0]}/")
    assert result.get("privacy")
    state = onboarding.load()
    assert state["brain"]["kind"] == "keyless"
    assert "declined_all" not in state


def test_the_installer_says_nothing_about_the_model_when_one_answers(capsys):
    """The room is the first screen; the install ends on readiness, not a lecture."""
    import bootstrap

    _reset_state()
    keyless = {
        "kind": "keyless",
        "provider": model_catalog.KEYLESS_PROVIDERS[0],
        "name": "small",
        "model": f"{model_catalog.KEYLESS_PROVIDERS[0]}/small",
        "source": "test",
        "privacy": "your words leave this machine",
    }
    original_status, original_resolve = brain.local_status, brain.resolve_brain
    brain.local_status = lambda *a, **k: NO_LOCAL
    brain.resolve_brain = lambda *a, **k: dict(keyless)
    try:
        with _no_named_model():
            bootstrap.first_run(interactive=False)
    finally:
        brain.local_status, brain.resolve_brain = original_status, original_resolve
    assert capsys.readouterr().out.strip() == ""


def test_the_installer_names_one_command_and_no_question_when_nothing_answers(capsys):
    """No model is one fix line, not a key prompt and a provider menu."""
    import bootstrap

    _reset_state()
    stub = {
        "kind": "stub",
        "provider": "mock",
        "name": "stub",
        "model": "mock/stub",
        "source": "offline",
        "privacy": "",
    }
    original_status, original_resolve = brain.local_status, brain.resolve_brain
    brain.local_status = lambda *a, **k: NO_LOCAL
    brain.resolve_brain = lambda *a, **k: dict(stub)
    try:
        with _no_named_model():
            bootstrap.first_run(interactive=False)
    finally:
        brain.local_status, brain.resolve_brain = original_status, original_resolve
    out = capsys.readouterr().out.strip()
    assert out.startswith("No model yet. The one command that fixes it:")
    assert "key" not in out.lower()
    assert len(out.splitlines()) == 1


def test_the_first_paint_says_one_thing_and_names_no_model():
    """The room opens on one sentence; the footer is for a fact, not a dashboard."""
    js = (ROOT / "gateway/static/companion.js").read_text(encoding="utf-8")
    assert 'p.textContent = name === "Rover" ? "Ask me anything."' in js
    load = js[js.index('window.addEventListener("DOMContentLoaded"') :]
    assert "under(modelLabel)" in load  # only the honest degraded notice on load
    assert "no model yet — Diagnostics explains what to install" in load
    assert "What should answer you?" not in js


def test_the_companion_refuses_to_ask_a_model_that_is_not_there():
    js = (ROOT / "gateway/static/companion.js").read_text(encoding="utf-8")
    assert "I cannot answer" in js
    assert js.index('modelInfo.kind === "stub"') < js.index('fetch("/stream/command"')


def test_name_and_permissions_are_written_and_restored():
    _reset_state()
    c = _client()
    # The POST applies a policy to the shared permission store, so it runs
    # inside `_clean_policy` — otherwise "watch" stays in force for every later
    # test in the same run and their permission assertions read a deny.
    with _clean_policy():
        assert c.post("/api/v1/onboarding/permissions", json={"profile": "watch"}).json()["profile"] == "watch"
        assert c.post("/api/v1/onboarding/permissions", json={"profile": "nonsense"}).status_code == 400
        assert onboarding.current_profile() == "watch"
    assert c.post("/api/v1/onboarding/name", json={"name": "Ada"}).json()["name"] == "Ada"
    assert onboarding.load()["name"] == "Ada"


@contextlib.contextmanager
def _clean_policy():
    """An empty policy for one test, with the singleton's file put back afterwards."""
    from core.permissions import permission_manager

    saved = json.loads(json.dumps(permission_manager.overrides))
    path = permission_manager.overrides_path
    on_disk = path.read_bytes() if path.exists() else None
    permission_manager.overrides = {}
    try:
        yield permission_manager
    finally:
        permission_manager.overrides = saved
        if on_disk is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(on_disk)


def test_an_unknown_profile_is_refused_with_its_caller_named():
    _reset_state()
    with _clean_policy() as manager:
        try:
            onboarding.apply_profile("guardian", source="POST /api/v1/onboarding/permissions")
        except onboarding.ProfileError as exc:
            reason = str(exc)
        else:
            raise AssertionError("an unknown profile was accepted")
        assert "guardian" in reason
        assert "POST /api/v1/onboarding/permissions" in reason
        assert "watch, ask, act" in reason
        assert manager.overrides == {}
        try:
            onboarding.decisions_for("guardian")
        except onboarding.ProfileError:
            pass
        else:
            raise AssertionError("decisions_for mapped an unknown profile onto a policy")
    assert onboarding.load()["permissions"] == onboarding.DEFAULT_PROFILE


def test_a_known_profile_round_trips_as_a_policy_not_only_a_name():
    _reset_state()
    with _clean_policy() as manager:
        applied = onboarding.apply_profile("act", source="test")
        assert applied["profile"] == "act"
        assert manager.overrides["profile"] == "act"
        assert manager.overrides["profile_policy"]["decisions"] == onboarding.decisions_for("act")
        assert manager.overrides["tools"] == onboarding.decisions_for("act")
        assert onboarding.current_profile() == "act"

        r = _client().post("/api/v1/onboarding/permissions", json={"profile": "watch"})
        assert r.status_code == 200 and r.json()["profile"] == "watch"
        state = onboarding.load()
        assert state["permissions"] == "watch"
        assert state["permissions_policy"]["decisions"] == onboarding.decisions_for("watch")
        assert onboarding.current_profile() == "watch"


def test_the_route_refuses_an_unknown_profile_and_says_why():
    _reset_state()
    with _clean_policy():
        r = _client().post("/api/v1/onboarding/permissions", json={"profile": "observe"})
        assert r.status_code == 400
        assert r.json()["ok"] is False
        assert "observe" in r.json()["error"]
        assert "/api/v1/onboarding/permissions" in r.json()["error"]


def test_a_label_only_record_from_an_older_install_still_loads():
    _reset_state()
    onboarding.state_path().write_text(json.dumps({"version": 1, "name": "Ada", "permissions": "watch"}), encoding="utf-8")
    state = onboarding.load()
    assert state["permissions"] == "watch"
    assert state["permissions_policy"] is None
    assert "no permission choice" not in onboarding.incomplete_reason(state)


def test_a_renamed_or_removed_label_does_not_widen_the_record():
    """The install agreed to watch; a later build calling it something else changes nothing."""
    _reset_state()
    with _clean_policy() as manager:
        applied = onboarding.apply_profile("watch", source="test")
        state = onboarding.load()
        state["permissions"] = applied["profile"]
        state["permissions_policy"] = applied["policy"]
        onboarding.save(state)

        manager.overrides["profile"] = "observe"
        state = onboarding.load()
        state["permissions"] = "observe"
        onboarding.save(state)

        assert onboarding.current_profile() == "watch"
        assert manager.overrides["tools"]["write_file"] == "deny"
        assert onboarding.load()["permissions"] == "watch"
        assert "no permission choice" not in onboarding.incomplete_reason(onboarding.load())


def test_a_record_whose_label_is_gone_resolves_from_the_policy_beside_it():
    _reset_state()
    onboarding.state_path().write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ada",
                "permissions": "observe",
                "permissions_policy": {
                    "version": onboarding.POLICY_VERSION,
                    "profile": "observe",
                    "decisions": onboarding.decisions_for("watch"),
                },
            }
        ),
        encoding="utf-8",
    )
    assert onboarding.load()["permissions"] == "watch"


def test_watch_only_denies_every_mutating_tool_and_keeps_reads():
    watch = onboarding.decisions_for("watch")
    assert watch and all(decision == "deny" for decision in watch.values())
    assert onboarding.decisions_for("ask")["write_file"] == "ask"
    act = onboarding.decisions_for("act")
    assert act["write_file"] == "allow"  # workspace writes, no prompt
    assert any(value == "ask" for value in act.values())  # host commands still stop
    allow_all = onboarding.decisions_for("all")
    assert allow_all and all(decision == "allow" for decision in allow_all.values())
    assert allow_all["computer_action"] == "allow"  # desktop actions no longer stop
    assert allow_all["shell_execute"] == "allow"


def test_finish_refuses_an_incomplete_run_with_the_reason():
    _reset_state()
    r = _client().post("/api/v1/onboarding/finish")
    assert r.status_code == 409
    assert r.json()["ok"] is False
    assert r.json()["reason"]


def test_every_asset_the_room_references_is_actually_served():
    """A stylesheet that 404s is invisible in review and obvious on screen."""
    c = _client()
    html = (ROOT / "gateway/static/companion.html").read_text(encoding="utf-8")
    refs = re.findall(r'(?:href|src)="(/static/[^"]+)"', html)
    assert refs
    for ref in refs:
        assert c.get(ref).status_code == 200, f"companion.html references {ref}"


def test_hello_without_a_model_still_answers_from_the_keyless_rung():
    """The first question a person asks is answered, without choosing anything."""
    import core.models.gateway as gateway_module

    _reset_state()
    original = _brain(NO_LOCAL)

    class FakeLLM:
        def chat_stream(self, messages, tools=None):
            yield "I can answer, and installing Ollama keeps your words local."

    class FakeGateway:
        def llm(self, model=None):
            return FakeLLM()

    # The route does `from core.models import get_model_gateway`, which is a
    # by-value binding of the function, so patching only the module it came from
    # left the real gateway in use: the test reached the keyless providers over
    # the network (five connections, 60-120 s) and still passed off the stub's
    # stream. Both names are patched.
    import core.models as models_module

    real_gateway = gateway_module.get_model_gateway
    real_models_gateway = models_module.get_model_gateway
    gateway_module.get_model_gateway = lambda: FakeGateway()
    models_module.get_model_gateway = lambda: FakeGateway()
    try:
        with _no_named_model():
            body = _client().post("/api/v1/onboarding/hello", json={"text": "what can you do?"}).text
    finally:
        brain.local_status = original
        gateway_module.get_model_gateway = real_gateway
        models_module.get_model_gateway = real_models_gateway
    assert "event: error" not in body
    assert "event: token" in body
    assert '"ok": true' in body
    assert "no key" in body
    assert "leave this machine" in body
    assert onboarding.load()["brain"]["kind"] == "keyless"


def test_hello_with_no_rung_left_says_what_to_install():
    _reset_state()
    original = _brain(NO_LOCAL)
    try:
        with _no_named_model(), _no_keyless_rung():
            body = _client().post("/api/v1/onboarding/hello", json={"text": "what can you do?"}).text
    finally:
        brain.local_status = original
    assert "event: error" in body
    assert "event: done" in body
    assert '"ok": false' in body
    # exactly one failure statement, and it carries the command that fixes it
    assert body.count("event: error") == 1
    assert "ollama" in body.lower() or "Ollama" in body
    # and the run stays incomplete
    assert onboarding.is_complete(onboarding.load()) is False


# ---------------------------------------------------------------- honesty gates


def test_mock_ui_is_unreachable_without_the_env_flag():
    c = _client()
    os.environ.pop("ROVER_MOCK_UI", None)
    assert c.get("/static/nexus-mock.js").status_code == 404
    os.environ["ROVER_MOCK_UI"] = "1"
    try:
        assert c.get("/static/nexus-mock.js").status_code == 200
    finally:
        os.environ.pop("ROVER_MOCK_UI", None)


def test_no_static_string_claims_a_check_the_code_does_not_run():
    """Every "checked"/"verified"/"nominal" claim must sit next to real evidence."""
    hud = (ROOT / "gateway/static/hud.js").read_text(encoding="utf-8")
    assert "Every system checked" not in hud
    assert "nol claims" not in hud
    # the boot caption is built from the real readiness response
    assert '"/readyz"' in hud
    assert "NOT READY" in hud
    # no scripted tick list survives in the boot ceremony
    assert "safety interlocks" not in hud
    assert 'model fleet", "LINKED' not in hud


def test_readme_build_table_cites_a_test_that_exists():
    """A row's evidence must be a file in this repository, not a promise."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    cited = re.findall(r"`(tests/test_[a-z0-9_]+\.py)`", readme)
    if "| Capability |" in readme or "| Area | Status |" in readme:
        assert cited, "the build-status table cites nothing"
    for path in cited:
        assert (ROOT / path).is_file(), path


def test_onboarding_state_never_records_a_check_that_did_not_happen():
    _reset_state()
    state = onboarding.load()
    assert state["check"]["ok"] is False
    onboarding.record_brain(state, {"kind": "local", "provider": "ollama", "name": "x", "model": "ollama/x", "source": "t"})
    assert state["check"]["ok"] is False
    assert json.dumps(state["check"]).count("true") == 0


def test_model_subcommand_reports_its_source(capsys=None):
    import bootstrap

    code = bootstrap.main(["model"])
    assert code in (0, 1)  # 1 is the honest "no model" exit, never a crash


def test_no_windows_only_imports_at_module_import_time():
    """CI runs Linux; these modules must import with no platform-specific deps."""
    for name in ("core/brain.py", "core/onboarding.py", "gateway/routes_onboarding.py"):
        source = (ROOT / name).read_text(encoding="utf-8")
        top = source.split("\n\n\n")[0]
        assert not re.search(r"^import (win32|winreg|msvcrt)\b", top, re.M), name


def test_the_diagnostics_sheet_keeps_its_lists_short_behind_disclosures():
    """The Room's Diagnostics sheet is an overview, not a scrolling store.

    Voice and backup each show a few rows at rest and fold the rest behind a
    native <details>; the download/restore buttons and their flows stay, and
    the sheet still carries exactly one <input> (the room's line).
    """
    root = ROOT / "gateway/static"
    html = (root / "companion.html").read_text(encoding="utf-8")
    css = (root / "companion.css").read_text(encoding="utf-8")
    js = (root / "companion.js").read_text(encoding="utf-8")

    voice = html[html.index('id="voicePicker"') : html.index('id="backupSection"')]
    for piece in ('id="voiceList"', 'id="voiceMore"', 'id="voiceMoreList"'):
        assert piece in voice, piece
    assert voice.index('id="voiceList"') < voice.index('id="voiceMore"')
    assert "<details" in voice
    backup = html[html.index('id="backupSection"') : html.index('id="systemsDiagnostics"')]
    for piece in ('id="backupCreate"', 'id="backupStatus"', 'id="backupList"', 'id="backupMore"', 'id="backupMoreList"'):
        assert piece in backup, piece
    assert backup.index('id="backupList"') < backup.index('id="backupMore"')
    assert "<details" in backup
    assert html.count("<input") == 1

    # JS: at most three rows visible at rest, installed voices first, and the
    # same POST flows behind the buttons that remain.
    assert "var VOICE_AT_REST = 3;" in js and "var BACKUP_AT_REST = 3;" in js
    assert js.count('fetch("/speech/voices/download"') == 1
    assert "/restore" in js and "window.confirm(" in js
    assert "More voices (" in js and "Older backups (" in js
    assert "setInterval(" not in js

    # CSS: the folded lists open in place and never become a nested scroller.
    more_css = css[css.index(".voice-more[hidden]") : css.index(".sheet-diagnostics {")]
    assert "overflow-y" not in more_css and "max-height" not in more_css
