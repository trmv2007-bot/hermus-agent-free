"""The pooled gateway is the default rung; local models are kept but not used.

The person who runs this PC asked for his own OpenAI-compatible gateway at
``127.0.0.1:8787`` (model ``pooled-model``) to be what the product answers with,
and for local models not to be used. Both halves are pinned here:

* the rung exists, is first, and names its endpoint and model;
* the key is read from ``HERMUS_POOLED_API_KEY`` — environment or the checkout's
  gitignored ``.env`` — and is never printed;
* local models are skipped with a reason, and come back with one environment
  variable;
* a refused key and an unreachable endpoint are different measurements, and
  neither one quietly becomes a local model.

Nothing here talks to a real gateway: the one test that needs an endpoint points
at a closed port on loopback.
"""

from __future__ import annotations

import json
import socket

import pytest

from core import brain, key_sources, ladder, model_catalog
from core.config import config
from core.providers import POOLED_DEFAULT_BASE, POOLED_ENV_KEY, POOLED_MODEL, POOLED_PROVIDER, get_provider

FAKE_KEY = "kp_" + "T" * 40 + "_not-a-real-key"

SERVING = {
    "ollama": {"installed": True, "serving": True, "models": ["llama3.2:1b", "lfm2.5:8b"]},
    "lmstudio": {"installed": False, "serving": False, "models": []},
    "nollama": {"serving": False, "models": []},
}

NO_LOCAL = {
    "ollama": {"installed": False, "serving": False, "models": []},
    "lmstudio": {"installed": False, "serving": False, "models": []},
    "nollama": {"serving": False, "models": []},
}


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch, tmp_path):
    """No key, no .env, no named model, no remembered measurement."""
    for env_key in model_catalog.FREE_KEYS.values():
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.delenv(POOLED_ENV_KEY, raising=False)
    monkeypatch.delenv("HERMUS_POOLED_BASE_URL", raising=False)
    monkeypatch.delenv("HERMUS_MODEL", raising=False)
    monkeypatch.delenv("HERMUS_ALLOW_LOCAL_MODELS", raising=False)
    monkeypatch.setattr(key_sources, "store_keys", lambda provider: [])
    monkeypatch.setattr(key_sources, "home_env_path", lambda: tmp_path / "no-home-env")
    monkeypatch.setattr(key_sources, "checkout_env_path", lambda: tmp_path / "no-checkout-env")
    monkeypatch.setattr(config, "allow_local_models", False)
    monkeypatch.setattr(brain, "local_status", lambda force=False: dict(NO_LOCAL))
    # The onboarding record is read by ``state_payload`` below. Other modules in
    # the same batch write their own brain into the batch home (the Control Room
    # redirect test records ``ollama/test:1b``), so reading the ambient file made
    # this module's answer depend on test order. Its own empty record is the only
    # state these assertions may see.
    from core import onboarding

    monkeypatch.setattr(onboarding, "state_path", lambda: tmp_path / "onboarding.json")
    for provider in model_catalog.KEYLESS_PROVIDERS:
        from core import free_tier

        free_tier.mark_down(provider, "marked down by this test module")
    ladder.reset()
    model_catalog_caches_reset()
    yield
    ladder.reset()
    from core import free_tier

    free_tier.reset_health()
    free_tier.board.reset()


def model_catalog_caches_reset() -> None:
    model_health_reset = getattr(key_sources, "reset_cache", None)
    if model_health_reset:
        model_health_reset()


@pytest.fixture
def pooled_key(monkeypatch):
    monkeypatch.setenv(POOLED_ENV_KEY, FAKE_KEY)
    key_sources.reset_cache()
    return FAKE_KEY


# ------------------------------------------------------------------ the rung


def test_the_pooled_provider_is_an_openai_compatible_local_gateway():
    preset = get_provider(POOLED_PROVIDER)
    assert preset["base_url"] == POOLED_DEFAULT_BASE == "http://127.0.0.1:8787/v1"
    assert preset["default_model"] == POOLED_MODEL == "pooled-model"
    assert preset["env_key"] == POOLED_ENV_KEY
    assert preset["chat_path"] == "/chat/completions"
    # Native tool calls: measured against the real endpoint, and the agent is
    # useless without them.
    assert preset["supports_tools"] is True


