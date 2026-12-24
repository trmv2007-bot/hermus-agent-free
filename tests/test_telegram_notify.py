"""Telegram phone notifications in one step (roadmap item 17).

Covers ``core/telegram_setup.py``, the ``rover telegram`` CLI group, the
read-only channel notify-status route and the sentinel's Telegram notify path.
Every file write goes to ``tmp_path`` (``env_path`` or a monkeypatched
``default_env_path``) and every Telegram call is an injected fake: nothing here
reads or writes the repo's real ``.env``, reaches api.telegram.org, or uses a
real bot token.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core import telegram_setup as tg

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ("127.0.0.1", 52100)
LAN = ("192.168.7.44", 52144)

TOKEN = "123456789:AAHtest_token_for_unit_tests_only_1234"
OTHER_TOKEN = "987654321:ZZZanother_test_token_only_98765432"


def _update(chat_id, chat_type="private", date=100, message_id=1, **chat_extra):
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "date": date,
            "chat": {"id": chat_id, "type": chat_type, **chat_extra},
            "text": "hello",
        },
    }


def _fake_api(updates=None, *, me_username="rover_test_bot", me_reply=None, updates_reply=None):
    calls: list[tuple] = []

    def api(method, payload, token=None):
        calls.append((method, payload, token))
        if method == "getMe":
            if me_reply is not None:
                return me_reply
            return {"ok": True, "result": {"id": 1, "is_bot": True, "username": me_username}}
        if method == "getUpdates":
            if updates_reply is not None:
                return updates_reply
            return {"ok": True, "result": updates or []}
        return {"ok": False, "error_code": 404, "description": "Not Found"}

    return api, calls


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """No test inherits env tokens/chat ids or the module's last error."""
    tg.reset_state()
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr("core.config.config.telegram_bot_token", "", raising=False)
    monkeypatch.setattr("core.config.config.telegram_chat_id", "", raising=False)
    monkeypatch.setattr("core.config.config.gateway_api_token", None, raising=False)
    yield
    tg.reset_state()


# --------------------------------------------------------------------------- detect_chat_id
def test_detect_picks_most_recent_private_message():
    api, calls = _fake_api(
        [
            _update(111, "private", date=10, message_id=1),
            _update(-100999, "supergroup", date=50, message_id=2),
            _update(222, "private", date=40, message_id=3),
            _update(111, "private", date=30, message_id=4),
        ]
    )
    found = tg.detect_chat_id(TOKEN, api=api)
    assert found["ok"] is True
    assert found["chat_id"] == 222, "newest private message wins"
    assert found["chat_ids"] == [222, 111], "private chats only, newest first"
    assert found["chat_id_masked"] == "…22"
    assert calls[0][0] == "getUpdates"
    assert calls[0][2] == TOKEN
    assert "timeout" in calls[0][1]


def test_detect_accepts_edited_message_and_missing_chat_type():
    api, _ = _fake_api([{"update_id": 5, "edited_message": {"message_id": 7, "date": 99, "chat": {"id": 31337}}}])
    assert tg.detect_chat_id(TOKEN, api=api)["chat_id"] == 31337


def test_detect_with_no_messages_gives_the_plain_next_step():
    api, _ = _fake_api([])
    with pytest.raises(tg.TelegramSetupError) as excinfo:
        tg.detect_chat_id(TOKEN, api=api)
    message = str(excinfo.value)
    assert "No message yet" in message
    assert "send it any message" in message
    assert "run this again" in message
    assert TOKEN not in message


def test_detect_only_group_messages_explains_private_chat_needed():
    api, _ = _fake_api([_update(-100555, "supergroup")])
    with pytest.raises(tg.TelegramSetupError) as excinfo:
        tg.detect_chat_id(TOKEN, api=api)
    assert "private chat" in str(excinfo.value)


def test_detect_maps_rejected_token_and_network_failures_to_plain_words():
    api, _ = _fake_api()
    with pytest.raises(tg.TelegramSetupError) as excinfo:
        tg.detect_chat_id(TOKEN, api=lambda m, p, token=None: {"ok": False, "error_code": 401, "description": "Unauthorized"})
    assert "rejected the bot token" in str(excinfo.value) and "@BotFather" in str(excinfo.value)

    def boom(method, payload, token=None):
        raise OSError("network is down")

    with pytest.raises(tg.TelegramSetupError) as excinfo:
        tg.detect_chat_id(TOKEN, api=boom)
    assert "Could not reach Telegram" in str(excinfo.value)

    with pytest.raises(tg.TelegramSetupError):
        tg.detect_chat_id("not-a-token", api=api)
    assert api is not None


