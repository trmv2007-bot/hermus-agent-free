"""Rover CLI — grouped command modules behind one dispatch table.

The CLI used to be one module per command (43 files, each with its own docstring,
import shim and ``TYPE_CHECKING`` block). Commands now live in
``rover_cli/g_<group>.py`` — one module per capability group, the same groups
the control room console uses (``core/console.py``) — and declare themselves as
:class:`rover_cli._spec.Command` objects. ``build_parser()`` and ``main()`` read
that one list, so the parser can no longer disagree with the dispatcher.
"""

from __future__ import annotations

import argparse
import sys

from core.config import config
from core.console_encoding import configure_console
from core.log import setup_logging

from . import _help, g_agents, g_channels, g_memory, g_mic, g_models, g_obsidian, g_runtime, g_safety, g_self, g_undo, g_workspace, start
from ._common import CLIContext
from ._spec import Command, CommandModule

#: Ordered group modules. Order only affects ``--help`` listing.
_GROUPS = (g_runtime, g_agents, g_memory, g_models, g_safety, g_undo, g_workspace, g_self, g_mic, g_obsidian, g_channels)

SPECS: tuple[Command, ...] = tuple(command for group in _GROUPS for command in group.COMMANDS)

#: ``command name -> CommandModule``. Kept as the historical dict of module-like
#: objects so every existing caller (`main`, scripts, tests) keeps working.
COMMANDS: dict[str, CommandModule] = {
    spec.name: CommandModule(spec, group.__name__) for group in _GROUPS for spec in group.COMMANDS
}

# A duplicate name would make one command silently shadow another; a shared
# handler would make two commands behave identically by accident. Both are
# cheap to check at import time, so they fail here rather than at a terminal.
assert len(SPECS) == len(COMMANDS), "duplicate command name in the group modules"
assert len({spec.run for spec in SPECS}) == len(SPECS), "two commands share one handler"


class Parser(argparse.ArgumentParser):
    """The parser, with a help page that leads with three commands.

    Argument parsing is argparse's; only ``--help`` is ours, because the flat
    list of every command the repository owns is a developer index, not a way
    in. See :mod:`rover_cli._help`.
    """

    def __init__(self, *args, specs: tuple[Command, ...] = (), **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.specs = specs

    def format_help(self) -> str:
        return _help.render(self, self.specs)


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(
        description="Rover - a free companion that runs on your own computer.",
        prog="rover",
        specs=SPECS,
    )
    # The usage line names one placeholder instead of every command, since the
    # commands now live in two sections of the help rather than in one list.
    # Sub-parsers stay ordinary ``ArgumentParser``s: only the top level has two
    # sections to show, and ``<command> --help`` is that command's own page.
    subparsers = parser.add_subparsers(dest="command", metavar="<command>", parser_class=argparse.ArgumentParser)

    parser.add_argument(
        "--model",
        default=config.model,
        help="Model: ollama/llama3.1:8b (free offline), groq/... (free tier), hf/... (free), mock/mock",
    )
    parser.add_argument(
        "--mode",
        default=None,
        help="Mode: agent can control everything, chat let's u chat, multi-agent can use multiple keys at once and reach goal no matter how difficult, multi-chat can get accurate reliable info with multiple ai models and api keys - persisted to user_model.json",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="Persona profile (rover profile list) - gives the agent an independent memory + system prompt",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port for the room (default 8000, or the next free port when that one is taken)",
    )

    for spec in SPECS:
        spec.configure(subparsers)
    return parser


def main() -> None:
    # Every command prints the product's own text - a check mark, an em dash, a
    # name the person typed - and Windows hands a redirected stdout the console
    # code page (cp1252 by default), so the first of those raised
    # UnicodeEncodeError and killed the command after its work was done. This is
    # the one entry point every launcher reaches (`rover.py`, `rover.py`,
    # `rover.py`, `bin/rover`, `rover.cmd`), so the stream is made writable
    # once here rather than guarded at each print.
    configure_console()
    setup_logging()
    # The first run under the new name says what it is running on: a legacy
    # rover_ variable, or data copied out of the old home. One line each.
    from core.env_alias import print_legacy_notice
    from core.home_migration import notice as migration_notice

    print_legacy_notice()
    line = migration_notice()
    if line:
        sys.stderr.write(line + "\n")
    # The interactive product may drive the real pointer and keyboard; every
    # other process (tests, CI, imports) keeps the fake controller.
    try:
        from core.computer.input_guard import declare_interactive

        declare_interactive("rover-cli")
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args()
    ctx = CLIContext(parser=parser)
    if args.command is None:
        start.run(args, ctx)
        return
    code = COMMANDS[args.command].run(args, ctx)
    # A command that answers with an exit code is a check, not a report: a
    # self-test that fails has to fail the process, or `&&` cannot gate on it.
    if isinstance(code, int) and code:
        raise SystemExit(code)


__all__ = ["COMMANDS", "SPECS", "build_parser", "main"]
