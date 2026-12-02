"""The clipboard reader, and the process boundary that keeps it away from the gateway.

A clipboard read is the only perception field that touches a handle another
program owns, and Windows will not tell you when you have touched it wrongly:
on 2026-12-02 a suite run on untouched ``main`` died with
``Windows fatal exception: code 0xc0000374`` — heap corruption — raised on the
awareness poll thread inside the old read. Measured afterwards on this PC: the
old read called ``GlobalSize`` on the handle ``GetClipboardData(CF_BITMAP)``
returns, which is a GDI bitmap handle and not a global memory block. A process
holding a bitmap on the clipboard killed the reader every time within 1.4 s,
with no traceback; the same sequence without that one call survived 25,000
iterations. ``GlobalSize`` on a foreign handle corrupts the heap it was never
meant to see, and nothing in Python can catch the result.

So there are two pieces here:

* :func:`read_clipboard` — the whole read, written against the small
  :class:`ClipboardApi` seam so the handle discipline is testable with the OS
  calls faked. It sizes and locks **only** handles that are HGLOBALs
  (:data:`HGLOBAL_FORMATS`), pairs every open with a close, every lock with one
  unlock, copies at most :data:`READ_LIMIT_BYTES` of anything, and never touches
  a handle after the clipboard is closed.
* :class:`ClipboardReader` — runs :func:`read_clipboard` in its own child
  process. A native fault there ends the child, never the gateway: the reader
  reports the capability unavailable with the exit code, restarts the child
  after a cooldown, and after :data:`MAX_FAULTS` faults it stops trying and
  says so. The capability is lost; the room keeps serving.

Run as a script (``python clipboard_reader.py``) this module *is* that child: it
answers one JSON line per request line on stdin and exits when stdin closes. It
imports nothing from Hermus, so starting it can never have the side effects the
gateway's own imports have.
"""

from __future__ import annotations

import atexit
import ctypes
import hashlib
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

#: The most of one clipboard payload that is ever copied into memory. A huge
#: clipboard (a 300 MB bitmap copied by mistake) is characterised by its size
#: and a bounded prefix, never read whole.
READ_LIMIT_BYTES = 64 * 1024

#: How long the child may take to answer before it is treated as wedged. A
#: clipboard owner that has hung blocks ``OpenClipboard`` indefinitely, and the
#: poll loop must not wait on it.
RESPONSE_TIMEOUT_SECONDS = 3.0

#: Faults tolerated before the capability is given up until the next restart.
MAX_FAULTS = 3

#: Wait between a fault and the next attempt, so a reader that faults on every
#: read cannot become a process spawn loop.
RESTART_COOLDOWN_SECONDS = 5.0

#: How long a reader that has spent its faults is left alone. Long enough that a
#: wedged clipboard owner (a hung program holding it open) is not hammered, short
#: enough that the capability comes back without restarting Hermus.
FAULT_MEMORY_SECONDS = 600.0

#: Clipboard formats this module has reason to name.
CF_TEXT = 1
CF_BITMAP = 2
CF_OEMTEXT = 7
CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
CF_DIBV5 = 17

#: The only formats whose handle is an HGLOBAL this process may size, lock and
#: read. Every other clipboard handle is some other object entirely — a GDI
#: bitmap, a metafile — and handing one to ``GlobalSize`` is the fault this
#: module exists to avoid.
HGLOBAL_FORMATS = frozenset({CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_DIB, CF_DIBV5})

TEXT_FORMATS = (CF_UNICODETEXT, CF_TEXT, CF_OEMTEXT)
IMAGE_FORMATS = (CF_DIB, CF_DIBV5)

#: A clipboard with more formats than this is not a clipboard anyone is using;
#: the enumeration stops rather than trusting it.
MAX_FORMATS = 512

_EOF = object()


def _unavailable(reason: str) -> dict[str, Any]:
    return {"ok": False, "reason": reason[:200]}


# ---------------------------------------------------------------------------
# The read itself, against a seam the tests can fake
# ---------------------------------------------------------------------------