# --------------------------------------------------------------------------- validation
@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "abc",
        "123456789",
        "123456789:" + "A" * 10,  # too short for a bot token
        TOKEN + "\n",
        TOKEN + "\nROVER_ADMIN=1",
        TOKEN + "\r\nINJECT=1",
        "123456789:AAH test token with spaces 1234567890",
        TOKEN + "\x00",
        "１２３４５６７８９:" + "A" * 30,  # non-ASCII digits are not a Telegram token
    ],
)
def test_validate_token_rejects_bad_shapes_and_injection(bad_token):
    with pytest.raises(tg.TelegramSetupError):
        tg.validate_token(bad_token)


def test_validate_token_accepts_a_real_shape_and_returns_it_unchanged():
    assert tg.validate_token(TOKEN) == TOKEN


@pytest.mark.parametrize(
    "bad_chat",
    [
        "",
        "abc",
        "123\n456",
        "123\r\nROVER_ADMIN=1",
        "123 456",
        "@ab",
        "@chan nel",
        "123\x00",
        "9" * 30,
    ],
)
def test_normalize_chat_id_rejects_junk_and_injection(bad_chat):
    with pytest.raises(tg.TelegramSetupError):
        tg.normalize_chat_id(bad_chat)


def test_normalize_chat_id_accepts_numbers_groups_and_channels():
    assert tg.normalize_chat_id(123456) == "123456"
    assert tg.normalize_chat_id(-1001234567890) == "-1001234567890"
    assert tg.normalize_chat_id("@my_channel") == "@my_channel"
    assert tg.normalize_chat_id("-42") == "-42"
    with pytest.raises(tg.TelegramSetupError):
        tg.normalize_chat_id(True)


def test_mask_chat_id_never_shows_the_full_value():
    assert tg.mask_chat_id(424242) == "…42"
    assert tg.mask_chat_id("-1001234567890") == "…90"
    masked = tg.mask_chat_id("@my_channel")
    assert masked.startswith("@") and "my_channel" not in masked
    assert tg.mask_chat_id("") == ""


# --------------------------------------------------------------------------- save_notify_config
def test_save_creates_new_file_with_both_keys_lf_and_no_secret_in_result(tmp_path):
    path = tmp_path / ".env"
    result = tg.save_notify_config(TOKEN, 424242, env_path=path)
    raw = path.read_bytes()
    assert raw == f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID=424242\n".encode("utf-8")
    assert b"\r" not in raw
    assert result["ok"] is True and result["keys"] == ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
    assert result["added"] == ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"] and result["updated"] == []
    assert result["chat_id_masked"] == "…42"
    assert TOKEN not in json.dumps(result) and "424242" not in json.dumps(result)


