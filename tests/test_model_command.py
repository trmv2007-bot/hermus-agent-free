"""Tests for the server-side `/model` command (core/models/model_command.py)."""

from __future__ import annotations

import pytest


CATALOG = {
    "probe": True,
    "count": 4,
    "providers": [
        {"provider": "gemini", "name": "Gemini", "model_count": 2},
        {"provider": "pooled", "name": "Pooled", "model_count": 2},
    ],
    "models": [
        {
            "ref": "pooled/pooled-deepseek",
            "id": "pooled-deepseek",
            "provider": "pooled",
            "provider_name": "Pooled",
            "source": "live",
            "reachable": True,
        },
        {
            "ref": "pooled/pooled-qwen",
            "id": "pooled-qwen",
            "provider": "pooled",
            "provider_name": "Pooled",
            "source": "live",
            "reachable": False,
        },
        {
            "ref": "gemini/models/gemini-2.5-flash",
            "id": "gemini-2.5-flash",
            "provider": "gemini",
            "provider_name": "Gemini",
            "source": "live",
            "reachable": True,
        },
        {
            "ref": "gemini/models/gemini-2.5-pro",
            "id": "gemini-2.5-pro",
            "provider": "gemini",
            "provider_name": "Gemini",
            "source": "live",
            "reachable": True,
        },
    ],
}


class _FakeGateway:
    """Uses the real preference store (isolated per test) against a fake catalog."""

    def __init__(self, catalog=None, fail_catalog=False, reject=False):
        self._catalog = catalog if catalog is not None else CATALOG
        self._fail = fail_catalog
        self._reject = reject
        self.catalog_calls: list[tuple[bool, bool]] = []
        self.select_calls: list[tuple[str, str]] = []

    def catalog(self, *, probe=False, refresh=False):
        self.catalog_calls.append((probe, refresh))
        if self._fail:
            raise RuntimeError("catalog unavailable")
        return self._catalog

    def selected_models(self):
        from core.models.model_preferences import model_preferences

        return model_preferences.snapshot()

    def select_preference(self, role, model, *, validate=True):
        self.select_calls.append((role, model))
        if self._reject:
            raise ValueError("model is not currently discoverable")
        from core.models.model_preferences import model_preferences

        result = model_preferences.set(role, model, validate=validate)
        return {**result, "catalog": self._catalog}