class ClipboardApi:
    """The Win32 clipboard calls one read makes.

    :class:`Win32Clipboard` is the only implementation that talks to Windows;
    the tests supply a fake that records the calls it receives, which is how the
    pairing rules below are proved without a real clipboard.
    """

    def open_clipboard(self) -> bool:
        raise NotImplementedError

    def close_clipboard(self) -> None:
        raise NotImplementedError

    def formats(self) -> list[int]:
        raise NotImplementedError

    def data(self, format_id: int) -> int | None:
        raise NotImplementedError

    def size(self, handle: int) -> int:
        raise NotImplementedError

    def lock(self, handle: int) -> int | None:
        raise NotImplementedError

    def unlock(self, handle: int) -> None:
        raise NotImplementedError

    def read_bytes(self, pointer: int, count: int) -> bytes:
        raise NotImplementedError


def read_clipboard(api: ClipboardApi) -> dict[str, Any]:
    """One read: ``{"ok": true, "value": {...}}`` or ``{"ok": false, "reason": ...}``.

    Contents are never returned, only a kind, a one-way digest and a length.
    """
    if not api.open_clipboard():
        return _unavailable("clipboard is locked by another process")
    try:
        formats = set(api.formats())
        if not formats:
            return {"ok": True, "value": {"kind": "empty", "hash": None, "length": 0}}
        text_format = next((fmt for fmt in TEXT_FORMATS if fmt in formats), None)
        if text_format is not None:
            return {"ok": True, "value": _text_summary(api, text_format)}
        image_format = next((fmt for fmt in IMAGE_FORMATS if fmt in formats), None)
        if image_format is not None:
            return {"ok": True, "value": _image_summary(api, image_format)}
        if CF_BITMAP in formats:
            # A GDI bitmap handle: presence only. It has no size this process can
            # ask for and no bytes it may read.
            return {"ok": True, "value": {"kind": "image", "hash": None, "length": 0}}
        if CF_HDROP in formats:
            return {"ok": True, "value": {"kind": "files", "hash": None, "length": len(formats)}}
        return {"ok": True, "value": {"kind": "other", "hash": None, "length": len(formats)}}
    except Exception as exc:  # noqa: BLE001 - a read that fails is a reading, not a crash
        return _unavailable(f"{type(exc).__name__}: {exc}")
    finally:
        api.close_clipboard()


def _text_summary(api: ClipboardApi, format_id: int) -> dict[str, Any]:
    handle = api.data(format_id)
    if not handle:
        return {"kind": "text", "hash": None, "length": 0}
    size = max(0, int(api.size(handle)))
    if size == 0:
        return {"kind": "text", "hash": None, "length": 0}
    count = min(size, READ_LIMIT_BYTES)
    pointer = api.lock(handle)
    if not pointer:
        # A lock that failed locked nothing: unlocking it would decrement a lock
        # count that was never taken.
        return {"kind": "text", "hash": None, "length": 0}
    try:
        chunk = api.read_bytes(pointer, count)
    finally:
        api.unlock(handle)
    encoding = "utf-16-le" if format_id == CF_UNICODETEXT else "cp1252"
    text = chunk.decode(encoding, "replace").split("\x00", 1)[0]
    digest = hashlib.sha256(b"text:%d:" % size + chunk).hexdigest()[:16]
    return {"kind": "text", "hash": digest, "length": len(text)}


def _image_summary(api: ClipboardApi, format_id: int) -> dict[str, Any]:
    handle = api.data(format_id)
    size = max(0, int(api.size(handle))) if handle else 0
    digest = hashlib.sha256(b"image:%d" % size).hexdigest()[:16]
    return {"kind": "image", "hash": digest, "length": size}