def test_save_preserves_comments_and_order_and_replaces_in_place(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# my settings\n"
        "ROVER_MODEL=ollama/llama3.1:8b\n"
        "\n"
        "# telegram below\n"
        f"export TELEGRAM_BOT_TOKEN={OTHER_TOKEN}\n"
        "OPENROUTER_API_KEY=placeholder\n"
        "# trailing comment\n",
        encoding="utf-8",
    )
    result = tg.save_notify_config(TOKEN, "@my_channel", env_path=path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[:4] == ["# my settings", "ROVER_MODEL=ollama/llama3.1:8b", "", "# telegram below"]
    assert lines[4] == f"export TELEGRAM_BOT_TOKEN={TOKEN}", "existing key replaced in place, export prefix kept"
    assert lines[5] == "OPENROUTER_API_KEY=placeholder"
    assert lines[6] == "# trailing comment"
    assert lines[7] == "TELEGRAM_CHAT_ID=@my_channel", "missing key appended at the end"
    assert result["added"] == ["TELEGRAM_CHAT_ID"] and result["updated"] == ["TELEGRAM_BOT_TOKEN"]
    assert TOKEN not in json.dumps(result)


def test_save_drops_duplicate_existing_keys_and_never_duplicates(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "TELEGRAM_CHAT_ID=111\n"
        "KEEP=1\n"
        "TELEGRAM_CHAT_ID=222\n"
        "TELEGRAM_BOT_TOKEN=old\n",
        encoding="utf-8",
    )
    tg.save_notify_config(TOKEN, 333, env_path=path)
    text = path.read_text(encoding="utf-8")
    assert text.splitlines() == ["TELEGRAM_CHAT_ID=333", "KEEP=1", f"TELEGRAM_BOT_TOKEN={TOKEN}"]
    assert text.count("TELEGRAM_CHAT_ID=") == 1
    tg.save_notify_config(TOKEN, 333, env_path=path)
    again = path.read_text(encoding="utf-8")
    assert again == text, "saving twice is idempotent"
    assert again.count("TELEGRAM_BOT_TOKEN=") == 1 and again.count("TELEGRAM_CHAT_ID=") == 1


def test_save_normalises_crlf_to_lf_and_keeps_other_lines(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(b"A=1\r\n# note\r\nB=2\r\n")
    tg.save_notify_config(TOKEN, 555, env_path=path)
    raw = path.read_bytes()
    assert b"\r" not in raw
    lines = raw.decode("utf-8").splitlines()
    assert lines[:3] == ["A=1", "# note", "B=2"]
    assert lines[3:] == [f"TELEGRAM_BOT_TOKEN={TOKEN}", "TELEGRAM_CHAT_ID=555"]


def test_save_is_atomic_existing_file_intact_on_failure(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    original = "# keep\nSOME_KEY=value\n"
    path.write_text(original, encoding="utf-8")

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(tg, "atomic_write_text", boom)
    with pytest.raises(tg.TelegramSetupError) as excinfo:
        tg.save_notify_config(TOKEN, 424242, env_path=path)
    assert "Could not write" in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)
    assert path.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env"], "no temp file left behind"


def test_save_rejects_injection_and_leaves_existing_file_untouched(tmp_path):
    path = tmp_path / ".env"
    original = "A=1\n"
    path.write_text(original, encoding="utf-8")
    with pytest.raises(tg.TelegramSetupError):
        tg.save_notify_config(TOKEN + "\nROVER_ADMIN=1", 424242, env_path=path)
    with pytest.raises(tg.TelegramSetupError):
        tg.save_notify_config(TOKEN, "424242\nROVER_ADMIN=1", env_path=path)
    with pytest.raises(tg.TelegramSetupError):
        tg.save_notify_config("bad", 424242, env_path=path)
    assert path.read_text(encoding="utf-8") == original


# --------------------------------------------------------------------------- notify_status
def test_status_not_configured_does_no_network_and_reveals_nothing(monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("notify_status must not touch the network")

    monkeypatch.setattr("gateway.channels.telegram_api", no_network)
    status = tg.notify_status()
    assert status["configured"] is False
    assert status["token_set"] is False and status["chat_id_set"] is False
    assert status["sentinel_telegram"] is False
    assert status["chat_id_masked"] == ""
    assert set(status) <= {
        "configured",
        "token_set",
        "chat_id_set",
        "chat_id_masked",
        "sentinel_telegram",
        "env_file_exists",
        "bot_username",
        "last_error",
    }


def test_status_token_only_is_not_configured(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    status = tg.notify_status()
    assert status["token_set"] is True and status["chat_id_set"] is False
    assert status["configured"] is False and status["sentinel_telegram"] is False
    assert TOKEN not in json.dumps(status)


def test_status_configured_masks_chat_and_never_contains_the_token(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr("core.config.config.telegram_chat_id", "987654321", raising=False)
    status = tg.notify_status()
    assert status["configured"] is True and status["sentinel_telegram"] is True
    assert status["chat_id_masked"] == "…21"
    blob = json.dumps(status)
    assert TOKEN not in blob and "987654321" not in blob


def test_config_reads_telegram_chat_id_alias(monkeypatch):
    from core.config import Config

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "424242")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    fresh = Config()
    assert fresh.telegram_chat_id == "424242"
    assert fresh.telegram_bot_token == TOKEN
    from gateway.channels import get_telegram_chat_id

    assert get_telegram_chat_id() == "424242"


# --------------------------------------------------------------------------- send_test
def test_send_test_success_uses_injected_sender_and_hides_chat():
    sent = []

    def fake_send(chat_id, text, token=None):
        sent.append((chat_id, text, token))
        return {"ok": True, "result": {"message_id": 9}}

    result = tg.send_test(TOKEN, 424242, send=fake_send)
    assert result["ok"] is True
    assert "check your phone" in result["message"]
    assert result["chat_id_masked"] == "…42"
    assert TOKEN not in json.dumps(result) and "424242" not in json.dumps(result)
    assert sent == [("424242", sent[0][1], TOKEN)]
    assert "Rover" in sent[0][1]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"ok": False, "error_code": 401, "description": "Unauthorized"}, "rejected the bot token"),
        ({"ok": False, "error_code": 404, "description": "Not Found"}, "rejected the bot token"),
        ({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}, "blocked"),
        ({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}, "could not find that chat"),
        ({"ok": False, "error_code": 400, "description": "Bad Request: chat_id is empty"}, "could not find that chat"),
        ({"ok": False, "error_code": 409, "description": "Conflict: can't use getUpdates method while webhook is active"}, "webhook"),
        ({"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 5"}, "rate-limiting"),
        ({"ok": False, "error": "HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded"}, "Could not reach Telegram"),
        ({"ok": False, "error": "TELEGRAM_BOT_TOKEN not set"}, "No bot token"),
        ({"ok": False, "error_code": 400, "description": "Bad Request: something else"}, "rejected the request"),
    ],
)
def test_send_test_maps_telegram_errors_to_plain_words(reply, expected):
    result = tg.send_test(TOKEN, 424242, send=lambda chat_id, text, token=None: reply)
    assert result["ok"] is False
    assert expected in result["error"]
    assert TOKEN not in json.dumps(result)


