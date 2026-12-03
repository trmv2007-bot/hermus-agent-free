"""One chain, three measured states, and the answer that actually came back.

The ladder used to decide before it measured: a 401 was read as a provider
outage, a 429 as a dead end, and the chain only moved downward through the
authored order, so a working free endpoint below a rate-limited one was never
reached. These tests pin the replacement contract:

* a credential the provider refuses is ``rejected`` — asked once, skipped for
  the rest of the run, and never counted as the provider being down;
* a 429 is ``busy`` — a third state, remembered for the wait it stated, not a
  retirement;
* a rung that answers (200) wins and is named, whatever position the ladder
  wrote it in;
* the install output and ``/api/v1/onboarding/state`` name the provider that
  produced that first answer and why the others were passed over.

No test reaches a provider: ``chat_completions`` is replaced with a fake, and
the health transport used by key resolution is a fake too.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace

import pytest

from core import brain, free_tier, key_sources, ladder, model_catalog, model_health
from core.openai_compat import CompatAPIError

NO_LOCAL = {
    "ollama": {"installed": False, "serving": False, "models": []},
    "lmstudio": {"installed": False, "serving": False, "models": []},
    "nollama": {"serving": False, "models": []},
}

BAD = ladder.Rung("openai", "gpt-4o-mini", "sk-not-a-real-key", "https://api.openai.com/v1", "your environment")
BUSY = ladder.Rung("ovh", "Qwen3.5-397B-A17B", "", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1", "anonymous")
HEALTHY = ladder.Rung("pollinations", "openai-fast", "", "https://text.pollinations.ai/openai", "anonymous")


@pytest.fixture(autouse=True)
def _clean_ladder(monkeypatch):
    for env_key in model_catalog.FREE_KEYS.values():
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("HERMUS_MODEL", raising=False)
    from core.cache import llm_cache

    llm_cache.clear()
    key_sources.reset_cache()
    model_health.reset_cache()
    free_tier.reset_health()
    free_tier.board.reset()
    ladder.reset(clear_file=True)
    yield
    key_sources.reset_cache()
    model_health.reset_cache()
    free_tier.reset_health()
    free_tier.board.reset()
    ladder.reset(clear_file=True)


def _fake_answer(monkeypatch, answers: dict[str, object]):
    """A fake transport for the chain: a string is the text, an exception is raised."""
    calls: list[tuple[str, str]] = []

    class Resp:
        content = "51"
        tool_calls: list = []
        usage = {"total_tokens": 4}
        headers: dict = {}
        latency_ms = 6100

    def send(provider, model, messages, api_key=None, base_url=None, tools=None, timeout=120, **kwargs):
        calls.append((provider, model))
        outcome = answers.get(provider)
        if outcome is None:
            return Resp()
        if isinstance(outcome, Exception):
            raise outcome
        response = Resp()
        response.content = str(outcome)
        return response

    monkeypatch.setattr("core.openai_compat.chat_completions", send)
    return calls


def test_one_chain_with_a_rejected_credential_a_busy_rung_and_a_healthy_rung(monkeypatch):
    """All three states in one walk: the 200 wins and is named, not the 429 or the 401."""
    calls = _fake_answer(
        monkeypatch,
        {
            "openai": CompatAPIError("Incorrect API key provided", status_code=401),
            "ovh": CompatAPIError("API rate limit exceeded", status_code=429, rate_limit={"retry_after": 60}),
            "pollinations": "51",
        },
    )
    result = ladder.run([BAD, BUSY, HEALTHY], [{"role": "user", "content": "What is 17 multiplied by 3?"}])

    assert [provider for provider, _model in calls] == ["openai", "ovh", "pollinations"]
    assert result.answer is not None
    assert result.answer.rung == HEALTHY
    assert result.answer.content == "51"
    assert result.answer.latency_ms == 6100
    assert [(step["ref"], step["outcome"]) for step in result.steps] == [
        ("openai/gpt-4o-mini", ladder.REJECTED),
        ("ovh/Qwen3.5-397B-A17B", ladder.BUSY),
        ("pollinations/openai-fast", ladder.ANSWERED),
    ]
    assert "credential" in result.steps[0]["why"]
    assert "busy" in result.steps[1]["why"]
    assert "come back" in result.steps[1]["why"]
    assert result.steps[2]["state"] == "chose"


def test_a_rejected_credential_is_asked_at_most_once_and_never_again(monkeypatch):
    """The second walk spends no request on the refused key or the busy rung."""
    calls = _fake_answer(
        monkeypatch,
        {
            "openai": CompatAPIError("Incorrect API key provided", status_code=401),
            "ovh": CompatAPIError("API rate limit exceeded", status_code=429),
            "pollinations": "51",
        },
    )
    messages = [{"role": "user", "content": "What is 17 multiplied by 3?"}]
    first = ladder.run([BAD, BUSY, HEALTHY], messages)
    second = ladder.run([BAD, BUSY, HEALTHY], messages)

    assert first.answer is not None and second.answer is not None
    assert second.answer.rung == HEALTHY
    assert [provider for provider, _model in calls] == ["openai", "ovh", "pollinations", "pollinations"]
    assert sum(1 for provider, _ in calls if provider == "openai") == 1
    skipped = {step["ref"]: step for step in second.steps if step["outcome"] != ladder.ANSWERED}
    assert "credential" in skipped["openai/gpt-4o-mini"]["why"]
    assert "busy" in skipped["ovh/Qwen3.5-397B-A17B"]["why"]


def test_a_refused_credential_is_not_read_as_a_provider_outage(monkeypatch):
    trial = ladder.remember_error(BAD, CompatAPIError("Incorrect API key provided", status_code=401))

    assert trial.state == ladder.REJECTED
    assert "credential" in ladder.blocked(BAD)
    assert "credential" in ladder.reason_for(BAD.ref)
    assert free_tier.down_reason("openai") == "", "a wrong key is not a dead provider"
    assert ladder.credential_rejected("openai", BAD.key)


def test_a_provider_echo_of_the_masked_key_never_reaches_the_reason(monkeypatch):
    """A 401 body that quotes the key back, stars and all, is still a secret.

    OpenAI answers a bad key with ``Incorrect API key provided: thk_live…V5nq``,
    masking the middle but handing the screen the last characters. The reason a
    person reads keeps the fact ("this credential is wrong") and none of it.
    """
    masked = "Incorrect API key provided: thk_live" + "*" * 40 + "V5nq. Find your key at platform.openai.com"
    trial = ladder.remember_error(BAD, CompatAPIError(masked, status_code=401))

    assert trial.state == ladder.REJECTED
    assert "thk_live" not in trial.detail
    assert "V5nq" not in trial.detail
    assert "credential is wrong" in trial.detail
    assert "\x01" not in trial.detail


def test_a_rate_limit_is_busy_and_not_a_dead_provider(monkeypatch):
    trial = ladder.remember_error(
        BUSY,
        CompatAPIError("API rate limit exceeded", status_code=429, rate_limit={"retry_after": 2}),
    )

    assert trial.state == ladder.BUSY
    assert "busy" in ladder.blocked(BUSY)
    assert free_tier.down_reason("ovh") == "", "capacity is not a dead provider"
    # The stated wait is honoured: once it passes, the rung may be asked again.
    verdict = ladder.verdict_for(BUSY)
    assert verdict is not None
    ladder._verdicts[BUSY.ref] = replace(verdict, until=time.time() - 1.0)
    assert ladder.blocked(BUSY) == ""


def test_a_401_keyless_endpoint_is_a_provider_refusal_not_a_credential(monkeypatch):
    """There is no key to fix on an anonymous rung, so the reason says exactly that."""
    trial = ladder.remember_error(HEALTHY, CompatAPIError("anonymous access refused", status_code=401))

    assert trial.state == ladder.DOWN
    assert "anonymous" in trial.detail
    assert ladder.credential_rejected("pollinations", "") == ""


def test_a_recorded_rate_limited_rung_falls_to_the_free_rung_that_answers(monkeypatch):
    from core.llm import FreeLLM

    calls = _fake_answer(
        monkeypatch,
        {
            "ovh": CompatAPIError("API rate limit exceeded", status_code=429),
            "pollinations": "51",
        },
    )
    llm = FreeLLM("ovh/Qwen3.5-397B-A17B")
    response = llm.chat([{"role": "user", "content": "What is 17 multiplied by 3?"}])

    assert response.content == "51"
    assert [provider for provider, _model in calls] == ["ovh", "pollinations"]
    assert llm.last_route and llm.last_route["provider"] == "pollinations"
    assert llm.last_fallback and llm.last_fallback["to_provider"] == "pollinations"
    assert "busy" in ladder.reason_for("ovh/Qwen3.5-397B-A17B")


def test_a_bad_key_in_the_environment_is_refused_once_and_the_free_rung_answers(monkeypatch):
    from core.llm import FreeLLM

    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-a-real-key")
    calls = _fake_answer(
        monkeypatch,
        {
            "openai": CompatAPIError("Incorrect API key provided", status_code=401),
            "pollinations": "51",
        },
    )
    llm = FreeLLM("openai/gpt-4o-mini")
    response = llm.chat([{"role": "user", "content": "What is 17 multiplied by 3?"}])

    assert response.content == "51"
    assert [provider for provider, _model in calls] == ["openai", "pollinations"]
    assert llm.last_route and llm.last_route["provider"] == "pollinations"

    second = llm.chat([{"role": "user", "content": "And 17 plus 3?"}])
    assert second.content == "51"
    assert sum(1 for provider, _ in calls if provider == "openai") == 1, "the refused key is never asked twice"


def test_state_names_the_provider_that_answered_and_why_the_others_were_skipped(monkeypatch, tmp_path):
    from core import onboarding
    from gateway import routes_onboarding

    state_file = tmp_path / "onboarding.json"
    monkeypatch.setattr(onboarding, "state_path", lambda: state_file)
    monkeypatch.setattr(brain, "local_status", lambda force=False: NO_LOCAL)
    state = onboarding.load()
    onboarding.record_brain(
        state,
        {
            "kind": "keyless",
            "provider": "ovh",
            "name": "Qwen3.5-397B-A17B",
            "model": "ovh/Qwen3.5-397B-A17B",
            "source": "test",
        },
    )
    onboarding.save(state)

    _fake_answer(
        monkeypatch,
        {
            "ovh": CompatAPIError("API rate limit exceeded", status_code=429),
            "pollinations": "51",
        },
    )
    from core.llm import FreeLLM

    FreeLLM("ovh/Qwen3.5-397B-A17B").chat([{"role": "user", "content": "What is 17 multiplied by 3?"}])

    payload = routes_onboarding.state_payload()
    first = payload["first_answer"]
    assert first["ref"] == "pollinations/openai-fast"
    assert first["latency_ms"] == 6100
    assert [step["ref"] for step in first["steps"]] == ["ovh/Qwen3.5-397B-A17B", "pollinations/openai-fast"]
    assert "busy" in first["steps"][0]["why"]
    # The recorded pin is measured busy, so resolution names what answers.
    assert payload["resolved"]["provider"] == "pollinations"
    assert payload["resolved"]["model"] == "pollinations/openai-fast"


def test_the_install_output_names_the_measured_provider(monkeypatch, tmp_path, capsys):
    import bootstrap
    from core import onboarding

    monkeypatch.setattr(onboarding, "state_path", lambda: tmp_path / "onboarding.json")
    monkeypatch.setattr(brain, "local_status", lambda force=False: NO_LOCAL)
    _fake_answer(
        monkeypatch,
        {
            "ovh": CompatAPIError("API rate limit exceeded", status_code=429),
            "pollinations": "51",
        },
    )
    from core.llm import FreeLLM

    FreeLLM("ovh/Qwen3.5-397B-A17B").chat([{"role": "user", "content": "What is 17 multiplied by 3?"}])

    assert bootstrap.main(["model"]) == 0
    out = capsys.readouterr().out
    assert "First answer: pollinations/openai-fast answered in 6.1s" in out
    assert "busy" in out


def test_a_refused_key_does_not_migrate_the_recorded_model(monkeypatch):
    """401 is a credential fact, not a retirement: the recorded model stays."""
    monkeypatch.setenv("MISTRAL_API_KEY", "dead-key")
    monkeypatch.setenv("HERMUS_MODEL_PROBE", "1")
    key_sources.reset_cache()

    def send(request, timeout):
        return 401, json.dumps({"detail": "Invalid API Key"})

    monkeypatch.setattr(model_health, "transport", send)
    offer = brain.upgrade_offer(recorded="mistral/mistral-small-latest", status=NO_LOCAL)

    assert offer["gone"] == ""
    assert offer["blocked"] and "401" in offer["blocked"]
    assert offer["needed"] is False
    assert offer["to"] == "mistral/mistral-small-latest"


def test_a_rate_limited_recorded_model_is_not_migrated_either(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "live-key")
    monkeypatch.setenv("HERMUS_MODEL_PROBE", "1")
    key_sources.reset_cache()

    def send(request, timeout):
        return 429, json.dumps({"detail": "Rate limit exceeded"})

    monkeypatch.setattr(model_health, "transport", send)
    offer = brain.upgrade_offer(recorded="mistral/mistral-small-latest", status=NO_LOCAL)

    assert offer["gone"] == ""
    assert offer["needed"] is False
    assert offer["to"] == "mistral/mistral-small-latest"
