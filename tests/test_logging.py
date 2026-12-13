"""Foundation: central structured logging (core/log.py)."""

import io
import json
import logging

from core.log import bind_request_id, get_logger, setup_logging


def test_get_logger_returns_cato_hierarchy():
    assert get_logger("core.agent").name == "cato.core.agent"
    assert get_logger("cato.core.agent").name == "cato.core.agent"
    assert get_logger("cato").name == "cato"


def test_setup_logging_is_idempotent_and_respects_level():
    setup_logging(level="WARNING")
    try:
        assert logging.getLogger("cato").getEffectiveLevel() == logging.WARNING
        setup_logging(level="WARNING")
        assert len(logging.getLogger("cato").handlers) == 1
    finally:
        setup_logging(level="INFO")


def test_text_format_includes_name_and_message():
    stream = io.StringIO()
    setup_logging(level="INFO", stream=stream)
    try:
        get_logger("test.mod").info("hello world")
        out = stream.getvalue()
        assert "cato.test.mod" in out
        assert "hello world" in out
        assert "INFO" in out
    finally:
        setup_logging(level="INFO")


def test_json_format_emits_single_line_records():
    stream = io.StringIO()
    setup_logging(level="INFO", fmt="json", stream=stream)
    try:
        get_logger("test.mod").warning("watch out")
        payload = json.loads(stream.getvalue().strip())
        assert payload["level"] == "WARNING"
        assert payload["logger"] == "cato.test.mod"
        assert payload["msg"] == "watch out"
        assert "ts" in payload
    finally:
        setup_logging(level="INFO")


def test_bind_request_id_renders_on_records():
    stream = io.StringIO()
    setup_logging(level="INFO", stream=stream)
    try:
        with bind_request_id("run_123"):
            get_logger("test.mod").info("correlated")
        out = stream.getvalue()
        assert "req=run_123" in out
    finally:
        setup_logging(level="INFO")


def test_log_level_reads_env(monkeypatch):
    import core.log as logmod

    monkeypatch.setattr(logmod, "_configured", False)
    monkeypatch.setenv("CATO_LOG_LEVEL", "ERROR")
    get_logger("env.check")
    try:
        assert logging.getLogger("cato").getEffectiveLevel() == logging.ERROR
    finally:
        monkeypatch.setattr(logmod, "_configured", False)
        setup_logging(level="INFO")
