"""Telegram phone notifications in one step (roadmap item 17).

The sentinel already pushes alerts to Telegram when a bot token and a chat id
are configured, but nothing helped a person get those two values in place.
This module is the whole path, with no network calls outside the Telegram Bot
API and no writes unless ``save_notify_config`` / ``setup`` is called:

* ``detect_chat_id``  - ask Telegram ``getUpdates`` for the most recent private
  message to the bot, so the owner only has to message their bot once.
* ``save_notify_config`` - write ``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_CHAT_ID``
  into the repo-local ``.env`` (or a caller-supplied path), preserving every
  other line and comment, replacing keys in place, writing atomically with LF.
* ``send_test``       - send one test message and translate Telegram's errors
  into plain words.
* ``notify_status``   - read-only summary for CLI and the gateway; never does
  network I/O and never reveals the token (or the full chat id).
* ``setup``           - validate -> detect chat id if missing -> save -> test.

Nothing here ever logs, returns or prints the token value.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable

from core.atomic_io import atomic_write_text

TOKEN_KEY = "TELEGRAM_BOT_TOKEN"
CHAT_ID_KEY = "TELEGRAM_CHAT_ID"

#: Printed after a successful save: an already-running gateway/sentinel keeps
#: the environment it started with, so it must be restarted to pick up `.env`.
RESTART_HINT = "Restart Rover (rover stop, then rover) for phone notifications to start."

# Telegram tokens look like ``123456789:AAH...`` (digits, colon, base64url-ish
# secret). The shape check is deliberately loose on length but strict on
# characters: no whitespace, no newlines, nothing that could inject a line.
# ``re.ASCII`` matters: without it ``\d`` also matches Unicode digits such as
# fullwidth ``１２３``, which Telegram would never accept.
_TOKEN_RE = re.compile(r"^\d{3,}:[A-Za-z0-9_-]{20,}$", re.ASCII)
# Private/group chat ids are integers (groups/channels are negative, often
# ``-100…``); public channels can be addressed as ``@name``.
_CHAT_ID_RE = re.compile(r"^(?:-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{2,31})$", re.ASCII)

_NETWORK_ERROR = "Could not reach Telegram. Check your internet connection and try again."
_TOKEN_ERROR = "Telegram rejected the bot token. Check the token from @BotFather."
_NO_MESSAGE_ERROR = "No message yet — open Telegram, find your bot, send it any message, then run this again."
_NOT_PRIVATE_ERROR = "Rover only sends notifications in a private chat. Open Telegram, message your bot directly, then run this again."

#: The most recent failure / bot username seen by a test or setup in this
#: process. Read by ``notify_status``; never contains a token or full chat id.
_STATE: dict[str, Any] = {"last_error": None, "bot_username": None}


class TelegramSetupError(ValueError):
    """A plain-language setup problem safe to show the person."""


def reset_state() -> None:
    """Forget the in-process last error / bot username (used by tests)."""
    _STATE["last_error"] = None
    _STATE["bot_username"] = None


# --------------------------------------------------------------------------- defaults
def default_env_path() -> Path:
    """The repo-local ``.env`` that ``core.config`` loads at import time."""
    return Path(__file__).resolve().parent.parent / ".env"


def _default_api(method: str, payload: dict, token: str | None = None) -> dict:
    from gateway.channels import telegram_api

    return telegram_api(method, payload, token=token)


def _default_send(chat_id: str, text: str, token: str | None = None) -> dict:
    from gateway.channels import telegram_send_message

    return telegram_send_message(chat_id, text, token=token)


def _current_token() -> str:
    from gateway.channels import get_telegram_token

    return str(get_telegram_token() or "")


def _current_chat_id() -> str:
    from gateway.channels import get_telegram_chat_id

    return str(get_telegram_chat_id() or "")


# --------------------------------------------------------------------------- validation
def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_token(token: Any) -> str:
    """Return the token unchanged, or raise with a plain explanation."""
    if not isinstance(token, str) or not token:
        raise TelegramSetupError("No bot token. Copy the token from @BotFather and pass it with --token.")
    if _has_control(token) or any(ch.isspace() for ch in token):
        raise TelegramSetupError("That does not look like a Telegram bot token (it must not contain spaces or line breaks).")
    if len(token) > 256 or not _TOKEN_RE.match(token):
        raise TelegramSetupError(
            "That does not look like a Telegram bot token. Copy the token from @BotFather (it looks like 123456789:AA...)."
        )
    return token


def normalize_chat_id(chat_id: Any) -> str:
    """Return the chat id as text (``123`` / ``-100…`` / ``@channel``)."""
    if isinstance(chat_id, bool):
        raise TelegramSetupError("That does not look like a Telegram chat id.")
    if isinstance(chat_id, int):
        text = str(chat_id)
        if not _CHAT_ID_RE.match(text):
            raise TelegramSetupError("That does not look like a Telegram chat id.")
        return text
    if not isinstance(chat_id, str) or not chat_id:
        raise TelegramSetupError(
            "No chat id. Send your bot a message in Telegram and let Rover find it, or pass a number like 123456789."
        )
    if _has_control(chat_id) or any(ch.isspace() for ch in chat_id):
        raise TelegramSetupError("That does not look like a Telegram chat id (it must not contain spaces or line breaks).")
    if len(chat_id) > 40 or not _CHAT_ID_RE.match(chat_id):
        raise TelegramSetupError(
            "That does not look like a Telegram chat id. Use a number like 123456789, or @yourchannel."
        )
    return chat_id


def mask_chat_id(chat_id: Any) -> str:
    """Show only the tail of a chat id so status never reveals it fully."""
    text = str(chat_id or "")
    if not text:
        return ""
    if text.startswith("@"):
        return text[:2] + "…" if len(text) <= 4 else text[:2] + "…" + text[-1]
    tail = text[-2:] if len(text) >= 2 else text
    return "…" + tail


# --------------------------------------------------------------------------- error words
def _network_error(exc: BaseException) -> str:
    return _NETWORK_ERROR


def _telegram_error(data: dict) -> str:
    """Translate a Telegram ``ok:false`` reply (or transport error) into plain words."""
    code = data.get("error_code")
    desc = str(data.get("description") or data.get("error") or "").strip()
    low = desc.lower()
    if "telegram_bot_token not set" in low or "no bot token" in low or "empty token" in low:
        return "No bot token. Copy the token from @BotFather and run setup again."
    if code in (401, 404) or "unauthorized" in low:
        return _TOKEN_ERROR
    if code == 409 or "webhook" in low:
        return "Telegram says this bot has a webhook set. Remove the webhook first (BotFather / deleteWebhook), then try again."
    if code == 403 or "blocked" in low or "bot can't initiate" in low or "bot was blocked" in low:
        return "Telegram says the bot is blocked. Unblock it in Telegram and try again."
    if "chat not found" in low or "chat_id" in low:
        return "Telegram could not find that chat. Send your bot a message in Telegram first, then try again."
    if code == 429 or "too many requests" in low or "retry after" in low:
        return "Telegram is rate-limiting this bot. Wait a minute and try again."
    # Transport-level failures come back as an ``error`` string with no code.
    if code is None:
        return _NETWORK_ERROR
    return "Telegram rejected the request. Check the bot token and chat id and try again."


# --------------------------------------------------------------------------- detect
def detect_chat_id(token: str, *, api: Callable[..., dict] | None = None) -> dict:
    """Find the chat id of the most recent private message to the bot.

    The owner opens Telegram, finds their bot and sends it any message; this
    reads ``getUpdates`` once (no long poll) and returns that chat's id.
    Raises :class:`TelegramSetupError` with a plain message otherwise.
    """
    token = validate_token(token)
    call = api or _default_api
    try:
        data = call(
            "getUpdates",
            {"timeout": 0, "limit": 100, "allowed_updates": ["message", "edited_message"]},
            token=token,
        )
    except Exception as exc:  # noqa: BLE001 - transport errors become plain words
        raise TelegramSetupError(_network_error(exc)) from exc
    if not isinstance(data, dict):
        raise TelegramSetupError("Telegram sent an unexpected reply. Try again in a moment.")
    if not data.get("ok"):
        raise TelegramSetupError(_telegram_error(data))

    private: list[dict] = []
    others: list[dict] = []
    for update in data.get("result") or []:
        if not isinstance(update, dict):
            continue
        message = update.get("message") or update.get("edited_message") or {}
        if not isinstance(message, dict):
            continue
        chat = message.get("chat") or {}
        if not isinstance(chat, dict) or chat.get("id") is None:
            continue
        entry = {
            "chat_id": chat.get("id"),
            "type": chat.get("type") or "",
            "date": int(message.get("date") or 0),
            "message_id": int(message.get("message_id") or 0),
        }
        # A missing ``type`` is treated as private: minimal fake updates in
        # tests and old payloads often omit it.
        if entry["type"] in ("", "private"):
            private.append(entry)
        else:
            others.append(entry)

    if not private:
        if others:
            raise TelegramSetupError(_NOT_PRIVATE_ERROR)
        raise TelegramSetupError(_NO_MESSAGE_ERROR)

    private.sort(key=lambda e: (e["date"], e["message_id"]))
    newest_first = list(reversed(private))
    chat_ids: list[Any] = []
    for entry in newest_first:
        if entry["chat_id"] not in chat_ids:
            chat_ids.append(entry["chat_id"])
    newest = private[-1]
    return {
        "ok": True,
        "chat_id": newest["chat_id"],
        "chat_ids": chat_ids,
        "chat_id_masked": mask_chat_id(newest["chat_id"]),
    }


def bot_username(token: str, *, api: Callable[..., dict] | None = None) -> str | None:
    """Best-effort ``getMe`` lookup; ``None`` when Telegram cannot be reached."""
    try:
        token = validate_token(token)
    except TelegramSetupError:
        return None
    call = api or _default_api
    try:
        data = call("getMe", {}, token=token)
    except Exception:  # noqa: BLE001 - the username is decoration, not required
        return None
    if isinstance(data, dict) and data.get("ok"):
        name = (data.get("result") or {}).get("username")
        if isinstance(name, str) and name:
            return name
    return None


# --------------------------------------------------------------------------- save
def _key_pattern(key: str) -> re.Pattern[str]:
    return re.compile(rf"^(\s*(?:export\s+)?){re.escape(key)}(\s*=)(.*)$")


def _rewrite_env(text: str, values: dict[str, str]) -> tuple[str, list[str], list[str]]:
    """Rewrite ``text`` with ``values`` applied; returns (new_text, added, updated)."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not normalized:
        lines = []

    patterns = {key: _key_pattern(key) for key in values}
    seen: dict[str, bool] = {key: False for key in values}
    added: list[str] = []
    updated: list[str] = []
    out: list[str] = []

    for line in lines:
        matched_key = None
        matched_prefix = ""
        for key, pattern in patterns.items():
            match = pattern.match(line)
            if match:
                matched_key = key
                matched_prefix = match.group(1) + key + match.group(2)
                break
        if matched_key is None:
            out.append(line)
            continue
        if seen[matched_key]:
            # Drop duplicate existing keys so the file never holds two values.
            continue
        seen[matched_key] = True
        out.append(matched_prefix + values[matched_key])
        updated.append(matched_key)

    for key in values:
        if not seen[key]:
            out.append(f"{key}={values[key]}")
            added.append(key)

    return "\n".join(out) + "\n", added, updated


