"""UAC elevation helper - start a process with Windows administrator rights.

Elevation always goes through the real Windows UAC consent prompt on the
secure desktop (the ``runas`` verb of ``ShellExecuteExW``). Nothing here
bypasses or suppresses UAC, and a declined prompt is reported honestly as a
failure - a launched process is never fabricated.

The person must approve the call twice when full-access mode is off: once in
Rover (the tool is ADMIN/ASK and acknowledged by name) and once in Windows' own
UAC dialog. In full-access mode Rover's gates are the owner's own, but UAC
still asks.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SW_SHOWNORMAL = 1
SW_HIDE = 0
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x00000102
ERROR_CANCELLED = 1223
#: Windows command lines are capped at 32767 characters, including the program.
MAX_COMMAND_LINE = 32767
DEFAULT_WAIT_TIMEOUT = 120.0
MAX_WAIT_TIMEOUT = 3600.0

_WINDOWS_API = None
_WINDOWS_API_LOADED = False


def _is_windows() -> bool:
    return os.name == "nt"


def _windows_api():
    """Load shell32/kernel32 bindings once, or None off Windows."""
    global _WINDOWS_API, _WINDOWS_API_LOADED
    if _WINDOWS_API_LOADED:
        return _WINDOWS_API
    _WINDOWS_API_LOADED = True
    if not _is_windows():
        return None
    try:
        from ctypes import wintypes

        class SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", ctypes.c_ulong),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIconOrMonitor", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        shell32.IsUserAnAdmin.argtypes = []
        shell32.IsUserAnAdmin.restype = wintypes.BOOL
        kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
        kernel32.GetProcessId.restype = wintypes.DWORD
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        _WINDOWS_API = (shell32, kernel32, SHELLEXECUTEINFOW, wintypes)
    except Exception:
        _WINDOWS_API = None
    return _WINDOWS_API


def is_elevated() -> bool:
    """True when this process already runs with administrator rights."""
    api = _windows_api()
    if api is None:
        return False
    shell32 = api[0]
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def _describe_error(code: int | None) -> str:
    if code == ERROR_CANCELLED:
        return "the UAC prompt was declined or cancelled by the user"
    if code == 2:
        return "Windows could not find the executable"
    if code == 3:
        return "Windows could not find the working directory"
    if code == 5:
        return "access is denied"
    if code == 740:
        return "the runas verb requires elevation that Windows refused"
    if code:
        return f"Windows error {code}"
    return "the elevation request failed without an error code"


def _coerce_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _audit(event: dict) -> None:
    """Append one line to the elevation audit log; never let auditing break the tool."""
    try:
        override = os.environ.get("ROVER_ELEVATION_AUDIT", "")
        base = override or (Path(os.environ.get("ROVER_DATA_DIR") or tempfile.gettempdir()) / "rover_elevation_audit.jsonl")
        path = Path(base)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _execute_runas(
    *,
    exe: str,
    params: str,
    cwd: str | None,
    show_window: bool,
    wait: bool,
    timeout: float,
) -> dict:
    """Call ShellExecuteExW with the runas verb and optionally wait on the handle.

    Returns ``{"ok": bool, "error_code": int|None, "pid": int|None,
    "exit_code": int|None, "timed_out": bool}``.
    """
    api = _windows_api()
    if api is None:
        return {"ok": False, "error_code": None, "pid": None, "exit_code": None, "timed_out": False}
    shell32, kernel32, sei_cls, wintypes = api
    sei = sei_cls()
    sei.cbSize = ctypes.sizeof(sei_cls)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.hwnd = None
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = params or None
    sei.lpDirectory = cwd or None
    sei.nShow = SW_SHOWNORMAL if show_window else SW_HIDE
    sei.hInstApp = None
    sei.lpIDList = None
    sei.lpClass = None
    sei.hkeyClass = None
    sei.dwHotKey = 0
    sei.hIconOrMonitor = None
    sei.hProcess = None

    ok = bool(shell32.ShellExecuteExW(ctypes.byref(sei)))
    if not ok:
        code = 0
        try:
            code = int(ctypes.get_last_error() or 0)
        except Exception:
            code = 0
        if not code:
            try:
                code = int(kernel32.GetLastError() or 0)
            except Exception:
                code = 0
        return {"ok": False, "error_code": code or None, "pid": None, "exit_code": None, "timed_out": False}

    handle = sei.hProcess
    pid = None
    if handle:
        try:
            pid = int(kernel32.GetProcessId(handle)) or None
        except Exception:
            pid = None
    exit_code = None
    timed_out = False
    try:
        if wait and handle:
            milliseconds = int(max(0.0, float(timeout)) * 1000)
            waited = kernel32.WaitForSingleObject(handle, milliseconds)
            if waited == WAIT_OBJECT_0:
                code = wintypes.DWORD(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    exit_code = int(code.value)
            elif waited == WAIT_TIMEOUT:
                timed_out = True
    finally:
        if handle:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass
    return {"ok": True, "error_code": None, "pid": pid, "exit_code": exit_code, "timed_out": timed_out}


def _fail(error: str, **extra) -> dict:
    out = {"success": False, "launched": False, "error": error}
    out.update(extra)
    return out


def run_elevated(
    executable: str,
    arguments: str | list[str] = "",
    working_dir: str = "",
    wait: bool = False,
    timeout_seconds: float = DEFAULT_WAIT_TIMEOUT,
    show_window: bool = True,
) -> dict:
    """Start ``executable`` with administrator rights through the Windows UAC prompt.

    Parameters mirror the tool schema. Returns a dict with ``success``,
    ``launched``, ``pid``, ``exit_code`` and ``timed_out``; a declined
    UAC prompt returns ``success=False`` and ``cancelled=True``.
    """
    if not _is_windows():
        return _fail("elevation is only supported on Windows")
    try:
        from core.config import config

        if not bool(getattr(config, "elevation_enabled", True)):
            return _fail("elevation is disabled by configuration (ROVER_ELEVATION_ENABLED=0)")
    except Exception:
        pass

    raw = str(executable or "").strip().strip('"')
    if not raw:
        return _fail("executable is required")
    expanded = os.path.expandvars(os.path.expanduser(raw))
    has_separator = any(sep in expanded for sep in ("\\", "/", ":"))
    if has_separator:
        candidate = Path(expanded)
        if not candidate.is_file():
            return _fail(f"executable not found: {raw}")
        exe = str(candidate.resolve())
    else:
        found = shutil.which(expanded)
        if not found:
            return _fail(f"executable not found on PATH: {raw}")
        exe = found

    if arguments is None:
        params = ""
    elif isinstance(arguments, (list, tuple)):
        params = subprocess.list2cmdline([str(item) for item in arguments])
    elif isinstance(arguments, str):
        params = arguments
    else:
        return _fail("arguments must be a string or a list of strings")

    if len(exe) + 1 + len(params) > MAX_COMMAND_LINE:
        return _fail(
            f"command line too long ({len(exe) + 1 + len(params)} characters; Windows allows at most {MAX_COMMAND_LINE})"
        )

    cwd: str | None = None
    raw_cwd = str(working_dir or "").strip().strip('"')
    if raw_cwd:
        cwd_path = Path(os.path.expandvars(os.path.expanduser(raw_cwd)))
        if not cwd_path.is_dir():
            return _fail(f"working_dir not found: {raw_cwd}")
        cwd = str(cwd_path.resolve())

    wait_flag = _coerce_bool(wait, False)
    show_flag = _coerce_bool(show_window, True)
    try:
        timeout = float(timeout_seconds if timeout_seconds is not None else DEFAULT_WAIT_TIMEOUT)
    except (TypeError, ValueError):
        return _fail("timeout_seconds must be a number")
    if timeout <= 0:
        return _fail("timeout_seconds must be positive")
    if timeout > MAX_WAIT_TIMEOUT:
        timeout = MAX_WAIT_TIMEOUT

    started = time.monotonic()
    try:
        launch = _execute_runas(exe=exe, params=params, cwd=cwd, show_window=show_flag, wait=wait_flag, timeout=timeout)
    except Exception as exc:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": "elevation_error",
            "executable": exe,
            "arguments": params[:2000],
            "working_dir": cwd,
            "error": str(exc),
        }
        _audit(record)
        return _fail(f"elevation failed: {exc}", executable=exe)

    if not launch.get("ok"):
        code = launch.get("error_code")
        cancelled = code == ERROR_CANCELLED
        message = _describe_error(code)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": "elevation_cancelled" if cancelled else "elevation_failed",
            "executable": exe,
            "arguments": params[:2000],
            "working_dir": cwd,
            "error_code": code,
            "error": message,
        }
        _audit(record)
        return _fail(
            f"UAC elevation did not start: {message}",
            error_code=code,
            cancelled=cancelled,
            executable=exe,
            arguments=params,
        )

    timed_out = bool(launch.get("timed_out"))
    exit_code = launch.get("exit_code")
    elapsed = round(time.monotonic() - started, 2)
    result = {
        "success": True,
        "launched": True,
        "elevated": True,
        "executable": exe,
        "arguments": params,
        "working_dir": cwd,
        "pid": launch.get("pid"),
        "waited": wait_flag,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": elapsed,
        "note": (
            f"process is still running after waiting {timeout:g}s; it was launched elevated and its exit code was not observed"
            if timed_out
            else "started elevated through the Windows UAC prompt"
        ),
    }
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": "elevation_launched",
        "executable": exe,
        "arguments": params[:2000],
        "working_dir": cwd,
        "pid": result["pid"],
        "waited": wait_flag,
        "exit_code": exit_code,
        "timed_out": timed_out,
    }
    _audit(record)
    return result


def elevate_status() -> dict:
    """Report whether UAC elevation is available and whether this process is elevated."""
    enabled = True
    try:
        from core.config import config

        enabled = bool(getattr(config, "elevation_enabled", True))
    except Exception:
        pass
    supported = _is_windows() and _windows_api() is not None
    return {
        "success": True,
        "supported": supported,
        "enabled": enabled,
        "elevated": is_elevated(),
        "mode": "windows-uac",
        "note": (
            "run_elevated starts a process with administrator rights through the real Windows UAC prompt; "
            "the person must click Yes on the secure desktop"
            if supported
            else "UAC elevation is only available on Windows"
        ),
    }


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_elevated",
            "description": (
                "Start a program with Windows administrator rights through the real UAC consent prompt. "
                "The person must click Yes on Windows' secure-desktop dialog; this never bypasses UAC, and a "
                "declined prompt is reported as a failure. Use for tasks that genuinely need admin rights "
                "(services, protected folders, system settings). Set wait=true to receive the exit code; "
                "leave wait=false when launching an elevated GUI app."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "executable": {"type": "string", "description": "Program path or name on PATH (e.g. cmd.exe, powershell.exe, or a full .exe path)"},
                    "arguments": {"type": "string", "description": "Command-line arguments as one string, e.g. /c whoami or -Command Get-Service"},
                    "working_dir": {"type": "string", "description": "Optional working directory for the elevated process"},
                    "wait": {"type": "boolean", "description": "Wait for the process to exit and return its exit code (default false)", "default": False},
                    "timeout_seconds": {"type": "number", "description": "Maximum seconds to wait when wait=true (default 120, max 3600)", "default": DEFAULT_WAIT_TIMEOUT},
                    "show_window": {"type": "boolean", "description": "Show the elevated process window (default true; false hides it)", "default": True},
                },
                "required": ["executable"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "elevate_status",
            "description": "Report whether Windows UAC elevation is available, enabled, and whether Rover is already running elevated.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

TOOL_MAP = {
    "run_elevated": run_elevated,
    "elevate_status": elevate_status,
}