def test_the_endpoint_can_be_moved_without_editing_code(monkeypatch):
    monkeypatch.setenv("HERMUS_POOLED_BASE_URL", "http://127.0.0.1:9911/v1/")
    assert get_provider(POOLED_PROVIDER)["base_url"] == "http://127.0.0.1:9911/v1"


def test_the_pooled_tier_sits_above_local_and_is_not_called_local():
    assert model_catalog.tier_of("pooled/pooled-model") == "pooled"
    assert model_catalog.TIERS.index("pooled") < model_catalog.TIERS.index("local")
    # Loopback is not the same claim as "runs on this machine": the pool forwards
    # to hosted providers, so nothing here may say the words stay at home.
    assert model_catalog.is_local("pooled/pooled-model") is False


def test_the_shipped_default_is_the_pooled_model():
    """The field default, not the live singleton: other tests move the singleton."""
    from core.config import Config

    assert Config.model_fields["model"].default == "pooled/pooled-model"


# ------------------------------------------------------------- the decision


def test_a_configured_gateway_is_the_brain_and_names_its_endpoint(pooled_key):
    resolved = brain.resolve_brain(status=dict(NO_LOCAL))
    assert resolved["kind"] == "pooled"
    assert resolved["model"] == "pooled/pooled-model"
    assert resolved["tier"] == "pooled"
    assert resolved["base_url"] == POOLED_DEFAULT_BASE
    assert resolved["leaves_machine"] is True
    assert "127.0.0.1:8787" in brain.pickup_line(resolved)
    assert resolved["ladder"][0]["rung"] == "pooled" and resolved["ladder"][0]["state"] == "chose"


def test_without_a_key_the_rung_is_skipped_and_says_which_variable():
    resolved = brain.resolve_brain(status=dict(NO_LOCAL))
    assert resolved["kind"] != "pooled"
    pooled_steps = [step for step in resolved["ladder"] if step["rung"] == "pooled"]
    assert pooled_steps and pooled_steps[0]["state"] == "skipped"
    assert POOLED_ENV_KEY in pooled_steps[0]["why"]


def test_local_models_are_kept_and_set_aside(monkeypatch):
    monkeypatch.setattr(brain, "local_status", lambda force=False: dict(SERVING))
    resolved = brain.resolve_brain(status=dict(SERVING))
    assert resolved["kind"] != "local"
    local_steps = [step for step in resolved["ladder"] if step["rung"] == "local"]
    assert local_steps and local_steps[0]["state"] == "skipped"
    assert "HERMUS_ALLOW_LOCAL_MODELS" in local_steps[0]["why"]


def test_one_variable_brings_the_local_rung_back(monkeypatch):
    monkeypatch.setattr(brain, "local_status", lambda force=False: dict(SERVING))
    monkeypatch.setattr(config, "allow_local_models", True)
    resolved = brain.resolve_brain(status=dict(SERVING))
    assert resolved["kind"] == "local"
    assert resolved["model"] == "ollama/lfm2.5:8b"


def test_the_pooled_rung_outranks_a_local_one_even_when_local_is_allowed(pooled_key, monkeypatch):
    monkeypatch.setattr(brain, "local_status", lambda force=False: dict(SERVING))
    monkeypatch.setattr(config, "allow_local_models", True)
    resolved = brain.resolve_brain(status=dict(SERVING))
    assert resolved["model"] == "pooled/pooled-model"


# --------------------------------------------------------------- the key


def test_the_key_is_read_from_the_environment(pooled_key):
    assert brain.pooled_credential() == (FAKE_KEY, "your environment")


def test_the_key_is_read_from_the_gitignored_dotenv(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f'{POOLED_ENV_KEY}="{FAKE_KEY}"\nOTHER=ignored\n', encoding="utf-8")
    monkeypatch.setattr(key_sources, "checkout_env_path", lambda: env_file)
    monkeypatch.delenv("HERMUS_NO_DOTENV", raising=False)
    key_sources.reset_cache()
    value, where = brain.pooled_credential()
    assert value == FAKE_KEY
    assert str(env_file) == where


