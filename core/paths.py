"""Home-relative paths, resolved once at the tool boundary.

A person types ``~/Downloads`` and a model copies it into a tool call. On
Windows ``~`` is not a directory: ``Path("~/Downloads")`` is a literal folder
name, so the file tools reported "File not found: ~/Downloads" for a folder that
exists. The model then reached for the shell, which is switched off, and a
one-line question became a permission fight.

So every path argument is expanded here, before the permission gate runs on it:
a policy that decides on ``~/.ssh`` must see the real path, not the shorthand.
Only home-relative forms are rewritten (``~``, ``$HOME``, ``%USERPROFILE%``);
a relative path keeps meaning what the caller meant, and prose that happens to
start with ``~`` is left alone.
"""

from __future__ import annotations

import os
from pathlib import Path

#: Argument names that always carry a filesystem path.
PATH_ARGUMENTS = frozenset(
    {
        "path",
        "paths",
        "file",
        "filepath",
        "file_path",
        "filename",
        "directory",
        "dir",
        "folder",
        "folder_path",
        "destination",
        "dest",
        "cwd",
        "workdir",
        "working_dir",
        "output_path",
        "input_path",
        "save_path",
        "target_path",
        "source_path",
        "report_path",
        "root",
        "recordings_dir",
        "install_dir",
    }
)

#: Argument names that are a path only when the value says so. ``source`` on a
#: web tool is a URL; ``source`` on a file tool can be ``~/notes.txt``.
MAYBE_PATH_ARGUMENTS = frozenset({"source", "target", "location", "from", "to", "into"})

#: Keys whose value is text, code or a command even when it begins with ``~``.
NOT_PATH_ARGUMENTS = frozenset(
    {
        "content",
        "text",
        "body",
        "command",
        "cmd",
        "script",
        "code",
        "prompt",
        "message",
        "old_text",
        "new_text",
        "query",
        "url",
        "goal",
        "reason",
        "note",
        "summary",
    }
)

_HOME_TOKENS = ("~/", "~\\", "$home", "${home}", "%userprofile%", "%homedrive%%homepath%")


def looks_home_relative(value: str) -> bool:
    """True when ``value`` opens with a home shorthand this module expands."""
    text = str(value or "").strip()
    if not text:
        return False
    if text == "~":
        return True
    low = text.lower()
    return low.startswith(_HOME_TOKENS)


def resolve_user_path(value: str) -> str:
    """Expand one home-relative path; return anything else unchanged.

    The result is absolute, which is what the person sees in an error and what
    the permission layer needs to judge. Nothing is created or probed here.
    """
    raw = str(value or "")
    if not looks_home_relative(raw):
        return raw
    expanded = os.path.expandvars(os.path.expanduser(raw.strip()))
    try:
        return str(Path(expanded).expanduser().resolve())
    except OSError:  # pragma: no cover - only unreadable/illegal paths land here
        return expanded


def resolve_tool_args(args: dict) -> dict:
    """Return a copy of ``args`` with every path argument expanded.

    Called once in :meth:`core.tool_registry.ToolRegistry.execute`, so every
    tool — file tools, the shell's working directory, the scanner, the desktop
    bridge — receives the same resolved path and the permission gate judges the
    real one.
    """
    if not isinstance(args, dict) or not args:
        return args
    out: dict[str, object] | None = None
    for key, value in args.items():
        if key in NOT_PATH_ARGUMENTS:
            continue
        if isinstance(value, str):
            if key in PATH_ARGUMENTS or (key in MAYBE_PATH_ARGUMENTS and looks_home_relative(value)):
                resolved = resolve_user_path(value)
                if resolved != value:
                    out = dict(args) if out is None else out
                    out[key] = resolved
        elif isinstance(value, (list, tuple)) and key in ("paths", "files", "directories"):
            resolved_items = [
                resolve_user_path(item) if isinstance(item, str) and looks_home_relative(item) else item for item in value
            ]
            if resolved_items != list(value):
                out = dict(args) if out is None else out
                out[key] = resolved_items
    return out if out is not None else args


__all__ = [
    "MAYBE_PATH_ARGUMENTS",
    "NOT_PATH_ARGUMENTS",
    "PATH_ARGUMENTS",
    "looks_home_relative",
    "resolve_tool_args",
    "resolve_user_path",
]
