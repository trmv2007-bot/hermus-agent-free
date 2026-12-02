"""The clipboard reader: its handle discipline, and the process that contains it.

The read is the one perception field that touches a handle another program owns,
and on Windows a wrong handle is a native heap corruption with no traceback
(measured: ``GlobalSize`` on the ``CF_BITMAP`` handle, exit ``0xC0000374``). So
these tests come in two halves: every Win32 call faked, to prove the pairing
rules; and a real child process, to prove a dying reader costs the capability
and not the caller.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from core.awareness.journal import AwarenessJournal
from core.awareness.service import AwarenessService
from core.awareness.settings import AwarenessSettings, SettingsStore
from core.connectors import clipboard_reader as cr
from core.connectors.clipboard_reader import (
    CF_BITMAP,
    CF_DIB,
    CF_HDROP,
    CF_UNICODETEXT,
    HGLOBAL_FORMATS,
    ClipboardApi,
    ClipboardReader,
    read_clipboard,
)


class FakeClipboard(ClipboardApi):
    """A clipboard that records every call and refuses a foreign handle."""

    def __init__(
        self,
        formats: list[int],
        *,
        text: bytes | None = None,
        size: int | None = None,
        open_ok: bool = True,
        lock_ok: bool = True,
        handle: int | None = 0x1000,
        read_error: Exception | None = None,
    ) -> None:
        self.formats_value = list(formats)
        self.text = text if text is not None else "hello".encode("utf-16-le") + bytes(2)
        self.declared_size = size
        self.open_ok = open_ok
        self.lock_ok = lock_ok
        self.handle_value = handle
        self.read_error = read_error
        self.calls: list[tuple] = []
        self.closed = False
        self.locked = 0
        self.read_count = -1

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def _record(self, name: str, *args) -> None:
        if self.closed:
            raise AssertionError(f"{name} was called after CloseClipboard")
        self.calls.append((name, *args))

    def open_clipboard(self) -> bool:
        self.calls.append(("open",))
        if not self.open_ok:
            return False
        self.closed = False
        return True

    def close_clipboard(self) -> None:
        self.calls.append(("close",))
        self.closed = True

    def formats(self) -> list[int]:
        self._record("formats")
        return list(self.formats_value)

    def data(self, format_id: int):
        self._record("data", format_id)
        if format_id not in HGLOBAL_FORMATS:
            raise AssertionError(f"format {format_id} does not carry a memory handle")
        return self.handle_value

    def size(self, handle: int) -> int:
        self._record("size", handle)
        return self.declared_size if self.declared_size is not None else len(self.text)

    def lock(self, handle: int):
        self._record("lock", handle)
        if not self.lock_ok:
            return None
        self.locked += 1
        return 0x2000

    def unlock(self, handle: int) -> None:
        self._record("unlock", handle)
        self.locked -= 1

    def read_bytes(self, pointer: int, count: int) -> bytes:
        self._record("read", count)
        self.read_count = count
        if self.read_error is not None:
            raise self.read_error
        return self.text[:count]


# -- the pairing rules ------------------------------------------------------------


def test_a_text_read_pairs_every_open_with_a_close_and_every_lock_with_one_unlock():
    api = FakeClipboard([CF_UNICODETEXT])

    payload = read_clipboard(api)

    assert api.names() == ["open", "formats", "data", "size", "lock", "read", "unlock", "close"]
    assert api.locked == 0
    assert api.closed is True
    assert payload["ok"] is True
    assert payload["value"]["kind"] == "text"
    assert payload["value"]["length"] == 5
    assert payload["value"]["hash"]


def test_an_empty_clipboard_is_closed_without_touching_a_handle():
    api = FakeClipboard([])

    payload = read_clipboard(api)

    assert api.names() == ["open", "formats", "close"]
    assert payload == {"ok": True, "value": {"kind": "empty", "hash": None, "length": 0}}


def test_a_refused_open_reports_the_lock_and_never_closes():
    api = FakeClipboard([CF_UNICODETEXT], open_ok=False)

    payload = read_clipboard(api)

    assert api.names() == ["open"]
    assert payload["ok"] is False
    assert "locked by another process" in payload["reason"]


def test_an_exception_mid_read_still_unlocks_and_closes():
    api = FakeClipboard([CF_UNICODETEXT], read_error=RuntimeError("buffer gone"))

    payload = read_clipboard(api)

    assert payload["ok"] is False
    assert "buffer gone" in payload["reason"]
    assert "unlock" in api.names()
    assert api.locked == 0
    assert api.names()[-1] == "close"
    assert api.closed is True


def test_a_failed_lock_is_not_unlocked():
    api = FakeClipboard([CF_UNICODETEXT], lock_ok=False)

    payload = read_clipboard(api)

    assert "lock" in api.names()
    assert "unlock" not in api.names()
    assert payload["value"] == {"kind": "text", "hash": None, "length": 0}


def test_a_missing_handle_is_reported_without_a_size_or_a_lock():
    api = FakeClipboard([CF_UNICODETEXT], handle=None)

    payload = read_clipboard(api)

    assert "size" not in api.names()
    assert "lock" not in api.names()
    assert payload["value"] == {"kind": "text", "hash": None, "length": 0}


def test_a_zero_sized_text_handle_is_never_locked():
    api = FakeClipboard([CF_UNICODETEXT], size=0)

    payload = read_clipboard(api)

    assert "lock" not in api.names()
    assert payload["value"]["length"] == 0


def test_a_bitmap_handle_is_never_sized_locked_or_read():
    """CF_BITMAP is a GDI handle. Sizing it is the fault that killed the gateway."""
    api = FakeClipboard([CF_BITMAP])

    payload = read_clipboard(api)

    assert api.names() == ["open", "formats", "close"]
    assert payload["value"] == {"kind": "image", "hash": None, "length": 0}


def test_a_dib_handle_is_sized_but_never_locked():
    api = FakeClipboard([CF_DIB], size=4096)

    payload = read_clipboard(api)

    assert "size" in api.names()
    assert "lock" not in api.names()
    assert payload["value"]["kind"] == "image"
    assert payload["value"]["length"] == 4096
    assert payload["value"]["hash"]


def test_a_dib_beside_its_synthesised_bitmap_prefers_the_memory_handle():
    api = FakeClipboard([CF_DIB, CF_BITMAP], size=512)

    payload = read_clipboard(api)

    assert "size" in api.names()
    assert payload["value"]["length"] == 512


def test_a_large_clipboard_is_read_only_up_to_the_bound():
    api = FakeClipboard([CF_UNICODETEXT], size=300 * 1024 * 1024)

    payload = read_clipboard(api)

    assert api.read_count == cr.READ_LIMIT_BYTES
    assert payload["value"]["hash"]


def test_a_file_drop_is_named_without_a_handle_read():
    api = FakeClipboard([CF_HDROP, 49161])

    payload = read_clipboard(api)

    assert api.names() == ["open", "formats", "close"]
    assert payload["value"]["kind"] == "files"


def test_ansi_text_is_decoded_as_ansi():
    api = FakeClipboard([cr.CF_TEXT], text=b"hi\x00")

    payload = read_clipboard(api)

    assert payload["value"]["kind"] == "text"
    assert payload["value"]["length"] == 2
    assert payload["value"]["hash"]


# -- containment ------------------------------------------------------------------

GOOD_CHILD = """\
import sys, json

