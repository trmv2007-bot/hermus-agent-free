"""A fallback to a weaker model is said out loud, once, and cleared when it ends.

Rishi keeps KeyPool (the pooled gateway on ``127.0.0.1:8787``) manual on purpose,
so a reboot leaves the first rung dead and the ladder answers from the keyless
Pollinations tier. Answering is right; answering *as if nothing happened* is not.
These tests pin the four parts of the contract:

* the answer carries one plain sentence naming the rung that failed, why in one
  clause, the model that answered instead, and the action that ends it;
* a healthy pool answers with no notice at all;
* ``/api/v1/onboarding/state`` names the model that actually answered, marks the
  tier degraded, and returns to the configured model when the pool is back;
* the notice clears on recovery without a restart, and does not repeat on every
  turn while the downgrade lasts.

No test reaches a provider: ``chat_completions`` is a fake, and the pool is
"dead" by raising the same connection error a closed loopback port raises.
"""

from __future__ import annotations

import json

import pytest

from core import brain, free_tier, key_sources, ladder, model_catalog, model_health, onboarding
from core.config import config
from core.providers import POOLED_ENV_KEY, POOLED_MODEL, POOLED_PROVIDER

FAKE_KEY = "kp_" + "T" * 40 + "_not-a-real-key"
POOLED_REF = f"{POOLED_PROVIDER}/{POOLED_MODEL}"

NO_LOCAL = {
    "ollama": {"installed": False, "serving": False, "models": []},
    "lmstudio": {"installed": False, "serving": False, "models": []},
    "nollama": {"serving": False, "models": []},
}


class _Resp:
    content = "391"
    tool_calls: list = []
    usage = {"total_tokens": 4}
    headers: dict = {}
    latency_ms = 12


class _Agent:
    """A chat agent that answers without calling a model, for the runtime notice."""

    def __init__(self):
        class _LLM:
            provider = POOLED_PROVIDER

        self.llm = _LLM()
        self.model_name = POOLED_MODEL
        self.session_id = ""

    def chat(self, prompt, **kwargs):
        return {"response": "391", "tool_calls": [], "tool_results": [], "steps": 1}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for env_key in model_catalog.FREE_KEYS.values():
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.delenv(POOLED_ENV_KEY, raising=False)
    monkeypatch.delenv("ROVER_POOLED_BASE_URL", raising=False)
    monkeypatch.delenv("ROVER_MODEL", raising=False)
    monkeypatch.setattr(key_sources, "store_keys", lambda provider: [])
    monkeypatch.setattr(key_sources, "home_env_path", lambda: tmp_path / "no-home-env")
    monkeypatch.setattr(key_sources, "checkout_env_path", lambda: tmp_path / "no-checkout-env")
    monkeypatch.setattr(brain, "local_status", lambda force=False: dict(NO_LOCAL))
    monkeypatch.setattr(config, "allow_local_models", False)
    monkeypatch.setattr(config, "thinking_enabled", False)
    monkeypatch.setattr(onboarding, "state_path", lambda: tmp_path / "onboarding.json")
    # A loopback gateway is re-asked at once: recovery in a test must not wait
    # out a backoff designed for a remote provider's allowance.
    monkeypatch.setattr(ladder, "POOLED_DOWN_TTL", 0.0)
    from core.cache import llm_cache

    llm_cache.clear()
    key_sources.reset_cache()
    model_health.reset_cache()
    free_tier.reset_health()
    free_tier.board.reset()
    ladder.reset(clear_file=True)
    yield
    llm_cache.clear()
    key_sources.reset_cache()
    model_health.reset_cache()
    free_tier.reset_health()
    free_tier.board.reset()
    ladder.reset(clear_file=True)


def _pooled_key(monkeypatch):
    monkeypatch.setenv(POOLED_ENV_KEY, FAKE_KEY)
    key_sources.reset_cache()


def _transport(monkeypatch, *, pool_up: bool):
    """A fake transport: the pool is either closed or answers, the fallback always does."""
    calls: list[str] = []

    def send(provider, model, messages, api_key=None, base_url=None, tools=None, timeout=120, **kwargs):
        calls.append(provider)
        if provider == POOLED_PROVIDER and not pool_up:
            raise ConnectionError("HTTPConnectionPool(host='127.0.0.1', port=8787): Max retries exceeded")
        return _Resp()

    monkeypatch.setattr("core.openai_compat.chat_completions", send)
    return calls