def test_send_test_wraps_transport_exception_without_leaking_token():
    def boom(chat_id, text, token=None):
        raise ConnectionError(f"failed posting to https://api.telegram.org/bot{token}/sendMessage")

    result = tg.send_test(TOKEN, 424242, send=boom)
    assert result["ok"] is False
    assert result["error"] == "Could not reach Telegram. Check your internet connection and try again."
    assert TOKEN not in json.dumps(result)


def test_send_test_with_bad_inputs_returns_plain_error_and_calls_nothing():
    called = []
    result = tg.send_test("bad token", 424242, send=lambda *a, **k: called.append(1) or {"ok": True})
    assert result["ok"] is False and "bot token" in result["error"]
    assert called == []


# --------------------------------------------------------------------------- setup orchestration
def test_setup_detects_chat_saves_and_tests(tmp_path):
    path = tmp_path / ".env"
    api, calls = _fake_api([_update(777001, "private", date=5, message_id=1)])
    sent = []

    def fake_send(chat_id, text, token=None):
        sent.append((chat_id, text, token))
        return {"ok": True}

    result = tg.setup(TOKEN, api=api, env_path=path, send=fake_send)
    assert result["ok"] is True and result["saved"] is True
    assert result["chat_id_detected"] is True
    assert result["chat_id_masked"] == "…01"
    assert result["bot_username"] == "rover_test_bot"
    assert result["tested"] is True and result["test"]["ok"] is True
    assert result["added"] == ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
    assert result["restart_hint"] == tg.RESTART_HINT
    assert [c[0] for c in calls] == ["getMe", "getUpdates"]
    assert sent[0][0] == "777001" and sent[0][2] == TOKEN
    assert path.read_text(encoding="utf-8") == f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID=777001\n"
    blob = json.dumps(result)
    assert TOKEN not in blob and "777001" not in blob


def test_setup_with_explicit_chat_id_needs_no_getupdates(tmp_path):
    path = tmp_path / ".env"
    api, calls = _fake_api([])
    sent = []
    result = tg.setup(
        TOKEN,
        -100999,
        api=api,
        env_path=path,
        send=lambda chat_id, text, token=None: (sent.append(chat_id), {"ok": True})[1],
    )
    assert result["ok"] is True and result["chat_id_detected"] is False
    assert [c[0] for c in calls] == ["getMe"], "no getUpdates when a chat id is given"
    assert sent == ["-100999"]
    assert "TELEGRAM_CHAT_ID=-100999" in path.read_text(encoding="utf-8")


def test_setup_no_test_saves_without_sending(tmp_path):
    path = tmp_path / ".env"
    api, _ = _fake_api()

    def must_not_send(*args, **kwargs):
        raise AssertionError("send must not be called with test=False")

    result = tg.setup(TOKEN, 424242, api=api, env_path=path, send=must_not_send, test=False)
    assert result["ok"] is True and result["saved"] is True
    assert result["tested"] is False and result["test"] is None
    assert path.is_file()


