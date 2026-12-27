"""Foundation: typed settings (core/config.py BaseSettings migration).

Pins the exact legacy semantics: env names, defaults, boolean-flag quirks,
CSV splitting, and the singleton behavior — plus the new capabilities (a
fresh ``Config()`` honors the current environment; invalid values raise a
``ValidationError`` instead of crashing the import with a bare ValueError).
"""

import pytest


def test_singleton_exposes_all_settings():
    from core.config import Config, config

    # Field-count pin: update when you add/remove a setting on purpose.
    # 194 → 202: the harness-remodel merge landed 8 additional settings
    # (model fleet / voice ack / personal-space knobs) without refreshing this pin.
    # 202 → 206: the thinking layer added thinking_enabled,
    # thinking_routing_enabled, route_tier and thinking_repair_enabled.
    # 206 → 207: an autonomous turn's council budget (counsel_timeout).
    # 207 → 208: ollama_num_ctx — the window a turn asks for, because Ollama
    # truncates a prompt silently instead of refusing it (HOME-276: 6,018 tokens
    # sent, 2,050 reached the model).
    # 208 → 209: approval_wait_seconds — a model-chosen turn waits for its
    # approval card instead of ending at the first mutating step (gate 3).
    # 211 → 212: allow_local_models — local runtimes are kept and set aside unless a person turns them on.
    # 212 → 213: fast_chat — plain conversation answers from a short prompt instead of the agent prompt.
    # 219 -> 220: full_access - owner opt-in to run Rover as an OS agent (ROVER_FULL_ACCESS).
    # 220 -> 221: allow_keyless_backup - lets the keyless backup rung be turned off.
    # 221 -> 222: elevation_enabled - master switch for the UAC run_elevated tool (ROVER_ELEVATION_ENABLED).
    # 222 -> 223: max_tokens - output budget sent as max_tokens, so an upstream default cannot cut an answer (ROVER_MAX_TOKENS).
    # 223 -> 226: counsel_max_replans, counsel_tool_rounds, counsel_full_access_timeout - finite council caps + optional deadline under full access.
    assert len(Config.model_fields) == 226
    assert {
        "personal_space_enabled",
        "personal_space_state_path",
        "personal_space_interval_seconds",
        "personal_space_idle_minutes",
        "personal_space_daily_cap",
        "sentinel_alert_threshold",
        "sentinel_enqueue_threshold",
        "sentinel_note_threshold",
        "sentinel_llm_triage_threshold",
        "sentinel_llm_triage_enabled",
        "sentinel_consolidate_seconds",
        "sentinel_rule_propose_after",
        "sentinel_with_gateway",
        "sentinel_model",
        "sentinel_checkin_cooldown_seconds",
    } <= set(Config.model_fields)
    assert config.model
    assert isinstance(config.nollama_port, int)
    assert isinstance(config.presence_enabled, bool)
    assert isinstance(config.voice_wake_aliases, list)


def test_fresh_config_honors_current_environment(monkeypatch):
    from core.config import Config

    monkeypatch.setenv("ROVER_MODEL", "mock/mock")
    monkeypatch.setenv("ROVER_NOLLAMA_PORT", "8011")
    monkeypatch.setenv("ROVER_QUEUE_ENABLED", "0")
    fresh = Config()
    assert fresh.model == "mock/mock"
    assert fresh.nollama_port == 8011
    assert fresh.step_budget_full is False


def test_env_flag_legacy_semantics(monkeypatch):
    """``not in ("0", "false", "False")`` — including its quirks."""
    from core.config import Config

    for raw, expected in [
        ("1", True),
        ("0", False),
        ("false", False),
        ("False", False),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        ("2", True),
        ("", True),  # quirk: empty string is truthy, same as before
    ]:
        monkeypatch.setenv("ROVER_QUEUE_ENABLED", raw)
        assert Config().gateway_queue_enabled is expected, raw


def test_csv_settings_drop_blank_entries(monkeypatch):
    from core.config import Config

    monkeypatch.setenv("ROVER_VOICE_WAKE_ALIASES", " jervis , ,jarviss ,")
    assert Config().voice_wake_aliases == ["jervis", "jarviss"]
    monkeypatch.setenv("ROVER_WEB_ALLOWED_DOMAINS", "")
    assert Config().web_allowed_domains == []


def test_ack_mode_normalized(monkeypatch):
    from core.config import Config

    monkeypatch.setenv("ROVER_VOICE_ACK_MODE", "LIVE")
    assert Config().voice_ack_mode == "live"
    monkeypatch.setenv("ROVER_VOICE_ACK_MODE", "")
    assert Config().voice_ack_mode == "canned"


def test_non_prefixed_provider_keys_keep_exact_names(monkeypatch):
    from core.config import Config

    monkeypatch.setenv("GROQ_API_KEY", "real_key")
    monkeypatch.setenv("ROVER_GROQ_API_KEY", "must_be_ignored")
    fresh = Config()
    assert fresh.groq_api_key == "real_key"


def test_env_lookup_is_case_sensitive(monkeypatch):
    """The setting reads ``ROVER_MODEL``, and only that spelling names it.

    Two variables differing only in case can be set in one process on Linux and
    macOS, and are one variable on Windows, so the second half runs only where
    the platform can hold both. The first half is what makes it true everywhere:
    the field's alias is the upper-case name and the settings model is declared
    case-sensitive, which is the contract the lookup decodes from.
    """
    import os

    from core.config import Config

    assert Config.model_fields["model"].validation_alias == "ROVER_MODEL"
    assert Config.model_config.get("case_sensitive") is True

    monkeypatch.setenv("ROVER_MODEL", "mock/mock")
    if os.name != "nt":
        monkeypatch.setenv("rover_model", "must_be_ignored")
    assert Config().model == "mock/mock"


def test_ollama_base_url_reads_the_uppercase_env_name(monkeypatch):
    """The local endpoint is a documented ``ROVER_`` setting on every OS.

    Every other settings field names its environment variable explicitly. This
    one relied on pydantic's derived name, which is the lower-case field name
    when the settings model is case-sensitive. Windows hides that (its
    environment is case-insensitive), so a Linux runner ignored
    ``ROVER_OLLAMA_BASE_URL`` and called the default localhost:11434 instead.
    """
    from core.config import Config

    assert Config.model_fields["ollama_base_url"].validation_alias == "ROVER_OLLAMA_BASE_URL"

    monkeypatch.setenv("ROVER_OLLAMA_BASE_URL", "http://127.0.0.1:12345")
    assert Config().ollama_base_url == "http://127.0.0.1:12345"


def test_invalid_values_raise_validation_error(monkeypatch):
    import pydantic

    from core.config import Config

    monkeypatch.setenv("ROVER_NOLLAMA_PORT", "not-a-port")
    with pytest.raises(pydantic.ValidationError):
        Config()


def test_singleton_mutation_still_allowed_and_restorable():
    """Tests/tools flip knobs on the singleton; assignment keeps working."""
    from core.config import config

    old = config.step_budget_full
    try:
        config.step_budget_full = not old
        assert config.step_budget_full is (not old)
    finally:
        config.step_budget_full = old
