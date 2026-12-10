#!/usr/bin/env python3
"""Live-output bootstrap launcher.

The canonical bootstrap deliberately captures subprocess output for API/reporting.
For interactive setup we wrap only download/install subprocesses so their output
is streamed to the terminal while still returning a normal CompletedProcess to
bootstrap.py.

Progress here is monotonic by construction: a phase is announced once, closed
once, and never re-announced. There is no per-command banner, so an install that
runs fifteen pip commands reads as one phase instead of fifteen contradictory
"in progress" / "done" pairs.
"""

from __future__ import annotations

import os
import re
import runpy
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from core.console_encoding import configure_console

# The progress marks below are printed to a pipe when setup.ps1 runs this file.
configure_console()

_original_run = subprocess.run

#: The phases this launcher can announce, in the order a fresh install meets
#: them. A phase that is not named here is not announced at all.
PHASES = {
    "packages": "Python packages",
    "optional": "Optional packages",
    "browser": "Browser runtime",
}

#: The phase currently open, its start, and the phases already closed. A closed
#: phase can never be opened again, which is what makes the output monotonic.
_open_phase: str | None = None
_opened_at: float = 0.0
_closed: set[str] = set()

#: The command that ends a phase. The browser runtime is installed by
#: Playwright and then finished by Scrapling's own installer, and only the second
#: one means the phase is over — closing on the first printed "done" while
#: Scrapling was still streaming, which is the contradiction this file exists to
#: stop.
_FINAL_COMMAND = {"browser": "scrapling"}


def _phase_of(cmd: Any) -> str | None:
    """Which install phase a command belongs to, or None when it is not one.

    A pip command is decided first, because the package it installs can be named
    ``scrapling`` without being the browser runtime's own installer; and a pip
    command that is not an install at all (``pip check``) is not a phase.
    """
    if not isinstance(cmd, (list, tuple)):
        return None
    joined = " " + " ".join(str(part).lower() for part in cmd) + " "
    if " -m pip " in joined:
        if " install " not in joined:
            return None
        if "requirements-optional" in joined:
            return "optional"
        return "packages" if " -r " in joined or " --requirement " in joined else "optional"
    if "playwright" in joined or "scrapling" in joined:
        return "browser"
    return None


def _is_install_command(cmd: Any) -> bool:
    return _phase_of(cmd) is not None


#: pip's per-package line, which is the only progress a bulk optional install
#: can report without printing the resolver's own output.
_COLLECTING = re.compile(r"^\s*Collecting ([A-Za-z0-9_.-]+)")


def _package_line(line: str) -> str | None:
    """The one line worth showing from a bulk pip install: the package it is on."""
    match = _COLLECTING.match(line)
    return f"    · {match.group(1)}" if match else None


def _optional_label(cmd: Any) -> str:
    """The package a single optional install names, for one quiet progress line.

    The optional phase runs one pip call per requirement, and on a loaded
    machine that is minutes of silence. The package name is the one line that
    says work is happening without printing pip's own output — which is where
    the red ERROR used to come from.
    """
    if not isinstance(cmd, (list, tuple)) or not cmd:
        return ""
    if any(str(part) == "-r" or str(part).startswith("--requirement") for part in cmd):
        # A requirements file is the bulk call, which streams and names itself.
        return ""
    spec = str(cmd[-1])
    if spec.startswith("-"):
        return ""
    name = spec.split(";", 1)[0]
    for stop in ("[", " ", ">", "<", "=", "!", "~"):
        name = name.split(stop, 1)[0]
    return name.strip()


def _open(label: str) -> None:
    global _open_phase, _opened_at
    if _open_phase == label or label in _closed:
        return
    _close()
    _open_phase = label
    _opened_at = time.monotonic()
    print(f"\n▶ {PHASES[label]}", flush=True)


def _close() -> None:
    global _open_phase
    if _open_phase is None:
        return
    print(f"◀ {PHASES[_open_phase]} done ({time.monotonic() - _opened_at:.1f}s)", flush=True)
    _closed.add(_open_phase)
    _open_phase = None


def _after(phase: str, cmd: Any) -> None:
    """Close a phase when its final command returns, never a moment earlier."""
    marker = _FINAL_COMMAND.get(phase)
    if not marker or not isinstance(cmd, (list, tuple)):
        return
    if marker in " ".join(str(part).lower() for part in cmd):
        _close()


def _stream(
    popen_args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    keep: Any = None,
    after: tuple[str, Any] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one install command with its output streamed, or filtered to ``keep``.

    ``keep`` turns a line into what to print (or None to drop it); without it
    every line is printed, which is what the canonical package install wants.
    ``after`` closes a phase when this command is the last one in it.
    """
    kwargs = dict(kwargs)
    cmd = popen_args[0] if popen_args else kwargs.get("args")
    cwd = kwargs.pop("cwd", None)
    timeout = kwargs.pop("timeout", None)
    check = kwargs.pop("check", False)
    env = dict(kwargs.pop("env", None) or os.environ)
    env.setdefault("PIP_PROGRESS_BAR", "on")
    env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")

    # bootstrap.py requests captured text output. We stream it and retain it so
    # its existing error reporting remains unchanged.
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            shown = keep(line) if keep else f"  {line.rstrip()}"
            if shown:
                print(shown, flush=True)
            lines.append(line)
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    output = "".join(lines)
    if after:
        _after(*after)
    result = subprocess.CompletedProcess(cmd, proc.returncode, output, "")
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=output, stderr="")
    return result


def _live_run(*popen_args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    cmd = popen_args[0] if popen_args else kwargs.get("args")
    phase = _phase_of(cmd)
    if phase is None or kwargs.get("input") is not None:
        return _original_run(*popen_args, **kwargs)

    # Optional packages are one pip call per requirement, and pip prints its own
    # ERROR for anything it cannot build. Streaming that would put a red line
    # inside a green install for a package the report describes in one sentence,
    # so the phase is announced once and the output is captured instead.
    if phase == "optional":
        _open(phase)
        name = _optional_label(cmd)
        if name:
            print(f"    · {name}", flush=True)
            return _original_run(*popen_args, **kwargs)
        # The bulk call: stream it, but show only the packages it reaches.
        return _stream(popen_args, kwargs, keep=_package_line)

    _open(phase)
    return _stream(popen_args, kwargs, after=(phase, cmd))


def main() -> None:
    """Patch subprocess.run for the lifetime of one real bootstrap run."""
    subprocess.run = _live_run  # type: ignore[assignment]
    sys.argv = [str(Path(__file__).resolve().parent / "bootstrap.py"), *sys.argv[1:]]
    try:
        runpy.run_path(sys.argv[0], run_name="__main__")
    finally:
        _close()


if __name__ == "__main__":
    main()