def test_the_summary_never_carries_the_key(pooled_key):
    summary = brain.model_summary(resolved=brain.resolve_brain(status=dict(NO_LOCAL)))
    assert summary["model"] == "pooled/pooled-model"
    assert summary["endpoint"] == POOLED_DEFAULT_BASE
    assert summary["key"] == "kp_…ey"
    assert FAKE_KEY not in json.dumps(summary)
    assert summary["local_models"] == "set aside"


def test_a_key_shaped_echo_is_scrubbed_from_a_refusal():
    from core.ladder import Rung, _safe_text

    rung = Rung(POOLED_PROVIDER, POOLED_MODEL, FAKE_KEY, POOLED_DEFAULT_BASE, "your environment")
    # The exact key, a key that is not the rung's own, and the masked echo a
    # gateway sends back in a 401 body: none of them may reach a reason.
    for body in (
        f"invalid key {FAKE_KEY}",
        "invalid key kp_ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ",
        "invalid key kp_****************y",
    ):
        cleaned = _safe_text(rung, body)
        assert FAKE_KEY not in cleaned
        assert "ZZZZ" not in cleaned
        assert cleaned == "invalid key ***", cleaned


# ------------------------------------------------------- failure behaviour


def _closed_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def test_an_unreachable_gateway_is_down_and_a_refused_key_is_rejected():
    dead = f"http://127.0.0.1:{_closed_port()}/v1"
    down = ladder.attempt(
        ladder.Rung(POOLED_PROVIDER, POOLED_MODEL, FAKE_KEY, dead, "test"), [{"role": "user", "content": "hi"}], timeout=5
    )
    assert down.state == ladder.DOWN
    assert "did not answer" in down.detail

    class UnauthorizedError(Exception):
        status_code = 401

        def __init__(self):
            super().__init__("Invalid local gateway API key")
            self.is_auth_error = True

    rejected = ladder.classify_error(
        ladder.Rung(POOLED_PROVIDER, POOLED_MODEL, FAKE_KEY, POOLED_DEFAULT_BASE, "test"), UnauthorizedError()
    )
    assert rejected.state == ladder.REJECTED
    assert "credential is wrong" in rejected.detail
    # The distinction is the whole point: one is a credential to fix, the other
    # is an endpoint that is not running.
    assert rejected.state != down.state


def test_a_dead_gateway_is_never_replaced_by_a_local_model(monkeypatch):
    """The fallback chain must not reach a local model, however the pool fails."""
    monkeypatch.setattr(brain, "local_status", lambda force=False: dict(SERVING))
    resolved = brain.resolve_brain(status=dict(SERVING))
    assert resolved["kind"] != "local"
    chain = ladder.plan(need_tools=True)
    assert all(rung.tier != "local" for rung in chain)


# ------------------------------------------------------------- the surface


def test_the_cli_surface_names_the_model_the_endpoint_and_a_redacted_key(pooled_key, capsys):
    from hermus_cli import g_models

    report = g_models.model_report()
    assert report["model"] == "pooled/pooled-model"
    assert report["endpoint"] == POOLED_DEFAULT_BASE
    assert report["key"] == "kp_…ey"
    assert FAKE_KEY not in json.dumps(report)

    class Args:
        json = False

    g_models._run_model(Args(), None)
    printed = capsys.readouterr().out
    assert "pooled-model" in printed
    assert POOLED_DEFAULT_BASE in printed
    assert FAKE_KEY not in printed


def test_the_onboarding_state_names_the_model_and_the_endpoint(pooled_key):
    from gateway import routes_onboarding

    payload = routes_onboarding.state_payload()
    assert payload["answer"]["model"] == "pooled/pooled-model"
    assert payload["answer"]["endpoint"] == POOLED_DEFAULT_BASE
    assert payload["answer"]["key"] == "kp_…ey"
    assert FAKE_KEY not in json.dumps(payload)