class Win32Clipboard(ClipboardApi):
    """The real calls, with every prototype declared and every handle treated as foreign."""

    def __init__(self) -> None:
        from ctypes import wintypes

        handle = ctypes.c_void_p
        self._handle = handle
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32, kernel32 = self._user32, self._kernel32
        # Handles are pointer-sized; the default 32-bit int return truncates one
        # and turns every later call on it into an access violation.
        user32.OpenClipboard.argtypes = [handle]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.EnumClipboardFormats.argtypes = [ctypes.c_uint]
        user32.EnumClipboardFormats.restype = ctypes.c_uint
        user32.GetClipboardData.argtypes = [ctypes.c_uint]
        user32.GetClipboardData.restype = handle
        kernel32.GlobalSize.argtypes = [handle]
        kernel32.GlobalSize.restype = ctypes.c_size_t
        kernel32.GlobalLock.argtypes = [handle]
        kernel32.GlobalLock.restype = handle
        kernel32.GlobalUnlock.argtypes = [handle]
        kernel32.GlobalUnlock.restype = wintypes.BOOL

    def open_clipboard(self) -> bool:
        return bool(self._user32.OpenClipboard(None))

    def close_clipboard(self) -> None:
        self._user32.CloseClipboard()

    def formats(self) -> list[int]:
        found: list[int] = []
        current = 0
        while len(found) < MAX_FORMATS:
            current = int(self._user32.EnumClipboardFormats(current))
            if not current:
                break
            found.append(current)
        return found

    def data(self, format_id: int) -> int | None:
        if format_id not in HGLOBAL_FORMATS:
            raise ValueError(f"format {format_id} does not carry a memory handle")
        handle = self._user32.GetClipboardData(format_id)
        return int(handle) if handle else None

    def size(self, handle: int) -> int:
        return int(self._kernel32.GlobalSize(self._handle(handle)) or 0)

    def lock(self, handle: int) -> int | None:
        pointer = self._kernel32.GlobalLock(self._handle(handle))
        return int(pointer) if pointer else None

    def unlock(self, handle: int) -> None:
        self._kernel32.GlobalUnlock(self._handle(handle))

    def read_bytes(self, pointer: int, count: int) -> bytes:
        return ctypes.string_at(pointer, count)


# ---------------------------------------------------------------------------
# The child process: one JSON line per request line
# ---------------------------------------------------------------------------


def main() -> int:
    api = Win32Clipboard()
    out = sys.stdout
    for line in sys.stdin:
        if not line.strip():
            continue
        if line.strip() == "quit":
            break
        try:
            payload = read_clipboard(api)
        except Exception as exc:  # noqa: BLE001 - the parent must get an answer, not a corpse
            payload = _unavailable(f"{type(exc).__name__}: {exc}")
        out.write(json.dumps(payload) + "\n")
        out.flush()
    return 0


# ---------------------------------------------------------------------------
# The parent side: supervise that child
# ---------------------------------------------------------------------------


def _default_command() -> list[str] | None:
    if getattr(sys, "frozen", False):
        # A frozen build has no interpreter to run this file with. Say so rather
        # than pretending the clipboard is unreadable for another reason.
        return None
    return [sys.executable, str(Path(__file__).with_name("clipboard_reader.py"))]


def _pump(stream, sink: queue.Queue) -> None:
    try:
        for line in stream:
            sink.put(line)
    except Exception:  # noqa: BLE001 - a closed pipe is the child going away
        pass
    finally:
        sink.put(_EOF)