def _restrict_permissions(path: Path) -> None:
    """Best-effort 0600. Windows has no group/other bits via os.chmod."""
    try:
        if os.name != "nt":
            os.chmod(path, 0o600)
    except OSError:
        pass


def save_notify_config(token: str, chat_id: Any, *, env_path: str | Path | None = None) -> dict:
    """Write ``TELEGRAM_BOT_TOKEN`` + ``TELEGRAM_CHAT_ID`` into ``.env``.

    Every unrelated line and comment keeps its place; an existing key is
    replaced in place (never duplicated) and missing keys are appended at the
    end. The write is atomic and LF-encoded. The token value is never returned.
    """
    token = validate_token(token)
    chat_id_text = normalize_chat_id(chat_id)
    path = Path(env_path) if env_path is not None else default_env_path()

    try:
        raw = path.read_text(encoding="utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise TelegramSetupError("Could not read the .env file. Check that it is readable and try again.") from exc

    new_text, added, updated = _rewrite_env(raw, {TOKEN_KEY: token, CHAT_ID_KEY: chat_id_text})
    try:
        atomic_write_text(path, new_text, encoding="utf-8")
    except OSError as exc:
        raise TelegramSetupError("Could not write the .env file (it may be read-only or in use).") from exc
    _restrict_permissions(path)

    return {
        "ok": True,
        "env_path": str(path),
        "keys": [TOKEN_KEY, CHAT_ID_KEY],
        "added": added,
        "updated": updated,
        "chat_id_masked": mask_chat_id(chat_id_text),
    }


# --------------------------------------------------------------------------- test send
def send_test(
    token: str,
    chat_id: Any,
    *,
    send: Callable[..., dict] | None = None,
    text: str | None = None,
) -> dict:
    """Send one test message and return a plain result dict."""
    try:
        token_s = validate_token(token)
        chat_s = normalize_chat_id(chat_id)
    except TelegramSetupError as exc:
        _STATE["last_error"] = str(exc)
        return {"ok": False, "error": str(exc)}

    sender = send or _default_send
    message = text or "Rover is connected — phone notifications will arrive here."
    try:
        reply = sender(chat_s, message, token=token_s)
    except Exception as exc:  # noqa: BLE001 - transport errors become plain words
        error = _network_error(exc)
        _STATE["last_error"] = error
        return {"ok": False, "error": error}
    if not isinstance(reply, dict):
        error = "Telegram sent an unexpected reply. Try again in a moment."
        _STATE["last_error"] = error
        return {"ok": False, "error": error}
    if reply.get("ok"):
        _STATE["last_error"] = None
        return {
            "ok": True,
            "message": "Test message sent to Telegram — check your phone.",
            "chat_id_masked": mask_chat_id(chat_s),
        }
    error = _telegram_error(reply)
    _STATE["last_error"] = error
    return {"ok": False, "error": error, "chat_id_masked": mask_chat_id(chat_s)}


# --------------------------------------------------------------------------- status
def notify_status() -> dict:
    """Read-only notification summary: no network, no secrets, no full chat id."""
    token = _current_token()
    chat_id = _current_chat_id()
    token_set = bool(token)
    chat_id_set = bool(chat_id)
    status: dict[str, Any] = {
        "configured": bool(token_set and chat_id_set),
        "token_set": token_set,
        "chat_id_set": chat_id_set,
        "chat_id_masked": mask_chat_id(chat_id) if chat_id_set else "",
        # The sentinel notifies via Telegram only when both values are present.
        "sentinel_telegram": bool(token_set and chat_id_set),
        "env_file_exists": default_env_path().is_file(),
    }
    if _STATE.get("bot_username"):
        status["bot_username"] = _STATE["bot_username"]
    if _STATE.get("last_error"):
        status["last_error"] = _STATE["last_error"]
    return status


# --------------------------------------------------------------------------- orchestration
def setup(
    token: str | None = None,
    chat_id: Any = None,
    *,
    api: Callable[..., dict] | None = None,
    env_path: str | Path | None = None,
    send: Callable[..., dict] | None = None,
    test: bool = True,
) -> dict:
    """Validate -> find chat id if missing -> save -> send a test message.

    Explicit only: nothing is written unless this function (or
    ``save_notify_config``) is called. The result never contains the token.
    """
    try:
        token_s = validate_token(token or "")
    except TelegramSetupError as exc:
        return {"ok": False, "error": str(exc)}

    call = api or _default_api
    sender = send or _default_send

    # getMe confirms the token before anything is written, and names the bot.
    try:
        me = call("getMe", {}, token=token_s)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _network_error(exc)}
    if not isinstance(me, dict):
        return {"ok": False, "error": "Telegram sent an unexpected reply. Try again in a moment."}
    if not me.get("ok"):
        return {"ok": False, "error": _telegram_error(me)}
    me_result = me.get("result")
    username = me_result.get("username") if isinstance(me_result, dict) else None
    if isinstance(username, str) and username:
        _STATE["bot_username"] = username
    else:
        username = None

    if chat_id is not None and str(chat_id).strip() != "":
        try:
            chat_s = normalize_chat_id(chat_id)
        except TelegramSetupError as exc:
            return {"ok": False, "error": str(exc)}
        detected = False
    else:
        try:
            found = detect_chat_id(token_s, api=call)
        except TelegramSetupError as exc:
            return {"ok": False, "error": str(exc)}
        chat_s = normalize_chat_id(found["chat_id"])
        detected = True

    try:
        saved = save_notify_config(token_s, chat_s, env_path=env_path)
    except TelegramSetupError as exc:
        return {"ok": False, "error": str(exc)}

    result: dict[str, Any] = {
        "ok": True,
        "saved": True,
        "env_path": saved["env_path"],
        "keys": saved["keys"],
        "added": saved["added"],
        "updated": saved["updated"],
        "chat_id_masked": saved["chat_id_masked"],
        "chat_id_detected": detected,
        "bot_username": username,
        "tested": False,
        "test": None,
        "restart_required": True,
        "restart_hint": RESTART_HINT,
    }
    if test:
        outcome = send_test(token_s, chat_s, send=sender)
        result["tested"] = True
        result["test"] = outcome
        result["ok"] = bool(outcome.get("ok"))
        if not outcome.get("ok"):
            result["error"] = outcome.get("error") or "The test message could not be sent."
    return result


__all__ = [
    "CHAT_ID_KEY",
    "RESTART_HINT",
    "TOKEN_KEY",
    "TelegramSetupError",
    "bot_username",
    "default_env_path",
    "detect_chat_id",
    "mask_chat_id",
    "normalize_chat_id",
    "notify_status",
    "reset_state",
    "save_notify_config",
    "send_test",
    "setup",
    "validate_token",
]