for line in sys.stdin:
    reply = {"ok": True, "value": {"kind": "text", "hash": "abc", "length": 3}}
    sys.stdout.write(json.dumps(reply) + chr(10))
    sys.stdout.flush()
"""

DYING_CHILD = """\
import sys, os

sys.stdin.readline()
os._exit(3)
"""

WEDGED_CHILD = """\
import sys, time

sys.stdin.readline()
time.sleep(60)
"""


def _child(tmp_path, name: str, program: str) -> list[str]:
    """A fixture program on disk, never on the command line (CONTRIBUTING.md)."""
    script = tmp_path / name
    script.write_text(program, encoding="utf-8")
    return [sys.executable, str(script)]


class ReaderDesktop:
    """A desktop whose clipboard field comes from a real reader process."""

    name = "fake+reader"

    def __init__(self, reader: ClipboardReader) -> None:
        self.reader = reader

    def focused_window(self):
        return {"title": "main.py", "process": "Code.exe", "pid": 1, "rect": None, "fullscreen": False}, None

    def visible_windows(self, limit: int = 40):
        return [{"title": "main.py", "process": "Code.exe", "pid": 1}], None

    def power(self):
        return {"on_ac": True, "percent": 80, "seconds_left": None}, None

    def idle_seconds(self):
        return 1.0, None

    def displays(self):
        return [{"width": 1920, "height": 1080, "work_width": 1920, "work_height": 1040, "primary": True, "scale": 1.0}], None

    def clipboard(self):
        return self.reader.read()


def _service(tmp_path, provider) -> AwarenessService:
    store = SettingsStore(tmp_path / "settings.json")
    store.save(AwarenessSettings())
    return AwarenessService(
        provider=provider,
        store=store,
        journal=AwarenessJournal(tmp_path / "journal.jsonl"),
        poll_interval=0.0,
    )


def test_a_working_reader_answers_repeatedly_from_one_child(tmp_path):
    reader = ClipboardReader(command=_child(tmp_path, "good.py", GOOD_CHILD), timeout=5.0)
    try:
        first, first_reason = reader.read()
        second, second_reason = reader.read()
    finally:
        reader.close()

    assert (first_reason, second_reason) == (None, None)
    assert first == {"kind": "text", "hash": "abc", "length": 3}
    assert second == first
    assert reader.faults == 0


def test_a_reader_that_dies_marks_the_capability_unavailable_and_the_service_still_serves(tmp_path):
    reader = ClipboardReader(command=_child(tmp_path, "dying.py", DYING_CHILD), timeout=5.0)
    service = _service(tmp_path, ReaderDesktop(reader))
    try:
        first = service.poll_once()["snapshot"]
        second = service.poll_once()["snapshot"]
    finally:
        reader.close()

    assert first["clipboard"]["ok"] is False
    assert "reader" in first["clipboard"]["reason"]
    assert first["windows"]["ok"] is True
    assert first["focused"]["ok"] is True
    assert second["clipboard"]["ok"] is False


def test_a_reader_that_stops_answering_is_a_fault_not_a_hang(tmp_path):
    reader = ClipboardReader(command=_child(tmp_path, "wedged.py", WEDGED_CHILD), timeout=0.2)
    try:
        value, reason = reader.read()
    finally:
        reader.close()

    assert value is None
    assert "answering" in reason
    assert reader.faults == 1


def test_a_reader_past_its_fault_limit_stops_trying_and_says_so(tmp_path):
    reader = ClipboardReader(command=_child(tmp_path, "dying.py", DYING_CHILD), timeout=5.0, max_faults=1)
    try:
        reader.read()
        value, reason = reader.read()
    finally:
        reader.close()

    assert value is None
    assert "paused for 10 minutes" in reason
    assert reader.faults == 1


def test_a_reader_that_spent_its_faults_tries_again_once_the_fault_is_old(tmp_path):
    reader = ClipboardReader(command=_child(tmp_path, "dying.py", DYING_CHILD), timeout=5.0, max_faults=1)
    try:
        reader.read()
        reader._last_fault = time.monotonic() - cr.FAULT_MEMORY_SECONDS - 1.0
        reader.read()
    finally:
        reader.close()

    assert reader.faults == 1, "an ancient fault must not keep the reader switched off forever"


def test_a_reader_that_cannot_start_pauses_instead_of_respawning_every_poll(tmp_path):
    reader = ClipboardReader(command=[str(tmp_path / "not-a-program")], timeout=5.0, max_faults=1)
    value, reason = reader.read()
    value_again, reason_again = reader.read()

    assert value is None and value_again is None
    assert "could not start" in reason
    assert reason_again == reason
    assert reader.faults == 1
    assert reader._last_fault > 0, "a failed start must record when it happened, or the pause never bounds a retry"


def test_a_frozen_build_reports_why_it_cannot_read(monkeypatch):
    monkeypatch.setattr(cr, "_default_command", lambda: None)
    reader = ClipboardReader()
    value, reason = reader.read()

    assert value is None
    assert "frozen" in reason


def test_the_child_script_is_importable_without_hermus():
    """The child is started by path, so importing it may not pull in the package."""
    source = Path(cr.__file__).with_name("clipboard_reader.py").read_text(encoding="utf-8")
    imports = [line for line in source.splitlines() if line.startswith(("import ", "from ")) and "core" in line]

    assert imports == []