def test_setup_rejected_token_writes_nothing(tmp_path):
    path = tmp_path / ".env"
    api, _ = _fake_api(me_reply={"ok": False, "error_code": 401, "description": "Unauthorized"})
    result = tg.setup(TOKEN, 424242, api=api, env_path=path, send=lambda *a, **k: {"ok": True})
    assert result["ok"] is False and "saved" not in result
    assert "rejected the bot token" in result["error"]
    assert not path.exists()
    assert TOKEN not in json.dumps(result)


def test_setup_no_message_yet_writes_nothing_and_explains(tmp_path):
    path = tmp_path / ".env"
    api, _ = _fake_api([])
    result = tg.setup(TOKEN, api=api, env_path=path, send=lambda *a, **k: {"ok": True})
    assert result["ok"] is False and "saved" not in result
    assert "No message yet" in result["error"]
    assert not path.exists()


def test_setup_send_failure_keeps_saved_config_and_reports_plainly(tmp_path):
    path = tmp_path / ".env"
    api, _ = _fake_api()
    result = tg.setup(
        TOKEN,
        424242,
        api=api,
        env_path=path,
        send=lambda chat_id, text, token=None: {"ok": False, "error_code": 403, "description": "bot was blocked"},
    )
    assert result["ok"] is False
    assert result["saved"] is True
    assert result["tested"] is True
    assert "blocked" in result["error"]
    assert result["restart_required"] is True
    assert path.is_file(), "the settings were saved before the test send failed"
    assert TOKEN not in json.dumps(result)


def test_setup_without_token_is_refused_before_any_call(tmp_path):
    path = tmp_path / ".env"
    api, calls = _fake_api()
    result = tg.setup(None, api=api, env_path=path)
    assert result["ok"] is False and "No bot token" in result["error"]
    assert calls == [] and not path.exists()


def test_setup_network_failure_on_getme_is_plain_and_writes_nothing(tmp_path):
    path = tmp_path / ".env"

    def boom(method, payload, token=None):
        raise TimeoutError(f"timeout calling /bot{token}/getMe")

    result = tg.setup(TOKEN, 424242, api=boom, env_path=path, send=lambda *a, **k: {"ok": True})
    assert result["ok"] is False and "Could not reach Telegram" in result["error"]
    assert not path.exists()
    assert TOKEN not in json.dumps(result)


def test_setup_uses_injected_defaults_when_not_passed(tmp_path, monkeypatch):
    """The CLI calls setup(token, chat_id) with no api/send; defaults are injectable."""
    path = tmp_path / ".env"
    api, calls = _fake_api()
    sent = []
    monkeypatch.setattr(tg, "default_env_path", lambda: path)
    monkeypatch.setattr(tg, "_default_api", api)
    monkeypatch.setattr(tg, "_default_send", lambda chat_id, text, token=None: (sent.append(chat_id), {"ok": True})[1])
    result = tg.setup(TOKEN, 424242)
    assert result["ok"] is True and result["env_path"] == str(path)
    assert [c[0] for c in calls] == ["getMe"]
    assert sent == ["424242"]


# --------------------------------------------------------------------------- CLI
def _ctx():
    from rover_cli import build_parser

    parser = build_parser()
    return type("Ctx", (), {"parser": parser})(), parser


def test_cli_telegram_is_registered_under_developers_not_the_first_section():
    from rover_cli import COMMANDS, build_parser

    assert "telegram" in COMMANDS
    text = build_parser().format_help()
    first = text.split("Start here:", 1)[1].split("Developers -", 1)[0]
    assert "telegram" not in first, "telegram stays out of the three normal commands"
    assert "  telegram " in text.split("Developers -", 1)[1]
    parser = build_parser()
    assert parser.parse_args(["telegram"]).telegram_action is None
    assert parser.parse_args(["telegram", "status"]).telegram_action == "status"
    setup_args = parser.parse_args(["telegram", "setup", "--token", "x", "--chat-id", "42", "--no-test"])
    assert setup_args.telegram_action == "setup" and setup_args.token == "x"
    assert setup_args.chat_id == "42" and setup_args.no_test is True
    assert parser.parse_args(["telegram", "test"]).telegram_action == "test"