def _wire(monkeypatch, gateway=None):
    """Patch the canonical gateway + catalog + onboarding mirror for one test."""
    from core.models import model_catalog as catalog_mod
    from gateway import routes_onboarding

    fake = gateway if gateway is not None else _FakeGateway()
    monkeypatch.setattr("core.models.get_model_gateway", lambda: fake)
    monkeypatch.setattr(catalog_mod.model_catalog, "list", lambda **kwargs: fake._catalog)
    mirrors: list[str] = []
    monkeypatch.setattr(routes_onboarding, "mirror_default_selection", lambda model: mirrors.append(str(model)))
    monkeypatch.setattr(
        routes_onboarding,
        "effective_model_payload",
        lambda: {
            "configured": {"ref": "pooled/pooled-deepseek"},
            "answering": {"ref": "pooled/pooled-deepseek"},
        },
    )
    return fake, mirrors


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/model", ""),
        ("/model   ", ""),
        ("/model deepseek", "deepseek"),
        ("/model gemini/models/gemini-2.5-flash", "gemini/models/gemini-2.5-flash"),
        ("/MODEL auto", "auto"),
        ("/models", None),
        ("/modeling", None),
        ("hello /model", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_model_command(text, expected):
    from core.models.model_command import parse_model_command

    assert parse_model_command(text) == expected


def test_non_commands_return_none():
    from core.models.model_command import handle_model_command

    assert handle_model_command("hello") is None
    assert handle_model_command("/models") is None


def test_list_reports_count_providers_and_current_without_switching(monkeypatch):
    from core.models.model_command import handle_model_command

    gateway, mirrors = _wire(monkeypatch)
    result = handle_model_command("/model")
    assert result is not None
    assert result["ok"] is True and result["changed"] is False
    assert gateway.select_calls == []
    assert mirrors == []
    assert gateway.catalog_calls == [(True, True)]
    message = result["message"]
    assert message.startswith("4 models from 2 providers. Now answering: pooled/pooled-deepseek.")
    assert "Providers: gemini (2), pooled (2)." in message
    assert "/model <name> to switch" in message


def test_list_shows_auto_when_no_default_is_saved(monkeypatch):
    from core.models.model_command import handle_model_command
    from gateway import routes_onboarding

    _wire(monkeypatch)
    monkeypatch.setattr(
        routes_onboarding,
        "effective_model_payload",
        lambda: {"configured": {}, "answering": {"ref": "pooled/pooled-deepseek"}},
    )
    result = handle_model_command("/model list")
    assert "Now answering: Auto (pooled/pooled-deepseek)." in result["message"]


def test_switch_by_bare_id_saves_default_and_mirrors(monkeypatch):
    from core.models.model_command import handle_model_command
    from core.models.model_preferences import model_preferences

    gateway, mirrors = _wire(monkeypatch)
    result = handle_model_command("/model deepseek")
    assert result["ok"] is True and result["changed"] is True
    assert result["model"] == "pooled/pooled-deepseek"
    assert result["message"] == "Switched to pooled/pooled-deepseek. The next turn uses it."
    assert gateway.select_calls == [("default", "pooled/pooled-deepseek")]
    assert model_preferences.get("default") == "pooled/pooled-deepseek"
    assert mirrors == ["pooled/pooled-deepseek"]


def test_switch_by_exact_ref_and_by_prefix(monkeypatch):
    from core.models.model_command import handle_model_command
    from core.models.model_preferences import model_preferences

    _wire(monkeypatch)
    exact = handle_model_command("/model gemini/models/gemini-2.5-flash")
    assert exact["changed"] is True
    assert model_preferences.get("default") == "gemini/models/gemini-2.5-flash"
    prefixed = handle_model_command("/model pooled-deep")
    assert prefixed["changed"] is True
    assert model_preferences.get("default") == "pooled/pooled-deepseek"


def test_provider_listing_marks_offline_and_switches_nothing(monkeypatch):
    from core.models.model_command import handle_model_command

    gateway, _mirrors = _wire(monkeypatch)
    result = handle_model_command("/model pooled")
    assert result["ok"] is True and result["changed"] is False
    assert gateway.select_calls == []
    assert result["message"].startswith("pooled has 2 models:")
    assert "pooled/pooled-deepseek" in result["message"]
    assert "pooled/pooled-qwen (offline)" in result["message"]


def test_single_model_provider_switches_directly(monkeypatch):
    from core.models.model_command import handle_model_command

    solo = {
        "models": [
            {"ref": "solo/only-model", "id": "only-model", "provider": "solo", "provider_name": "Solo", "reachable": True}
        ]
    }
    gateway, _mirrors = _wire(monkeypatch, _FakeGateway(catalog=solo))
    result = handle_model_command("/model solo")
    assert result["changed"] is True
    assert gateway.select_calls == [("default", "solo/only-model")]


def test_provider_can_be_named_by_its_display_name(monkeypatch):
    from core.models.model_command import handle_model_command

    gateway, _mirrors = _wire(monkeypatch)
    result = handle_model_command("/model Gemini")
    assert result["changed"] is False
    assert result["message"].startswith("gemini has 2 models:")


def test_long_provider_listing_is_capped_with_a_more_line(monkeypatch):
    from core.models.model_command import handle_model_command

    big = {
        "models": [
            {"ref": f"big/model-{i:02d}", "id": f"model-{i:02d}", "provider": "big", "provider_name": "Big", "reachable": True}
            for i in range(25)
        ]
    }
    _wire(monkeypatch, _FakeGateway(catalog=big))
    result = handle_model_command("/model big")
    assert result["message"].startswith("big has 25 models:")
    assert "big/model-19" in result["message"]
    assert "big/model-20" not in result["message"]
    assert "...and 5 more - type a more specific name." in result["message"]


def test_ambiguous_and_unknown_list_choices_and_switch_nothing(monkeypatch):
    from core.models.model_command import handle_model_command

    gateway, _mirrors = _wire(monkeypatch)
    ambiguous = handle_model_command("/model gemini-2.5")
    assert ambiguous["ok"] is True and ambiguous["changed"] is False
    assert 'Several models match "gemini-2.5". Pick one with the full name:' in ambiguous["message"]
    assert "gemini/models/gemini-2.5-flash" in ambiguous["message"]
    assert "gemini/models/gemini-2.5-pro" in ambiguous["message"]

    unknown = handle_model_command("/model claude")
    assert unknown["ok"] is False and unknown["changed"] is False
    assert unknown["message"] == 'No available model matches "claude". Type /model to see what is available.'
    assert gateway.select_calls == []


def test_auto_and_reset_clear_the_default(monkeypatch):
    from core.models.model_command import handle_model_command
    from core.models.model_preferences import model_preferences

    gateway, mirrors = _wire(monkeypatch)
    assert handle_model_command("/model deepseek")["changed"] is True
    assert model_preferences.get("default") == "pooled/pooled-deepseek"
    result = handle_model_command("/model auto")
    assert result["ok"] is True and result["changed"] is True
    assert result["message"] == "Switched to Auto (best available model). The next turn uses it."
    assert model_preferences.get("default") is None
    assert mirrors == ["pooled/pooled-deepseek", "auto"]
    reset = handle_model_command("/model reset")
    assert reset["message"] == result["message"]
    assert mirrors[-1] == "auto"


def test_rejected_selection_reports_the_refusal_and_does_not_mirror(monkeypatch):
    from core.models.model_command import handle_model_command
    from core.models.model_preferences import model_preferences

    gateway, mirrors = _wire(monkeypatch, _FakeGateway(reject=True))
    result = handle_model_command("/model gemini-2.5-flash")
    assert result["ok"] is False and result["changed"] is False
    assert result["message"] == (
        "Could not switch to gemini/models/gemini-2.5-flash: model is not currently discoverable."
    )
    assert model_preferences.get("default") is None
    assert mirrors == []


def test_catalog_failure_is_reported_not_raised(monkeypatch):
    from core.models.model_command import handle_model_command

    _wire(monkeypatch, _FakeGateway(fail_catalog=True))
    listed = handle_model_command("/model")
    assert listed["ok"] is False and listed["changed"] is False
    assert listed["message"] == "Could not load the model list. Check that the gateway is running, then try /model again."
    named = handle_model_command("/model deepseek")
    assert named["message"] == listed["message"]


def test_catalog_failure_still_allows_auto(monkeypatch):
    from core.models.model_command import handle_model_command

    _wire(monkeypatch, _FakeGateway(fail_catalog=True))
    auto = handle_model_command("/model auto")
    assert auto["ok"] is True and auto["changed"] is True


def test_empty_catalog_says_no_models(monkeypatch):
    from core.models.model_command import handle_model_command

    _wire(monkeypatch, _FakeGateway(catalog={"models": []}))
    result = handle_model_command("/model")
    assert result["ok"] is True and result["changed"] is False
    assert result["message"] == "No models are available from the configured providers right now."


def test_runtime_execute_answers_model_before_classifying_or_resolving_an_agent(monkeypatch):
    from core.models.model_preferences import model_preferences
    from core.runtime import execute

    gateway, mirrors = _wire(monkeypatch)
    monkeypatch.setattr(
        "core.runtime._resolve_agent",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no agent may be resolved for /model")),
    )
    monkeypatch.setattr(
        "core.runtime.classify_request",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("/model must not be classified as a task")),
    )
    events: list[tuple[str, dict]] = []
    result = execute("/model deepseek", prefer="mission", on_event=lambda ev, data=None: events.append((ev, data or {})))
    assert result["provider"] == "model_command"
    assert result["run_kind"] == "chat"
    assert result["steps"] == 0
    assert result["response"].startswith("Switched to pooled/pooled-deepseek.")
    assert result["command"]["changed"] is True
    assert model_preferences.get("default") == "pooled/pooled-deepseek"
    assert mirrors == ["pooled/pooled-deepseek"]
    assert events == [
        (
            "agent_response",
            {
                "text": result["response"],
                "steps": 0,
                "tool_calls": [],
                "run_kind": "chat",
            },
        )
    ]