def _recorded_brain():
    state = onboarding.load()
    onboarding.record_brain(state, brain.pooled_brain(POOLED_MODEL))
    onboarding.save(state)


def _answer(model: str = POOLED_REF) -> str:
    from core.llm import FreeLLM

    return FreeLLM(str(model or "").strip() or POOLED_REF).chat([{"role": "user", "content": "What is 17 times 23?"}]).content


def _turn(events: list | None = None) -> dict:
    from core import runtime

    return runtime.execute(
        "What is 17 times 23?",
        agent=_Agent(),
        prefer="chat",
        on_event=(lambda event, data: events.append((event, data))) if events is not None else None,
    )


# --------------------------------------------------------------------- answers


def test_a_dead_pool_puts_one_plain_notice_in_the_answer_naming_both_models(monkeypatch):
    _pooled_key(monkeypatch)
    _recorded_brain()
    calls = _transport(monkeypatch, pool_up=False)

    assert _answer() == "391"
    assert calls[0] == POOLED_PROVIDER, "the configured rung is asked first, before the fallback"

    downgrade = ladder.current_downgrade()
    assert downgrade["active"] is True
    assert downgrade["failed"]["ref"] == POOLED_REF
    assert downgrade["failed"]["outcome"] == ladder.DOWN
    answering_ref = downgrade["answering"]["ref"]
    answering_name = downgrade["answering"]["name"]
    assert answering_ref.startswith("pollinations/")
    assert downgrade["answering"]["tier"] == "keyless"

    notice = downgrade["notice"]
    assert notice.startswith("Running on a backup model:")
    # both models, the clause why, and the one action that ends it
    assert "pooled-model" in notice
    assert answering_name in notice
    assert "did not answer" in notice
    assert "Start KeyPool" in notice
    # a notice, not a diagnosis: no HTTP status, no exception class, no stack
    assert "ConnectionError" not in notice
    assert "HTTP" not in notice
    assert "Traceback" not in notice

    events: list[tuple[str, dict]] = []
    result = _turn(events)
    assert result["response"].startswith(notice)
    assert result["response"].rstrip().endswith("391")
    assert ladder.consume_notice() == "", "the turn already showed the one notice"
    assert result["degraded"]["active"] is True
    assert result["degraded"]["answering"]["ref"] == answering_ref
    response_event = next(data for event, data in events if event == "agent_response")
    assert response_event["degraded"]["active"] is True
    assert response_event["model"] == answering_ref

    # One clear notice when the state changes — not once on every turn.
    second = _turn()
    assert "Running on a backup model" not in second["response"]
    assert second["degraded"]["active"] is True


def test_a_healthy_pool_answers_without_a_notice(monkeypatch):
    _pooled_key(monkeypatch)
    _recorded_brain()
    _transport(monkeypatch, pool_up=True)

    assert _answer() == "391"
    assert ladder.current_downgrade()["active"] is False
    assert ladder.consume_notice() == ""

    result = _turn()
    assert "Running on a backup model" not in result["response"]
    assert not (result.get("degraded") or {}).get("active")
    assert ladder.current_downgrade()["active"] is False


def test_a_healthy_model_change_is_persisted_for_the_next_process(monkeypatch):
    """Switching from one healthy model to another must rewrite ``route.json``.

    Regression: the signature only tracked downgrade state, so a healthy answer
    after a model change left the old ``configured``/``answering`` refs on disk
    and a restarted gateway named the previous model.
    """
    def healthy(provider: str, model: str) -> None:
        rung = ladder.Rung(provider, model)
        trial = ladder.Trial(rung, ladder.ANSWERED, at=1.0)
        ladder.record_route(trial, [ladder.step(trial.state, trial, "")], configured=rung.ref)

    healthy(POOLED_PROVIDER, POOLED_MODEL)
    on_disk = json.loads(ladder.route_path().read_text(encoding="utf-8"))
    assert on_disk["configured"] == POOLED_REF
    assert on_disk["answering"]["ref"] == POOLED_REF

    other = "pollinations/openai-fast"
    healthy("pollinations", "openai-fast")
    on_disk = json.loads(ladder.route_path().read_text(encoding="utf-8"))
    assert on_disk["configured"] == other
    assert on_disk["answering"]["ref"] == other
    assert on_disk["downgrade"]["active"] is False

    # A fresh process (no in-memory route) reads the model that actually answered.
    ladder._current_route = None
    assert ladder.current_route()["answering"]["ref"] == other