def test_cli_status_not_set_up_prints_next_step(capsys):
    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    assert _run_telegram(parser.parse_args(["telegram", "status"]), ctx) == 0
    out = capsys.readouterr().out
    assert "Phone notifications: not set up." in out
    assert "rover telegram setup --token <token from @BotFather>" in out


def test_cli_status_token_only_says_message_the_bot(capsys, monkeypatch):
    from rover_cli.g_channels import _run_telegram

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    ctx, parser = _ctx()
    assert _run_telegram(parser.parse_args(["telegram", "status"]), ctx) == 0
    out = capsys.readouterr().out
    assert "bot token is saved" in out and "rover telegram setup" in out
    assert TOKEN not in out


def test_cli_status_configured_prints_on_and_masks(capsys, monkeypatch):
    from rover_cli.g_channels import _run_telegram

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr("core.config.config.telegram_chat_id", "987654321", raising=False)
    ctx, parser = _ctx()
    assert _run_telegram(parser.parse_args(["telegram", "status"]), ctx) == 0
    out = capsys.readouterr().out
    assert "Phone notifications: on." in out and "…21" in out
    assert TOKEN not in out and "987654321" not in out


def test_cli_setup_end_to_end_with_fake_telegram(tmp_path, monkeypatch, capsys):
    env_path = tmp_path / ".env"
    env_path.write_text("# existing\nROVER_MODEL=mock/mock\n", encoding="utf-8")
    monkeypatch.setattr(tg, "default_env_path", lambda: env_path)
    api, calls = _fake_api([_update(555777, "private", date=3, message_id=1)])
    sent = []
    monkeypatch.setattr(tg, "_default_api", api)
    monkeypatch.setattr(tg, "_default_send", lambda chat_id, text, token=None: (sent.append(chat_id), {"ok": True})[1])

    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    rc = _run_telegram(parser.parse_args(["telegram", "setup", "--token", TOKEN]), ctx)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Saved TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID" in out
    assert "@rover_test_bot" in out
    assert "Found your chat: …77" in out
    assert "Test message sent" in out and "Restart Rover" in out
    assert TOKEN not in out and "555777" not in out
    assert [c[0] for c in calls] == ["getMe", "getUpdates"]
    assert sent == ["555777"]
    text = env_path.read_text(encoding="utf-8")
    assert text.splitlines() == ["# existing", "ROVER_MODEL=mock/mock", f"TELEGRAM_BOT_TOKEN={TOKEN}", "TELEGRAM_CHAT_ID=555777"]


def test_cli_setup_no_test_says_skipped(tmp_path, monkeypatch, capsys):
    env_path = tmp_path / ".env"
    monkeypatch.setattr(tg, "default_env_path", lambda: env_path)
    api, _ = _fake_api()
    monkeypatch.setattr(tg, "_default_api", api)
    monkeypatch.setattr(tg, "_default_send", lambda *a, **k: pytest.fail("must not send with --no-test"))

    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    rc = _run_telegram(parser.parse_args(["telegram", "setup", "--token", TOKEN, "--chat-id", "424242", "--no-test"]), ctx)
    out = capsys.readouterr().out
    assert rc == 0 and "Test message skipped" in out and "Restart Rover" in out
    assert env_path.is_file()