def test_runtime_execute_passes_non_command_text_through(monkeypatch):
    from core.runtime import execute

    _wire(monkeypatch)
    seen = {}

    def fake_agent(*a, **k):
        return object()

    monkeypatch.setattr("core.runtime._resolve_agent", fake_agent)
    monkeypatch.setattr("core.runtime.classify_request", lambda text: seen.setdefault("classified", "chat"))
    monkeypatch.setattr(
        "core.runtime._chat_with_compat",
        lambda agent, text, **k: seen.setdefault("text", text) and {"response": "normal reply"},
    )
    monkeypatch.setattr("core.runtime._turn_mind", lambda *a, **k: None)

    result = execute("hello there")
    assert result["response"] == "normal reply"
    assert seen["text"] == "hello there"


def test_legacy_agent_chat_job_answers_model_without_creating_an_agent(monkeypatch):
    from core.models.model_preferences import model_preferences
    from gateway import handlers

    _mirrors = _wire(monkeypatch)[1]

    class _Ctx:
        id = "job_test"
        run_id = "run_test"
        payload = {"text": "/model gemini-2.5-flash", "platform": "api", "user_id": "u1"}

        def __init__(self):
            self.events = []

        def emit(self, event, data=None):
            self.events.append((event, data or {}))

        def should_cancel(self):
            return False

        pending_steers = []

    ctx = _Ctx()
    handler = handlers.make_chat_handler(
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no agent may be created for /model"))
    )
    result = handler(ctx)
    assert result["provider"] == "model_command"
    assert result["steps"] == 0
    assert result["response"].startswith("Switched to gemini/models/gemini-2.5-flash.")
    assert model_preferences.get("default") == "gemini/models/gemini-2.5-flash"
    assert _mirrors == ["gemini/models/gemini-2.5-flash"]
    assert [ev for ev, _ in ctx.events] == ["agent_response"]
    assert ctx.events[0][1]["text"] == result["response"]


def test_command_endpoint_answers_model_without_running_the_runtime(monkeypatch):
    from fastapi.testclient import TestClient

    from core.models.model_preferences import model_preferences
    from gateway.gateway import app

    _wire(monkeypatch)
    monkeypatch.setattr(
        "core.runtime.execute",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("the runtime must not run for /model")),
    )
    with TestClient(app) as client:
        resp = client.post(
            "/command",
            json={"platform": "cli", "user_id": "u1", "text": "/model deepseek", "stream": False},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["provider"] == "model_command"
    assert body["steps"] == 0
    assert body["response"].startswith("Switched to pooled/pooled-deepseek.")
    assert model_preferences.get("default") == "pooled/pooled-deepseek"
