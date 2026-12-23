"""Window / application control backends.

Opening, focusing and closing applications is delegated to platform tooling
(``pygetwindow`` when available, otherwise ``open``/``xdg-open``/``start``),
with a dry-run fallback for headless operation.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from datetime import datetime
from typing import Any


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _windows_force_foreground(hwnd: int) -> bool:
    """Bring ``hwnd`` to the foreground from a background process.

    Windows refuses ``SetForegroundWindow`` from a process that is not the
    foreground process (foreground lock), which is exactly the Rover
    gateway's situation: pygetwindow's ``activate()`` then silently does
    nothing and open->type tasks die at the focus check ("foreground
    window is 'rover - Chromium', not 'notepad'"). The standard remedy is
    to attach the calling thread's input queue to both the current
    foreground thread and the target window's thread, then
    ``SetForegroundWindow`` while attached. Returns whether the target is
    foreground afterwards. Windows-only; callers fall back gracefully.

    Verified live 2026-12-23: with this attached-thread sequence,
    ``SetForegroundWindow`` returns 1 and the target becomes the real
    foreground window; without the target-thread attach (or with a plain
    activate) it stays blocked.
    """
    if platform.system() != "Windows" or not hwnd:
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        fg_hwnd = user32.GetForegroundWindow()
        if fg_hwnd == int(hwnd):
            return True
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(ctypes.c_void_p(fg_hwnd), None) if fg_hwnd else 0
        tgt_tid = user32.GetWindowThreadProcessId(ctypes.c_void_p(int(hwnd)), None)
        attached_fg = bool(fg_tid) and bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        attached_tgt = bool(tgt_tid) and bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            user32.SetForegroundWindow(ctypes.c_void_p(int(hwnd)))
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return int(user32.GetForegroundWindow()) == int(hwnd)
    except Exception:  # noqa: BLE001 - foregrounding is best-effort; callers re-read
        return False


class WindowBackend:
    """Abstract window/application backend."""

    name = "window"

    def available(self) -> dict[str, Any]:
        raise NotImplementedError

    def open_application(self, name: str, path: str | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def close_application(self, name: str) -> dict[str, Any]:
        raise NotImplementedError

    def focus_window(self, name: str) -> dict[str, Any]:
        raise NotImplementedError

    def list_windows(self) -> dict[str, Any]:
        raise NotImplementedError

    def foreground(self) -> dict[str, Any]:
        """The window that will receive the next keystroke, with its owner pid."""
        raise NotImplementedError


class PyGetWindowBackend(WindowBackend):
    """Window control via the optional ``pygetwindow`` package."""

    name = "pygetwindow"

    def __init__(self) -> None:
        self._gw = None
        self._error: str | None = None
        try:
            import pygetwindow  # type: ignore

            self._gw = pygetwindow
        except Exception as exc:  # noqa: BLE001
            self._error = f"pygetwindow unavailable: {exc}"

    def available(self) -> dict[str, Any]:
        return {"available": self._gw is not None, "error": self._error}

    def _find(self, name: str):
        needle = str(name).lower()
        for window in self._gw.getAllWindows():
            title = (window.title or "").lower()
            if needle in title:
                return window
        return None

    def open_application(self, name: str, path: str | None = None) -> dict[str, Any]:
        # pygetwindow can't launch apps; fall back to the platform opener.
        return _platform_open(name, path)

    def close_application(self, name: str) -> dict[str, Any]:
        window = self._find(name)
        if window is None:
            return {"ok": False, "error": f"no window matching '{name}'", "dry_run": False}
        try:
            window.close()
            return {"ok": True, "name": name, "dry_run": False}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "dry_run": False}

    def focus_window(self, name: str) -> dict[str, Any]:
        window = self._find(name)
        if window is None:
            return {"ok": False, "error": f"no window matching '{name}'", "dry_run": False}
        # pygetwindow's activate() raises a bogus "operation completed
        # successfully" on some builds and, from a background process,
        # Windows silently refuses the foreground switch anyway (the
        # gateway is never the foreground process). Restore first, then
        # activate best-effort, then try the attached-thread foreground
        # steal for Windows. The caller re-reads the foreground to decide.
        try:
            window.restore()
        except Exception:  # noqa: BLE001 - a minimized window is the case this fixes
            pass
        try:
            window.activate()
        except Exception:  # noqa: BLE001 - known pygetwindow quirk; treated below
            pass
        if platform.system() == "Windows":
            hwnd = getattr(window, "_h1128", None)
            if hwnd is None:
                try:
                    import win32gui

                    hwnd = win32gui.FindWindow(None, window.title)
                except Exception:  # noqa: BLE001
                    hwnd = None
            if hwnd:
                _windows_force_foreground(int(hwnd))
        return {"ok": True, "name": name, "dry_run": False}

    def list_windows(self) -> dict[str, Any]:
        titles = [w.title for w in self._gw.getAllWindows() if w.title]
        return {"ok": True, "windows": titles, "dry_run": False}

    def foreground(self) -> dict[str, Any]:
        if platform.system() == "Windows":
            try:
                import ctypes
                import ctypes.wintypes

                user32 = ctypes.windll.user32
                hwnd = user32.GetForegroundWindow()
                if not hwnd:
                    return {"ok": False, "error": "no foreground window", "dry_run": False}
                buffer = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, buffer, 512)
                pid = ctypes.wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                return {"ok": True, "title": buffer.value, "hwnd": int(hwnd), "pid": int(pid.value), "dry_run": False}
            except Exception as exc:  # noqa: BLE001 - an unreadable foreground is a refusal, not a pass
                return {"ok": False, "error": f"foreground window unavailable: {exc}", "dry_run": False}
        try:
            window = self._gw.getActiveWindow()
            if window is None:
                return {"ok": False, "error": "no active window", "dry_run": False}
            return {"ok": True, "title": window.title or "", "hwnd": None, "pid": None, "dry_run": False}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"foreground window unavailable: {exc}", "dry_run": False}


def _platform_open(name: str, path: str | None = None) -> dict[str, Any]:
    system = platform.system()
    try:
        if system == "Darwin":
            subprocess.Popen(
                ["open", "-a", name] + ([path] if path else []),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif system == "Windows":
            # ShellExecute, never `cmd /c start`: the approved name and path are
            # arguments, not a command line, so a path containing `&` cannot
            # become a second command.
            if path:
                try:
                    subprocess.Popen([name, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    os.startfile(path)  # type: ignore[attr-defined]
            else:
                os.startfile(name)  # type: ignore[attr-defined]
        elif path:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            launcher = "gtk-launch" if shutil.which("gtk-launch") else "xdg-open"
            subprocess.Popen([launcher, name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "name": name, "path": path, "dry_run": False, "method": system.lower()}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "name": name, "path": path, "dry_run": False}


class DryRunWindowBackend(WindowBackend):
    """Headless/test backend: records window actions without performing them.

    ``fallback_reason`` is set when this backend was chosen as a *fallback* because
    real window control (pygetwindow) was unavailable.
    """

    name = "dry_run"

    def __init__(self, *, fallback_reason: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fallback_reason = fallback_reason

    def available(self) -> dict[str, Any]:
        return {
            "available": True,
            "error": None,
            "note": "dry-run backend; no real window control",
            "fallback_reason": self.fallback_reason,
        }

    def _record(self, action: str, **kwargs: Any) -> dict[str, Any]:
        record = {"action": action, "ts": _now(), "dry_run": True, **kwargs}
        self.calls.append(record)
        return {**record, "ok": True}

    def open_application(self, name: str, path: str | None = None) -> dict[str, Any]:
        return self._record("open_application", name=str(name), path=path)

    def close_application(self, name: str) -> dict[str, Any]:
        return self._record("close_application", name=str(name))

    def focus_window(self, name: str) -> dict[str, Any]:
        return self._record("focus_window", name=str(name))

    def list_windows(self) -> dict[str, Any]:
        return self._record("list_windows", windows=[])

    def foreground(self) -> dict[str, Any]:
        return {"ok": True, "title": "", "hwnd": None, "pid": None, "dry_run": True}


def default_window_manager() -> WindowBackend:
    real = PyGetWindowBackend()
    if real.available()["available"]:
        return real
    return DryRunWindowBackend(fallback_reason=real.available().get("error") or "pygetwindow unavailable")
