"""telegram commands - phone notifications through the sentinel's Telegram channel.

``rover telegram status``                                   is phone notification set up? (read-only)
``rover telegram setup --token <token> [--chat-id <id>]``  save the bot token + chat, send a test message
``rover telegram setup --token <token> --no-test``         save only, no test message
``rover telegram test``                                    send one test message to the saved chat

The token comes from @BotFather. If you leave out ``--chat-id``, message your
bot once in Telegram and setup finds that chat for you. The token is never
printed back; only key names and a masked chat id are shown.
"""

from __future__ import annotations

import os

from ._common import CLIContext
from ._spec import Command, no_action


def _configure_telegram(subparsers) -> None:
    parser = subparsers.add_parser("telegram", help="Phone notifications: connect Rover alerts to Telegram in one step")
    sub = parser.add_subparsers(dest="telegram_action")
    sub.add_parser("status", help="Show whether phone notifications are set up (read-only)")

    setup = sub.add_parser("setup", help="Save your bot token and chat id, then send a test message")
    setup.add_argument("--token", default=None, help="Bot token from @BotFather (or set TELEGRAM_BOT_TOKEN)")
    setup.add_argument("--chat-id", default=None, help="Chat id to notify; omit to use the chat that messaged your bot")
    setup.add_argument("--no-test", action="store_true", help="Save the settings without sending a test message")

    sub.add_parser("test", help="Send one test message to the saved chat")


def _print_status(telegram) -> None:
    status = telegram.notify_status()
    if status["configured"]:
        who = f" via @{status['bot_username']}" if status.get("bot_username") else ""
        print(
            "Phone notifications: on. Sentinel alerts go to Telegram"
            f"{who} (chat {status['chat_id_masked']})."
        )
        if status.get("last_error"):
            print(f"Last problem: {status['last_error']}")
        return
    if status["token_set"] and not status["chat_id_set"]:
        print("Phone notifications: almost there - the bot token is saved, but no chat yet.")
        print("Next: send your bot any message in Telegram, then run: rover telegram setup")
        return
    print("Phone notifications: not set up.")
    print("Next: rover telegram setup --token <token from @BotFather>")


def _run_setup(args, telegram) -> int:
    token = args.token or os.getenv("TELEGRAM_BOT_TOKEN") or ""
    if not token:
        print("Not set up: no bot token given.")
        print("Next: rover telegram setup --token <token from @BotFather>")
        return 1

    result = telegram.setup(token, args.chat_id, test=not args.no_test)
    if not result.get("saved"):
        print(f"Not set up: {result.get('error') or 'Telegram setup failed.'}")
        return 1

    who = f" for @{result['bot_username']}" if result.get("bot_username") else ""
    print(f"Saved {telegram.TOKEN_KEY} and {telegram.CHAT_ID_KEY} to {result['env_path']}{who}.")
    if result.get("chat_id_detected"):
        print(f"Found your chat: {result['chat_id_masked']}.")

    if not result.get("tested"):
        print("Test message skipped (--no-test).")
    elif result.get("ok"):
        print("Test message sent - check your phone.")
    else:
        print(f"Saved, but the test message failed: {result.get('error') or 'unknown error'}")
        print(telegram.RESTART_HINT)
        return 1

    print(telegram.RESTART_HINT)
    return 0


def _run_telegram(args, ctx: CLIContext) -> int | None:
    from core import telegram_setup as telegram

    action = getattr(args, "telegram_action", None)
    if action == "status":
        _print_status(telegram)
        return 0

    if action == "setup":
        return _run_setup(args, telegram)

    if action == "test":
        from gateway.channels import get_telegram_chat_id, get_telegram_token

        token = get_telegram_token() or ""
        chat_id = get_telegram_chat_id() or ""
        if not token or not chat_id:
            print("Phone notifications are not set up yet.")
            print("Next: rover telegram setup --token <token from @BotFather>")
            return 1
        outcome = telegram.send_test(token, chat_id)
        if outcome.get("ok"):
            print("Test message sent - check your phone.")
            return 0
        print(f"Test failed: {outcome.get('error') or 'Telegram did not accept the message.'}")
        return 1

    no_action(ctx, "telegram")
    return 0


COMMANDS: tuple[Command, ...] = (
    Command(
        name="telegram",
        help="Phone notifications: connect Rover alerts to Telegram in one step",
        configure=_configure_telegram,
        run=_run_telegram,
    ),
)

__all__ = ["COMMANDS"]