def test_cli_setup_without_token_reads_env_and_never_echoes_it(tmp_path, monkeypatch, capsys):
    env_path = tmp_path / ".env"
    monkeypatch.setattr(tg, "default_env_path", lambda: env_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    api, calls = _fake_api([_update(4242, "private", date=1, message_id=1)])
    monkeypatch.setattr(tg, "_default_api", api)
    monkeypatch.setattr(tg, "_default_send", lambda chat_id, text, token=None: {"ok": True})

    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    rc = _run_telegram(parser.parse_args(["telegram", "setup"]), ctx)
    out = capsys.readouterr().out
    assert rc == 0
    assert calls[0][2] == TOKEN, "the token from the environment is used"
    assert TOKEN not in out
    assert "TELEGRAM_BOT_TOKEN=" in env_path.read_text(encoding="utf-8")


def test_cli_setup_without_token_at_all_prints_next_step(capsys):
    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    rc = _run_telegram(parser.parse_args(["telegram", "setup"]), ctx)
    out = capsys.readouterr().out
    assert rc == 1
    assert "no bot token" in out.lower() and "@BotFather" in out


def test_cli_setup_failure_prints_plain_error_and_nonzero(tmp_path, monkeypatch, capsys):
    env_path = tmp_path / ".env"
    monkeypatch.setattr(tg, "default_env_path", lambda: env_path)
    api, _ = _fake_api(me_reply={"ok": False, "error_code": 401, "description": "Unauthorized"})
    monkeypatch.setattr(tg, "_default_api", api)
    monkeypatch.setattr(tg, "_default_send", lambda *a, **k: {"ok": True})

    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    rc = _run_telegram(parser.parse_args(["telegram", "setup", "--token", TOKEN, "--chat-id", "42"]), ctx)
    out = capsys.readouterr().out
    assert rc == 1
    assert "Not set up" in out and "rejected the bot token" in out
    assert not env_path.exists() and TOKEN not in out


def test_cli_test_not_configured(capsys, monkeypatch):
    from rover_cli.g_channels import _run_telegram

    monkeypatch.setattr("gateway.channels.get_telegram_token", lambda: None)
    monkeypatch.setattr("gateway.channels.get_telegram_chat_id", lambda: "")
    ctx, parser = _ctx()
    rc = _run_telegram(parser.parse_args(["telegram", "test"]), ctx)
    out = capsys.readouterr().out
    assert rc == 1 and "not set up yet" in out and "@BotFather" in out


def test_cli_test_success_and_failure(capsys, monkeypatch):
    from rover_cli.g_channels import _run_telegram

    monkeypatch.setattr("gateway.channels.get_telegram_token", lambda: TOKEN)
    monkeypatch.setattr("gateway.channels.get_telegram_chat_id", lambda: "424242")
    monkeypatch.setattr(tg, "_default_send", lambda chat_id, text, token=None: {"ok": True, "result": {}})
    ctx, parser = _ctx()
    rc = _run_telegram(parser.parse_args(["telegram", "test"]), ctx)
    out = capsys.readouterr().out
    assert rc == 0 and "Test message sent" in out and TOKEN not in out

    monkeypatch.setattr(
        tg,
        "_default_send",
        lambda chat_id, text, token=None: {"ok": False, "error_code": 400, "description": "chat not found"},
    )
    rc = _run_telegram(parser.parse_args(["telegram", "test"]), ctx)
    out = capsys.readouterr().out
    assert rc == 1 and "Test failed" in out and "could not find that chat" in out and TOKEN not in out


def test_cli_bare_telegram_shows_help_and_returns_zero():
    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    with pytest.raises(SystemExit) as excinfo:
        _run_telegram(parser.parse_args(["telegram"]), ctx)
    assert excinfo.value.code == 0


def test_cli_status_never_writes_the_env_file(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    monkeypatch.setattr(tg, "default_env_path", lambda: env_path)
    from rover_cli.g_channels import _run_telegram

    ctx, parser = _ctx()
    assert _run_telegram(parser.parse_args(["telegram", "status"]), ctx) == 0
    assert not env_path.exists(), "status is read-only"


# --------------------------------------------------------------------------- gateway route
def _client(peer=LOCAL):
    from gateway.gateway import app

    return TestClient(app, client=peer)


def test_notify_status_route_reports_without_secrets(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr("core.config.config.telegram_chat_id", "987654321", raising=False)
    response = _client().get("/channels/notify-status")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is True and body["sentinel_telegram"] is True
    assert body["token_set"] is True and body["chat_id_set"] is True
    assert body["chat_id_masked"] == "…21"
    text = response.text
    assert TOKEN not in text and "987654321" not in text
    assert "token" not in {k for k in body if "masked" not in k and k != "token_set"}, "no secret fields"


def test_notify_status_route_default_is_not_configured():
    response = _client().get("/channels/notify-status")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is False and body["sentinel_telegram"] is False
    assert body["token_set"] is False and body["chat_id_set"] is False


def test_channels_status_includes_notify_summary(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr("core.config.config.telegram_chat_id", "987654321", raising=False)
    response = _client().get("/channels/status")
    assert response.status_code == 200
    body = response.json()
    assert body["notify"]["configured"] is True
    assert TOKEN not in response.text and "987654321" not in response.text


def test_notify_status_route_is_gated_like_the_rest_of_the_control_plane(monkeypatch):
    refused = _client(peer=LAN).get("/channels/notify-status")
    assert refused.status_code == 403

    monkeypatch.setenv("ROVER_GATEWAY_TOKEN", "notify-route-token")
    assert _client(peer=LAN).get("/channels/notify-status").status_code == 401
    ok = _client(peer=LAN).get("/channels/notify-status", headers={"X-Rover-Token": "notify-route-token"})
    assert ok.status_code == 200


def test_notify_status_route_never_calls_telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr("core.config.config.telegram_chat_id", "987654321", raising=False)

    def no_network(*args, **kwargs):
        raise AssertionError("the notify-status route must not touch the network")

    monkeypatch.setattr("gateway.channels.requests.post", no_network)
    assert _client().get("/channels/notify-status").status_code == 200


def test_no_http_route_writes_the_env_file():
    """Configuration is CLI-only: no routes_channels handler touches telegram_setup.save/setup."""
    source = (ROOT / "gateway" / "routes_channels.py").read_text(encoding="utf-8")
    for banned in ("save_notify_config", "telegram_setup.setup", "from core.telegram_setup import setup"):
        assert banned not in source, f"routes_channels.py must not call {banned}"
    tree = __import__("ast").parse(source)
    imported = set()
    for node in __import__("ast").walk(tree):
        if isinstance(node, __import__("ast").ImportFrom) and node.module:
            imported.update(alias.name for alias in node.names)
    assert "notify_status" in imported


# --------------------------------------------------------------------------- sentinel
def _sentinel(tmp_path, monkeypatch):
    from core.config import config
    from core.sentinel import Sentinel

    # resolve_path is a method on the Config class; patch it there (same approach
    # as tests/test_sentinel_extras.py) so alerts land under tmp_path, not data/.
    monkeypatch.setattr(type(config), "resolve_path", lambda self, p: tmp_path / p)
    return Sentinel(notify=lambda text, severity: {"ok": True}, use_llm_triage=False)


def test_sentinel_notify_uses_telegram_when_token_and_chat_are_set(tmp_path, monkeypatch):
    from gateway import channels

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "424242")
    sent = []

    def fake_send(chat_id, text, token=None, **kwargs):
        sent.append((chat_id, text, token))
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(channels, "telegram_send_message", fake_send)
    result = _sentinel(tmp_path, monkeypatch)._default_notify("checkpoint disk nearly full", "critical")
    assert result["ok"] is True and result["channel"] == "telegram"
    assert result["logged"] is True
    assert len(sent) == 1
    chat_id, text, token = sent[0]
    assert chat_id == "424242" and token == TOKEN
    assert "checkpoint disk nearly full" in text and "critical" in text
    alerts = tmp_path / "data" / "sentinel" / "alerts.jsonl"
    assert alerts.is_file(), "local alerts.jsonl is always written too"


def test_sentinel_notify_reads_chat_id_from_config_when_env_missing(tmp_path, monkeypatch):
    from core.config import config
    from gateway import channels

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr(config, "telegram_chat_id", "515151", raising=False)
    sent = []
    monkeypatch.setattr(channels, "telegram_send_message", lambda chat_id, text, token=None, **k: sent.append(chat_id) or {"ok": True})
    result = _sentinel(tmp_path, monkeypatch)._default_notify("hello", "info")
    assert result["channel"] == "telegram" and sent == ["515151"]


def test_sentinel_notify_falls_back_to_local_when_telegram_not_configured(tmp_path, monkeypatch):
    import shutil

    from gateway import channels

    def must_not_send(*args, **kwargs):
        raise AssertionError("telegram must not be called without token + chat id")

    monkeypatch.setattr(channels, "telegram_send_message", must_not_send)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    result = _sentinel(tmp_path, monkeypatch)._default_notify("note only", "info")
    assert result["ok"] is True and result["channel"] == "alerts.jsonl"
    assert (tmp_path / "data" / "sentinel" / "alerts.jsonl").is_file()


def test_sentinel_notify_falls_back_when_only_token_is_set(tmp_path, monkeypatch):
    from gateway import channels

    def must_not_send(*args, **kwargs):
        raise AssertionError("telegram needs a chat id as well as a token")

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr(channels, "telegram_send_message", must_not_send)
    result = _sentinel(tmp_path, monkeypatch)._default_notify("note only", "info")
    assert result["channel"] == "alerts.jsonl"