# ----------------------------------------------------------------------- state


def _state() -> dict:
    from gateway import routes_onboarding

    return routes_onboarding.state_payload()


def test_the_state_endpoint_names_the_answering_model_in_both_cases(monkeypatch):
    _pooled_key(monkeypatch)
    _recorded_brain()
    _transport(monkeypatch, pool_up=False)
    assert _answer() == "391"

    degraded = _state()
    live = ladder.current_downgrade()
    answering = live["answering"]["ref"]
    answering_name = live["answering"]["name"]
    assert degraded["resolved"]["model"] == answering
    assert degraded["resolved"]["degraded"] is True
    assert degraded["resolved"]["degraded_from"] == POOLED_REF
    assert degraded["answer"]["model"] == answering
    assert degraded["answering"] == {"ref": answering, "model": answering_name, "tier": "keyless", "degraded": True}
    assert degraded["degraded"]["active"] is True
    assert degraded["degraded"]["status_line"].startswith(f"answering with {answering_name}")
    assert POOLED_MODEL not in degraded["pickup"]
    assert degraded["fix"] == "Start KeyPool"
    assert "Start KeyPool" in degraded["degraded"]["notice"]
    # The walk the state shows is the measured one, not the plan it replaced.
    assert [step["ref"] for step in degraded["ladder"]] == [POOLED_REF, answering]

    # The pool comes back in the same process: no restart, no stale label.
    monkeypatch.setattr("core.openai_compat.chat_completions", lambda *a, **kw: _Resp())
    assert _answer() == "391"

    healthy = _state()
    assert healthy["resolved"]["model"] == POOLED_REF
    assert healthy["answer"]["model"] == POOLED_REF
    assert healthy["answering"]["ref"] == POOLED_REF
    assert healthy["answering"]["degraded"] is False
    assert healthy["degraded"]["active"] is False
    assert "pooled-model" in healthy["pickup"]


def test_the_notice_clears_on_recovery_without_a_restart(monkeypatch):
    _pooled_key(monkeypatch)
    _recorded_brain()
    _transport(monkeypatch, pool_up=False)
    assert _answer() == "391"
    assert ladder.current_downgrade()["active"] is True
    assert ladder.consume_notice() != ""
    assert _state()["degraded"]["active"] is True

    # Same process, same data dir: the pool answers again.
    monkeypatch.setattr("core.openai_compat.chat_completions", lambda *a, **kw: _Resp())
    assert _answer() == "391"

    assert ladder.current_downgrade()["active"] is False
    assert ladder.consume_notice() == ""
    state = _state()
    assert state["degraded"] == {"active": False}
    assert state["resolved"]["model"] == POOLED_REF
    assert "degraded" not in json.dumps(state["resolved"])


def test_a_malformed_route_record_cannot_crash_the_reader(monkeypatch):
    """``route.json`` is a file: a hand-edited or truncated record is still input.

    RubberDuck found this after #125 was green: a string where the route's
    ``answering`` object belongs reached ``_answering_ref`` and the state
    endpoint and raised ``AttributeError``. The reader now treats an unusable
    record as "no downgrade"; this is defense in depth, because the writer is
    atomic and never produces a partial document.
    """
    from core import runtime as runtime_mod

    ladder._current_route = {
        "version": 1,
        "configured": POOLED_REF,
        "answering": "not-a-dict",
        "steps": "not-a-list",
        "downgrade": {"active": True, "answering": "\x00", "failed": None},
    }
    assert runtime_mod._answering_ref(None) == ""
    assert ladder.current_downgrade() == {"active": False}
    state = _state()
    assert state["degraded"] == {"active": False}
    assert isinstance(state["ladder"], list)
