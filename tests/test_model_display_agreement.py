"""The control room and the Room name the same configured model.

Reported: "the control room and rover has different models". The control room
read ``model_preferences.json`` while the Room read the onboarding brain, so a
stale onboarding record or a ladder on a backup made the two surfaces disagree,
and a model picked on one side was ignored by the other. These tests pin the
single truth:

* the state endpoint resolves the dashboard ``default`` role first and exposes
  ``configured`` beside ``answering``;
* ``/models/selected`` and ``/models/select`` carry the same ``effective``
  summary, so the control room can name the configured model and any backup;
* choosing a model in the Room writes the dashboard default (and declining
  clears it); choosing ``role=default`` in the control room mirrors the
  onboarding record (and Auto clears it);
* both frontends read those fields (source contract).

No test reaches a provider: ``chat_completions`` is a fake and the key store is
empty unless a test saves its own key.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core import brain, free_tier, key_sources, ladder, model_catalog, model_health, onboarding
from core.config import config
from core.models.model_preferences import model_preferences
from core.providers import POOLED_ENV_KEY, POOLED_MODEL, POOLED_PROVIDER

FAKE_KEY = "kp_" + "T" * 40 + "_not-a-real-key"
POOLED_REF = f"{POOLED_PROVIDER}/{POOLED_MODEL}"
OVH_REF = "ovh/DeepSeek-V4.1-Flash-1017"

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
    def send(provider, model, messages, api_key=None, base_url=None, tools=None, timeout=120, **kwargs):
        if provider == POOLED_PROVIDER and not pool_up:
            raise ConnectionError("HTTPConnectionPool(host='127.0.0.1', port=8787): Max retries exceeded")
        return _Resp()

    monkeypatch.setattr("core.openai_compat.chat_completions", send)


def _answer() -> str:
    from core.llm import FreeLLM

    return FreeLLM(POOLED_REF).chat([{"role": "user", "content": "What is 17 times 23?"}]).content


def _state() -> dict:
    from gateway import routes_onboarding

    return routes_onboarding.state_payload()


# ------------------------------------------------------------------ resolution


def test_state_resolves_the_dashboard_default_over_a_stale_onboarding_brain(monkeypatch):
    """The reported mismatch: Room said openai-fast, control room said pooled-model.

    The dashboard default is what every turn uses, so the state endpoint must
    resolve that ref even when the onboarding record still names the old model.
    """
    _pooled_key(monkeypatch)
    _transport(monkeypatch, pool_up=True)
    state = onboarding.load()
    onboarding.record_brain(state, brain.keyless_brain("pollinations", "openai-fast"))
    onboarding.save(state)
    model_preferences.set("default", POOLED_REF, validate=False)

    payload = _state()
    assert payload["configured"] == {
        "ref": POOLED_REF,
        "name": POOLED_MODEL,
        "provider": POOLED_PROVIDER,
        "kind": "pooled",
        "chosen": True,
    }
    assert payload["resolved"]["model"] == POOLED_REF
    assert payload["answering"]["ref"] == POOLED_REF
    assert payload["configured"]["ref"] == payload["resolved"]["model"] == payload["answering"]["ref"]


def test_degraded_state_keeps_the_configured_model_beside_the_backup(monkeypatch):
    _pooled_key(monkeypatch)
    _transport(monkeypatch, pool_up=False)
    model_preferences.set("default", POOLED_REF, validate=False)
    assert _answer() == "391"
    assert ladder.current_downgrade()["active"] is True

    from gateway import routes_onboarding

    payload = _state()
    assert payload["configured"]["ref"] == POOLED_REF
    assert payload["configured"]["name"] == POOLED_MODEL
    assert payload["configured"]["chosen"] is True
    assert payload["resolved"]["model"].startswith("pollinations/")
    assert payload["answering"]["degraded"] is True
    assert payload["degraded"]["active"] is True
    # What the control room reads is the same summary the Room reads.
    effective = routes_onboarding.effective_model_payload()
    assert effective["configured"] == payload["configured"]
    assert effective["resolved"]["model"] == payload["resolved"]["model"]
    assert effective["answering"] == payload["answering"]
    assert effective["degraded"] == payload["degraded"]
    assert effective["fix"] == payload["fix"]


def test_the_selected_route_carries_the_same_effective_summary_as_the_state(monkeypatch):
    _pooled_key(monkeypatch)
    _transport(monkeypatch, pool_up=False)
    model_preferences.set("default", POOLED_REF, validate=False)
    assert _answer() == "391"

    from gateway import routes_onboarding, routes_registry

    selected = asyncio.run(routes_registry.models_selected())
    assert selected["selections"]["default"] == POOLED_REF
    assert selected["effective"] == routes_onboarding.effective_model_payload()
    assert selected["effective"]["configured"]["ref"] == POOLED_REF
    assert selected["effective"]["answering"]["degraded"] is True


# ------------------------------------------------------------------ the bridges


def test_room_brain_chooser_writes_the_dashboard_default_and_decline_clears_it(monkeypatch):
    from gateway import routes_onboarding

    chosen = asyncio.run(
        routes_onboarding.set_brain({"choice": "freekey", "provider": "groq", "key": "groq-test-" + "x" * 12})
    )
    assert chosen["ok"] is True
    assert model_preferences.get("default") == chosen["brain"]["model"]
    assert model_preferences.get("default") == f"groq/{chosen['brain']['name']}"

    declined = asyncio.run(routes_onboarding.set_brain({"choice": "stub"}))
    assert declined["ok"] is True
    assert model_preferences.get("default") is None


def test_control_room_default_selection_mirrors_the_onboarding_record_and_auto_clears_it(monkeypatch, tmp_path):
    import core.models.model_catalog as catalog_mod
    from gateway import routes_onboarding, routes_registry

    fake_catalog = {
        "generated_at": 0,
        "providers": [{"provider": "ovh", "configured": True}],
        "models": [
            {
                "ref": OVH_REF,
                "provider": "ovh",
                "id": OVH_REF.split("/", 1)[1],
                "capabilities": {"tools": "yes", "vision": "no"},
                "source": "live",
                "reachable": True,
            }
        ],
        "count": 1,
    }
    monkeypatch.setattr(catalog_mod.model_catalog, "list", lambda **kwargs: fake_catalog)

    selected = asyncio.run(routes_registry.models_select({"role": "default", "model": OVH_REF}))
    assert selected["model"] == OVH_REF
    assert model_preferences.get("default") == OVH_REF
    assert onboarding.load()["brain"]["model"] == OVH_REF
    assert selected["effective"]["configured"]["ref"] == OVH_REF

    # Auto clears both sides so the next resolution is the ladder's choice.
    cleared = asyncio.run(routes_registry.models_select({"role": "default", "model": "auto"}))
    assert cleared["model"] == "auto"
    assert model_preferences.get("default") is None
    assert onboarding.load().get("brain") is None
    assert routes_onboarding.preferred_model() == ("", False)


def test_a_non_default_role_selection_does_not_touch_the_room_brain(monkeypatch, tmp_path):
    import core.models.model_catalog as catalog_mod
    from gateway import routes_registry

    fake_catalog = {
        "generated_at": 0,
        "providers": [{"provider": "ovh", "configured": True}],
        "models": [
            {
                "ref": OVH_REF,
                "provider": "ovh",
                "id": OVH_REF.split("/", 1)[1],
                "capabilities": {"tools": "yes", "vision": "yes"},
                "source": "live",
                "reachable": True,
            }
        ],
        "count": 1,
    }
    monkeypatch.setattr(catalog_mod.model_catalog, "list", lambda **kwargs: fake_catalog)

    result = asyncio.run(routes_registry.models_select({"role": "vision", "model": OVH_REF}))
    assert result["model"] == OVH_REF
    assert model_preferences.get("vision") == OVH_REF
    assert model_preferences.get("default") is None
    assert not (onboarding.load().get("brain") or {}).get("model")


# ------------------------------------------------------------- source contract


def test_both_frontends_read_the_configured_and_effective_fields():
    root = Path(__file__).resolve().parent.parent
    nexus = (root / "gateway" / "static" / "nexus.js").read_text(encoding="utf-8")
    companion = (root / "gateway" / "static" / "companion.js").read_text(encoding="utf-8")

    # Control room: the saved selection is primary, a backup answering is said
    # beside it instead of looking like a different configured model.
    assert "selected.effective" in nexus
    assert "backup answering: " in nexus
    assert "role==='default'" in nexus or "defaultRole" in nexus

    # Room badge: names the configured model, says when a backup answers.
    assert "onboarding.configured" in companion
    assert "backup answering: " in companion
    assert "renderModelBadge: renderModelBadge" in companion