class ClipboardReader:
    """The clipboard, read in a child process so a native fault costs only that child."""

    def __init__(
        self,
        *,
        command: list[str] | None = None,
        timeout: float = RESPONSE_TIMEOUT_SECONDS,
        max_faults: int = MAX_FAULTS,
    ) -> None:
        self._command = list(command) if command is not None else _default_command()
        self._timeout = float(timeout)
        self._max_faults = max(1, int(max_faults))
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._reply: queue.Queue | None = None
        self._faults = 0
        self._last_fault = 0.0
        self._reason = ""
        atexit.register(self.close)

    # -- public -------------------------------------------------------------

    @property
    def faults(self) -> int:
        return self._faults

    def read(self) -> tuple[dict[str, Any] | None, str | None]:
        """The clipboard value, or the reason this process cannot have it."""
        with self._lock:
            if self._faults >= self._max_faults and time.monotonic() - self._last_fault > FAULT_MEMORY_SECONDS:
                self._faults = 0
                self._reason = ""
            if self._faults >= self._max_faults:
                return None, self._reason or "the clipboard reader has stopped"
            process = self._ensure_locked()
            if process is None:
                return None, self._reason or "the clipboard reader is unavailable"
            line = self._exchange_locked(process)
            if line is None:
                return None, self._reason or "the clipboard reader is unavailable"
            if line is _EOF:
                self._fault_locked(process, "exited")
                return None, self._reason
            payload = self._parse(line)
            if payload is None:
                self._fault_locked(process, "sent a reply this build cannot read")
                return None, self._reason
            if not payload.get("ok"):
                return None, str(payload.get("reason") or "clipboard is not readable")[:200]
            self._faults = 0
            self._reason = ""
            return payload.get("value") or {}, None

    def close(self) -> None:
        with self._lock:
            self._discard_locked()

    # -- internals (called with the lock held) ------------------------------

    def _ensure_locked(self) -> subprocess.Popen | None:
        if self._process is not None:
            if self._process.poll() is None:
                return self._process
            code = self._process.returncode
            self._discard_locked()
            self._faults += 1
            self._last_fault = time.monotonic()
            self._describe_locked(f"exited with code {_hex(code)}")
            return None
        if self._command is None:
            self._reason = "clipboard reading needs a Python child process, and this build is frozen"
            return None
        if self._faults and time.monotonic() - self._last_fault < RESTART_COOLDOWN_SECONDS:
            return None
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=flags,
            )
        except Exception as exc:  # noqa: BLE001 - no reader is a reading, not a crash
            # A start that fails is a fault like any other, and it must record when
            # it happened: the pause that follows is only bounded if the clock is.
            self._process = None
            self._faults = self._max_faults
            self._last_fault = time.monotonic()
            self._reason = f"the clipboard reader could not start: {type(exc).__name__}: {exc}"[:200]
            return None
        self._reply = queue.Queue()
        threading.Thread(target=_pump, args=(self._process.stdout, self._reply), daemon=True).start()
        return self._process

    def _exchange_locked(self, process: subprocess.Popen) -> object | None:
        try:
            process.stdin.write("read\n")
            process.stdin.flush()
            line = self._reply.get(timeout=self._timeout)
        except queue.Empty:
            self._fault_locked(process, f"stopped answering within {self._timeout:.1f}s")
            return None
        except (BrokenPipeError, OSError, ValueError):
            self._fault_locked(process, "closed its request pipe")
            return None
        return line

    def _parse(self, line: object) -> dict[str, Any] | None:
        try:
            payload = json.loads(str(line))
        except (ValueError, TypeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _fault_locked(self, process: subprocess.Popen, why: str) -> None:
        code = ""
        try:
            if process.poll() is None:
                process.kill()
            finished = process.wait(timeout=5)
            code = f" with code {_hex(finished)}"
        except Exception:  # noqa: BLE001 - the child may already be gone
            pass
        self._discard_locked()
        self._faults += 1
        self._last_fault = time.monotonic()
        self._describe_locked(f"{why}{code}")

    def _describe_locked(self, what: str) -> None:
        if self._faults >= self._max_faults:
            paused = f"{FAULT_MEMORY_SECONDS / 60:.0f} minutes"
            self._reason = f"the clipboard reader {what} ({self._faults} times); clipboard awareness is paused for {paused}"[:200]
        else:
            self._reason = (f"the clipboard reader {what}; retrying in {RESTART_COOLDOWN_SECONDS:.0f}s")[:200]

    def _discard_locked(self) -> None:
        process, self._process = self._process, None
        self._reply = None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.kill()
        except Exception:  # noqa: BLE001
            pass
        for stream in (process.stdin, process.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            process.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


def _hex(code: int | None) -> str:
    if code is None:
        return "unknown"
    return f"{code & 0xFFFFFFFF:#010x}"


if __name__ == "__main__":
    raise SystemExit(main())
