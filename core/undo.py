"""Undo as a guarantee, not a feature.

Every mutating action the tool path can perform is journaled *before* it runs:
the exact prior bytes go into a content-addressed blob store, the inverse steps
go into a journal entry, and only then is the action allowed to proceed. If the
inverse of an action cannot be known — a shell command outside a git work tree,
a file above the journaling size cap, a pointer action that moved the cursor —
the entry says so *before* the fact, and the action is recorded as
``not_reversible`` instead of pretending it can be taken back.

Layout (under the workspace root, next to ``checkpoints/``)::

    <workspace>/undo/
        entries/<id>.json      # one entry per action: state, steps, targets
        blobs/<sha256>         # content-addressed prior bytes

The store is bounded: at most :data:`MAX_ENTRIES` entries and
:data:`MAX_STORE_BYTES` on disk, oldest first when trimming. Undoing an entry
verifies that the live state still matches what the action left behind, so an
undo can never overwrite a newer edit by the person; ``force=True`` is the
explicit override.

The five mutating classes the tool path can reach, and what an inverse means
for each:

* file write / append / edit / delete / move — exact prior bytes at the same path
* directory creation / removal — recreated or removed, deepest first
* shell command inside a git work tree — pre-state captured through git, with
  every touched path restored from journaled bytes and HEAD
* settings and policy changes — the prior value of the changed key
* computer control — declared not reversible before the pointer moves

The five ways an undo can fail, and what this module does about each
-------------------------------------------------------------------

An entry is written *before* the action, so the inverse exists even when the
action does not finish. That single ordering is what the rest follows from:

1. **Partial success.** A multi-step action (a shell command whose third `mv`
   fails) changes some paths and then errors. The pre-state was captured, so the
   inverse is built anyway and the entry is sealed ``partial``: undoable, with
   the failure recorded. It is never ``failed`` with no steps.
2. **Succeeds, then reports an error.** The tool crashed after the write. The
   live state is compared against the journaled prior bytes: the effect happened,
   so the entry is ``partial`` and undo restores the prior bytes.
3. **The process dies mid-action.** The pre-written entry survives, owned by a
   pid and process token that are gone. :meth:`UndoJournal.recover` finds such
   entries on the next run and undoes them; ``undo_last`` also treats one as the
   newest undoable action.
4. **The file changed under us.** *Policy: refuse, and say which file and why.*
   Undo never overwrites a newer edit by the person. The refusal names the path,
   what it was and what it is now, and that the current content was left alone;
   ``force=True`` is the explicit override, and nothing else clears it.
5. **The rollback itself fails halfway.** Each applied step is marked done and
   the entry is rewritten after every step, so a failed undo leaves a resumable
   entry rather than a spent one: the next call skips what already landed,
   retries what did not, and retries are no-ops for steps already restored. The
   result lists every path that could not be put back.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ENTRIES = 200
MAX_STORE_BYTES = 64 * 1024 * 1024
MAX_BLOB_BYTES = 8 * 1024 * 1024
MAX_GIT_PATHS = 2000

PENDING = "pending"
APPLIED = "applied"
PARTIAL = "partial"
NOT_REVERSIBLE = "not_reversible"
FAILED = "failed"
UNDONE = "undone"
ABORTED = "aborted"

# The states a "take it back" can start from: sealed (applied), applied with a
# recorded failure (partial), or a crashed action's unsealed entry (pending).
UNDOABLE_STATES = (APPLIED, PARTIAL)

FILE_WRITE_TOOLS = frozenset({"file_write", "write_file", "create_file", "overwrite_file"})
FILE_APPEND_TOOLS = frozenset({"append_file", "file_append"})
FILE_EDIT_TOOLS = frozenset({"file_edit", "str_replace", "edit_file"})
FILE_DELETE_TOOLS = frozenset({"delete_file", "file_delete", "remove_file"})
FILE_MOVE_TOOLS = frozenset({"move_file", "file_move", "rename_file"})
SHELL_TOOLS = frozenset({"shell_execute", "shell", "run_backend"})

# Tools whose whole effect is one record file the product owns. The file's prior
# bytes are journaled before the change and written back on undo, with the same
# proof as a file write: an undo refuses when something else has edited the file
# since, so a newer change is never clobbered.
DASHBOARD_TOOLS = frozenset(
    {
        "dashboard_add_panel",
        "dashboard_update_panel",
        "dashboard_move_panel",
        "dashboard_remove_panel",
        "dashboard_update_tab",
    }
)
FILE_STATE_TOOLS = DASHBOARD_TOOLS

MISSION_TOOLS = frozenset({"mission_resume"})
# One finding is one line appended to a run's findings file, so the inverse is the
# file's prior bytes — the same shape as the control-room layout file.
PENTEST_TOOLS = frozenset({"pentest_add_finding"})
# A recording is one file the product owns, at a path the recording policy
# resolves (and confines) before the write — the same shape as the layout file.
RECORDING_TOOLS = frozenset({"screen_record_save"})
# The public-API catalog refresh writes one cache file, atomically.
PUBLIC_API_TOOLS = frozenset({"public_api_refresh"})
FILE_STATE_TOOLS = DASHBOARD_TOOLS | MISSION_TOOLS | RECORDING_TOOLS | PENTEST_TOOLS | PUBLIC_API_TOOLS

# Tools whose whole effect is new files under one directory the product owns,
# named by the call itself (a minted id, a uuid). The journal snapshots the
# directory before the call, so "this file was not there before" is a fact it can
# prove afterwards, and the inverse is "remove the files this call created" —
# digest-checked, because a file edited since is not ours to delete.
DIR_SNAPSHOT_TOOLS: dict[str, str] = {
    "mission_start": "missions",
    "pentest_create_run": "pentest_runs",
    "speech_synthesize": "speech",
    "speech_clone_prompt_create": "speech_prompts",
    "avatar_synthesize_audio": "avatar_audio",
}

# A memory write either creates a row or bumps one. Curated memory is addressed
# by its unique key, typed memory by the id it mints; which happened is only
# visible in the state before the call, so that is what is journaled.
MEMORY_ROW_TOOLS: dict[str, str] = {
    "memory_add": "curated",
    "memory2_remember": "typed",
    "memory_update": "typed",
    "memory_forget": "typed",
}
# Row tools addressed by an existing memory id rather than by content: the
# journal snapshots that row before the call, and the undo puts it back (or
# re-inserts it after a forget) while its editable fields are still unchanged.
MEMORY_ID_TOOLS = frozenset({"memory_update", "memory_forget"})

# The semantic index mints a chunk id per text, so "which rows did this call add"
# is a set the journal can hold before the call and diff afterwards.
EMBEDDING_ADD_TOOLS = frozenset({"embeddings_add"})
EMBEDDING_PREFIX_TOOLS = frozenset({"embeddings_ingest", "memory_ingest"})
EMBEDDING_TOOLS = EMBEDDING_ADD_TOOLS | EMBEDDING_PREFIX_TOOLS
EMBEDDING_SNAPSHOT_LIMIT = 5000

# Checkpoints are the product's own snapshot system, so they can undo each other:
# a new checkpoint is taken back by deleting it, and a restore is taken back by
# the checkpoint taken before it ran.
CHECKPOINT_TOOLS = frozenset({"rollback_checkpoint", "rollback_restore"})

# A watcher is the one thing whose inverse is another tool, and the pair is a
# closed set. Nothing else in the journal may call a tool.
INVERSE_TOOLS: dict[str, tuple[str, dict[str, Any]]] = {
    "start_self_improvement_background_checker": ("stop_self_improvement_background_checker", {}),
    "stop_self_improvement_background_checker": ("start_self_improvement_background_checker", {}),
}

MUTATING_TOOLS = (
    FILE_WRITE_TOOLS
    | FILE_APPEND_TOOLS
    | FILE_EDIT_TOOLS
    | FILE_DELETE_TOOLS
    | FILE_MOVE_TOOLS
    | SHELL_TOOLS
    | FILE_STATE_TOOLS
    | frozenset(DIR_SNAPSHOT_TOOLS)
    | frozenset(INVERSE_TOOLS)
    | frozenset(MEMORY_ROW_TOOLS)
    | EMBEDDING_TOOLS
    | CHECKPOINT_TOOLS
)

_PATH_KEYS = ("path", "file", "filename", "target")
_DEST_KEYS = ("destination", "dst", "dest", "to", "new_path")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return f"undo_{int(time.time() * 1000)}_{os.getpid():d}_{secrets.token_hex(2)}"


# The process that wrote an entry, so a later process can tell a crashed
# action's unsealed entry from one another live process is still executing.
# The token separates this process from an earlier one that reused its pid.
_PROCESS_TOKEN = secrets.token_hex(8)
_HOSTNAME = socket.gethostname()


def _owner() -> dict[str, Any]:
    return {"pid": os.getpid(), "token": _PROCESS_TOKEN, "host": _HOSTNAME}


def _pid_alive(pid: int) -> bool:
    """Whether ``pid`` is a running process, without ever signalling or killing it."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel32.GetLastError() == 5  # access denied means it exists
        try:
            # A terminated process keeps its object alive while any handle is
            # open, so a successful OpenProcess is not proof of life: the exit
            # code is. STILL_ACTIVE (259) means it is running.
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _owner_status(owner: dict[str, Any] | None) -> str:
    """``live``, ``gone``, or ``unknown`` for the process that wrote an entry."""
    if not owner:
        return "unknown"
    host = str(owner.get("host") or "")
    if host and host != _HOSTNAME:
        return "unknown"
    try:
        pid = int(owner.get("pid") or 0)
    except (TypeError, ValueError):
        return "unknown"
    if pid == os.getpid():
        return "live" if owner.get("token") == _PROCESS_TOKEN else "gone"
    return "live" if _pid_alive(pid) else "gone"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path | str) -> str | None:
    """sha256 of a file's bytes, or ``None`` when it cannot be read."""
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def live_state(path: Path | str) -> dict[str, Any]:
    """What is at ``path`` right now, in the shape steps store as ``expected``."""
    p = Path(path)
    if p.is_dir():
        return {"exists": True, "dir": True, "sha256": None}
    digest = file_sha256(p)
    return {"exists": digest is not None, "dir": False, "sha256": digest}


def _matches(path: Path | str, expected: dict[str, Any] | None) -> bool:
    if not expected:
        return True
    return live_state(path) == expected


@dataclass
class UndoEntry:
    """One journaled action: what ran, what would take it back, and where it stands."""

    id: str
    created_at: str
    tool: str
    kind: str
    description: str
    targets: list[str] = field(default_factory=list)
    reversible: bool = False
    reason: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    state: str = PENDING
    undone_at: str = ""
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UndoEntry:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def summary(self) -> dict[str, Any]:
        """The entry as the product shows it: no blob paths, no internal diff."""
        return {
            "id": self.id,
            "created_at": self.created_at,
            "tool": self.tool,
            "kind": self.kind,
            "description": self.description,
            "targets": list(self.targets),
            "reversible": self.reversible,
            "reason": self.reason,
            "state": self.state,
            "undone_at": self.undone_at,
            "step_count": len(self.steps),
            "steps_done": sum(1 for step in self.steps if step.get("done")),
            "error": self.error,
        }

    def steps_remaining(self) -> int:
        return sum(1 for step in self.steps if not step.get("done"))


def _path_arg(args: dict[str, Any], keys: tuple[str, ...] = _PATH_KEYS) -> str | None:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _missing_ancestors(path: Path) -> list[Path]:
    """Directories above ``path`` that do not exist yet, shallowest first."""
    missing: list[Path] = []
    current = path.parent
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    return list(reversed(missing))


def _no_preserve(path: Path) -> Any:
    raise PreserveUnavailableError(f"{path} has no journal available to save its current bytes")


def _step_path(step: dict[str, Any]) -> str | None:
    value = step.get("path") or step.get("src")
    return str(value) if value else None


def _changed_since(action: str, path: Path, expected: dict[str, Any] | None, live: dict[str, Any]) -> str:
    """The refusal a person can act on: which file, what changed, what to do."""
    prior = (expected or {}).get("sha256")
    now = live.get("sha256")
    when = ""
    size = ""
    try:
        stat = path.stat()
        when = datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        size = f"{stat.st_size} bytes"
    except OSError:
        pass
    was = f"sha256 {prior[:12]}" if prior else ("absent" if not (expected or {}).get("exists", True) else "unreadable")
    is_now = f"sha256 {now[:12]}" if now else ("a directory" if live.get("dir") else "absent")
    current = f"{size}, written {when}" if size and when else size or when or "unknown content"
    return (
        f"{path} changed after the {action}, so undo left it untouched"
        f" ({current}; {is_now}, was {was}). The action's own bytes are still in the journal. "
        f"Move the newer file aside, or rerun undo with force=true to overwrite it."
    )


class UndoJournal:
    """Bounded, atomic journal of inverses for mutating actions."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        max_entries: int = MAX_ENTRIES,
        max_store_bytes: int = MAX_STORE_BYTES,
        max_blob_bytes: int = MAX_BLOB_BYTES,
    ):
        if root is None:
            from .workspace import workspace

            root = workspace.dirs["undo"]
        self.root = Path(root)
        self.entries_dir = self.root / "entries"
        self.blobs_dir = self.root / "blobs"
        self.max_entries = int(max_entries)
        self.max_store_bytes = int(max_store_bytes)
        self.max_blob_bytes = int(max_blob_bytes)
        self._lock = threading.RLock()
        self.entries_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)

    # -- blobs ----------------------------------------------------------
    def put_blob(self, data: bytes) -> str:
        digest = sha256_bytes(data)
        dest = self.blobs_dir / digest
        if not dest.exists():
            tmp = dest.with_name(f"{digest}.{os.getpid()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
        return digest

    def get_blob(self, digest: str) -> bytes:
        data = (self.blobs_dir / digest).read_bytes()
        if sha256_bytes(data) != digest:
            raise ValueError(f"journal blob {digest} is corrupt")
        return data

    # -- entries --------------------------------------------------------
    def _entry_path(self, entry_id: str) -> Path:
        return self.entries_dir / f"{entry_id}.json"

    def _write(self, entry: UndoEntry) -> None:
        path = self._entry_path(entry.id)
        tmp = path.with_name(f"{entry.id}.json.tmp")
        tmp.write_text(json.dumps(entry.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)

    def begin(
        self,
        *,
        tool: str,
        kind: str,
        description: str,
        targets: list[str] | tuple[str, ...] = (),
        steps: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        reversible: bool = True,
        reason: str = "",
        meta: dict[str, Any] | None = None,
        deferred_steps: bool = False,
    ) -> UndoEntry:
        """Journal an intent before anything is touched.

        ``steps`` are listed in the order the action created its effects; the
        undo applies them in reverse. An entry with no steps cannot claim to be
        reversible unless it passes ``deferred_steps`` — the shape of a shell
        command's inverse is only known once the command has run.
        """
        steps = [dict(step) for step in steps]
        claimable = bool(reversible) and (bool(steps) or deferred_steps)
        meta = dict(meta or {})
        meta.setdefault("owner", _owner())
        # An action seals its own entry when it records what it left; until then
        # the inverse can only be rebuilt from the pre-state written here.
        meta.setdefault("sealed", False)
        entry = UndoEntry(
            id=_new_id(),
            created_at=_now(),
            tool=str(tool),
            kind=str(kind),
            description=str(description),
            targets=[str(t) for t in targets],
            steps=steps,
            reversible=claimable,
            reason="" if claimable else (reason or "no known inverse"),
            meta=meta,
        )
        with self._lock:
            self._write(entry)
        return entry

    def finalize(
        self,
        entry: UndoEntry,
        *,
        ok: bool = True,
        note: str = "",
        steps: list[dict] | None = None,
        effect: bool | None = None,
    ) -> UndoEntry:
        """Seal an entry after the action: record the state it left behind.

        ``effect`` is what the journal observed on disk — ``True`` when the
        action changed something, ``False`` when it changed nothing, ``None``
        when that cannot be told. A failed action that still changed paths is
        sealed ``partial`` (undoable, failure recorded), never ``failed``, so a
        half-applied batch can always be taken back.
        """
        with self._lock:
            if steps is not None:
                entry.steps = [dict(step) for step in steps]
            # Sealed means the action recorded what it left behind. An entry that
            # never got here belongs to a process that died, and its steps can
            # only be undone against the evidence written before the action —
            # which a later state change must not quietly drop.
            entry.meta["sealed"] = True
            if not ok and effect is False:
                entry.state = FAILED
                entry.error = note or entry.error or "action failed"
            elif entry.reversible:
                for step in entry.steps:
                    verify = step.get("verify")
                    if verify:
                        step["expected"] = live_state(verify)
                entry.state = APPLIED if ok else PARTIAL
                if note:
                    entry.error = note
            else:
                entry.state = NOT_REVERSIBLE
                if not entry.reason:
                    entry.reason = note or "no known inverse"
                if note:
                    entry.error = note
            self._write(entry)
            self.prune()
        return entry

    def abort(self, entry: UndoEntry, reason: str) -> UndoEntry:
        """Mark an entry whose action was prevented from running (brake, refusal)."""
        with self._lock:
            entry.state = ABORTED
            entry.error = str(reason)
            self._write(entry)
        return entry

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            entries = self._load_all()
        return [entry.summary() for entry in entries[: max(1, int(limit))]]

    def get(self, entry_id: str) -> UndoEntry:
        path = self._entry_path(str(entry_id))
        if not path.exists():
            raise KeyError(f"no undo entry {entry_id}")
        return UndoEntry.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def observed_effect(self, entry: UndoEntry) -> bool | None:
        """Whether the journaled action left a trace on disk: True, False, unknown.

        This is what tells a failure apart from a no-op: a tool that reports an
        error after writing is still undoable, and one that changed nothing has
        nothing to take back.
        """
        known = False
        for step in entry.steps:
            op = str(step.get("op") or "")
            path = _step_path(step)
            if op == "restore_file" and path:
                known = True
                try:
                    prior = sha256_bytes(self.get_blob(step["blob"]))
                except (OSError, ValueError, KeyError):
                    return True
                if file_sha256(path) != prior:
                    return True
            elif op in ("remove_file", "remove_dir") and path:
                known = True
                target = Path(path)
                if target.exists():
                    if op == "remove_file":
                        return True
                    try:
                        if any(target.iterdir()):
                            return True
                    except OSError:
                        return True
            elif op == "move" and step.get("src"):
                known = True
                if not Path(step["src"]).exists():
                    return True
        return False if known else None

    def _load_all(self) -> list[UndoEntry]:
        entries: list[UndoEntry] = []
        for path in self.entries_dir.glob("*.json"):
            try:
                entries.append(UndoEntry.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except Exception:  # noqa: BLE001 - a torn entry must not hide the rest
                continue
        entries.sort(key=lambda e: (e.created_at, e.id), reverse=True)
        return entries

    def last(self) -> UndoEntry | None:
        """The newest entry a "take it back" can act on, in the order they happened.

        "Last" means the newest, so a newer action that cannot be undone is
        returned for its honest refusal rather than being skipped in favour of an
        older one the person did not mean. An entry whose action crashed before
        it was sealed counts too: the journal was written first, so a restart can
        still take that action back.
        """
        for entry in self._load_all():
            if entry.state in (APPLIED, PARTIAL, NOT_REVERSIBLE):
                return entry
            if entry.state == PENDING and self.is_orphaned(entry):
                return entry
        return None

    def pending(self) -> list[UndoEntry]:
        """Entries whose action was journaled but never sealed by its process."""
        return [entry for entry in self._load_all() if entry.state == PENDING]

    def is_orphaned(self, entry: UndoEntry) -> bool:
        """True when the process that wrote this entry is no longer running."""
        if entry.state != PENDING:
            return False
        return _owner_status(entry.meta.get("owner")) == "gone"

    def recover(self, *, force: bool = False) -> dict[str, Any]:
        """Undo every action a dead process left journaled, newest first.

        This is the restart path: an action that was interrupted by a crash is
        taken back from the journal alone, with no memory of the process that
        performed it. Entries written by a live process are left alone.
        """
        recovered: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for entry in self._load_all():
            if entry.state != PENDING:
                continue
            status = _owner_status(entry.meta.get("owner"))
            if status != "gone":
                skipped.append({"id": entry.id, "reason": f"still owned by a live process ({status})"})
                continue
            result = self._undo_entry(entry, force=force, recovered=True)
            recovered.append(
                {
                    "id": entry.id,
                    "tool": entry.tool,
                    "description": entry.description,
                    "success": bool(result.get("success")),
                    "error": result.get("error", ""),
                    "unrestored": result.get("unrestored", []),
                    "preserved": result.get("preserved", []),
                }
            )
        return {
            "success": all(item["success"] for item in recovered) if recovered else True,
            "recovered": recovered,
            "count": len(recovered),
            "skipped": skipped,
        }

    # -- undo -----------------------------------------------------------
    def undo(self, entry_id: str, *, force: bool = False) -> dict[str, Any]:
        try:
            entry = self.get(entry_id)
        except KeyError:
            return {"success": False, "error": f"no undo entry {entry_id}", "id": str(entry_id)}
        return self._undo_entry(entry, force=force)

    def undo_last(self, *, force: bool = False) -> dict[str, Any]:
        entry = self.last()
        if entry is None:
            return {"success": False, "error": "nothing to undo"}
        return self._undo_entry(entry, force=force)

    def _rebuild_steps(self, entry: UndoEntry) -> None:
        """Rebuild the inverse of a command that died before it could record one.

        A shell command's inverse is normally computed when it returns, because
        only then is it known which paths the command touched. If the process died
        first, the *pre-state* written before the command is still in the journal,
        so the inverse is computed from it now — which is exactly why the pre-state
        was written before the command ran.
        """
        if entry.kind == "checkpoint" and entry.tool == "rollback_checkpoint":
            known = set(entry.meta.get("checkpoints_before") or [])
            try:
                current = _checkpoint_ids()
            except Exception:  # noqa: BLE001 - an unreadable store leaves the entry for a person
                return
            with self._lock:
                entry.steps = [{"op": "delete_checkpoint", "checkpoint_id": cid} for cid in current if cid not in known]
                self._write(entry)
            return
        if entry.kind == "memory_row":
            snapshot = entry.meta.get("memory") or {}
            try:
                live = _memory_live_row(snapshot)
            except Exception:  # noqa: BLE001 - an unreadable store leaves the entry for a person
                return
            prior = snapshot.get("row") or None
            steps: list[dict[str, Any]] = []
            if live is not None:
                store = str(snapshot.get("store") or "")
                value = live.get("value") if store == "curated" else live.get("content")
                if prior is None:
                    if store == "curated":
                        steps = [{"op": "forget_memory", "store": store, "key": snapshot.get("key")}]
                    else:
                        row_id = int(live.get("id") or 0)
                        steps = [{"op": "forget_memory", "store": store, "row_id": row_id}] if row_id else []
                else:
                    steps = [{"op": "restore_memory", "store": store, "row": prior}]
                for step in steps:
                    step["unproven_value"] = str(value or "")[:120]
            with self._lock:
                entry.steps = steps
                self._write(entry)
            return
        if entry.kind == "embedding_rows":
            snapshot = entry.meta.get("embedding") or {}
            prefix = str(snapshot.get("prefix") or "")
            known = set(snapshot.get("ids") or [])
            try:
                from .embeddings import embedding_store

                current = embedding_store.chunk_ids(prefix)
            except Exception:  # noqa: BLE001 - an unreadable index leaves the entry for a person
                return
            with self._lock:
                entry.steps = [
                    {"op": "forget_embedding", "chunk_id": chunk_id, "source": prefix}
                    for chunk_id in current
                    if chunk_id not in known
                ]
                self._write(entry)
            return
        if entry.kind == "created_files":
            # The files were created after the snapshot but before the seal, so
            # the journal knows they appeared and cannot prove they are its own.
            # Building the steps anyway is what lets recovery report them by
            # name, and refuse to delete a file it cannot prove — the same rule
            # the unsealed path applies to every other class.
            snapshot = entry.meta.get("dir_snapshot")
            if not snapshot:
                return
            created = new_files_since(snapshot)
            with self._lock:
                entry.steps = [{"op": "remove_file", "path": str(path), "verify": str(path)} for path in created]
                self._write(entry)
            return
        pre = entry.meta.get("git_pre")
        if not pre:
            return
        steps, unknown = build_shell_inverse(self, pre, Path(entry.meta.get("cwd") or Path.cwd()))
        with self._lock:
            if unknown:
                entry.reversible = False
                entry.state = NOT_REVERSIBLE
                entry.reason = "the interrupted command's pre-state could not be rebuilt for: " + ", ".join(unknown[:10])
                entry.error = entry.reason
            else:
                entry.steps = steps
                entry.reversible = bool(steps) or entry.reversible
                if not steps:
                    entry.state = FAILED
                    entry.error = "the interrupted command left no change behind"
            self._write(entry)

    def _preserve_current(self, entry: UndoEntry, step: dict[str, Any], path: Path) -> str | None:
        """Journal the bytes an undo is about to displace, so one more undo puts them back.

        Recovery of a crashed action sometimes has to overwrite or delete bytes it
        cannot prove it wrote. Those bytes are not discarded: they are journaled in
        their own entry, whose id the result reports. When they cannot be journaled
        — too large for the blob cap, unreadable — this raises rather than returning,
        so the caller refuses instead of destroying bytes nothing can restore.
        """
        try:
            stat = path.stat()
            if not path.is_file():
                return None
            if stat.st_size > self.max_blob_bytes:
                raise PreserveUnavailableError(
                    f"{path} is {stat.st_size} bytes, above the {self.max_blob_bytes}-byte journaling cap,"
                    " so its current bytes cannot be saved"
                )
            data = path.read_bytes()
            mode = stat.st_mode & 0o777
        except OSError as exc:
            raise PreserveUnavailableError(f"{path} could not be read before displacing it: {exc}") from exc
        with self._lock:
            shadow: UndoEntry | None = None
            shadow_id = str(entry.meta.get("shadow_id") or "")
            if shadow_id:
                try:
                    shadow = self.get(shadow_id)
                except KeyError:
                    shadow = None
            if shadow is None:
                shadow = self.begin(
                    tool=entry.tool,
                    kind="recovery_backup",
                    description=f"bytes displaced by recovering: {entry.description}",
                    targets=[str(path)],
                    reversible=True,
                    deferred_steps=True,
                )
                entry.meta["shadow_id"] = shadow.id
                self._write(entry)
            digest = sha256_bytes(data)
            self.put_blob(data)
            # Keyed on path *and* bytes: two paths can hold identical content and
            # both must be recoverable, while the same path displaced again with
            # newer bytes replaces its entry and moves to the front, so the undo of
            # this backup (applied in reverse) ends with the newest displacement.
            for index in reversed(
                [
                    position
                    for position, existing in enumerate(shadow.steps)
                    if existing.get("path") == str(path) and existing.get("blob") == digest
                ]
            ):
                shadow.steps.pop(index)
            shadow.steps.insert(0, {"op": "restore_file", "path": str(path), "blob": digest, "mode": mode})
            if str(path) not in shadow.targets:
                shadow.targets.append(str(path))
            return self.finalize(shadow, ok=True).id

    def _undo_entry(self, entry: UndoEntry, *, force: bool, recovered: bool = False) -> dict[str, Any]:
        if not entry.reversible:
            return {
                "success": False,
                "error": f"{entry.id} was declared not reversible: {entry.reason}",
                "id": entry.id,
                "reversible": False,
            }
        if entry.state == UNDONE:
            return {"success": False, "error": f"{entry.id} is already undone", "id": entry.id}
        if entry.state == PENDING and not recovered and not self.is_orphaned(entry):
            return {
                "success": False,
                "error": (
                    f"{entry.id} is still running in process {entry.meta.get('owner', {}).get('pid')}; "
                    "undo it after that process has finished, or recover it on the next start"
                ),
                "id": entry.id,
                "running": True,
            }
        # An entry that was never sealed can only be undone against the evidence
        # written before the action; that requirement belongs to the entry, not to
        # its current state, so a refused recovery stays a refusal on retry.
        # Entries written before this flag existed carry no key and are treated as
        # sealed: a journal from an older run must keep its old behaviour rather
        # than be re-diffed against a tree that has moved on since.
        unsealed = entry.state == PENDING or entry.meta.get("sealed") is False
        if unsealed and entry.state not in (PENDING, PARTIAL, FAILED):
            unsealed = False
        if unsealed and not entry.steps:
            self._rebuild_steps(entry)
            if not entry.reversible:
                return {
                    "success": False,
                    "error": f"{entry.id} cannot be undone: {entry.reason}",
                    "id": entry.id,
                    "reversible": False,
                    "state": entry.state,
                }
            if not entry.steps:
                # The interrupted action left nothing behind; the machine is
                # already where it was.
                return {
                    "success": True,
                    "id": entry.id,
                    "description": entry.description,
                    "state": entry.state,
                    "steps": [],
                    "unrestored": [],
                    "remaining": 0,
                    "nothing_to_do": True,
                    "error": "",
                }
        results: list[dict[str, Any]] = []
        for step in reversed(entry.steps):
            if step.get("done"):
                results.append({"op": str(step.get("op") or ""), "path": _step_path(step), "ok": True, "already_undone": True})
                continue
            # A whole-record file the product owns has no "expected" bytes when
            # its process died before sealing, so its live bytes cannot be proven
            # to be the action's. Restoring the pre-state is still the right
            # recovery *because nothing is lost*: whatever is there is saved to a
            # new entry first, so a later write by the application is kept and
            # reported rather than overwritten.
            outcome = self._apply_step(
                step,
                force=force or (unsealed and entry.kind == "file_state"),
                unsealed=unsealed,
                since=entry.created_at,
                preserve=lambda s, p: self._preserve_current(entry, s, p),
            )
            if outcome.get("ok"):
                step["done"] = True
            results.append(outcome)
            with self._lock:
                # Persist progress per step: a crash during the rollback leaves a
                # resumable entry, not a spent one.
                entry.error = (
                    ""
                    if all(item["ok"] for item in results)
                    else "; ".join(item.get("error") or "" for item in results if not item.get("ok"))
                )
                self._write(entry)
        ok = all(item["ok"] for item in results)
        unrestored = [
            {"path": _step_path(item) or "", "op": item.get("op", ""), "reason": item.get("error", "")}
            for item in results
            if not item.get("ok")
        ]
        preserved = [
            {"path": item.get("path") or "", "undo_id": item["preserved_undo"]} for item in results if item.get("preserved_undo")
        ]
        with self._lock:
            entry.state = UNDONE if ok else (PARTIAL if entry.state == PENDING else entry.state)
            entry.undone_at = _now() if ok else ""
            entry.error = "" if ok else "; ".join(item["error"] for item in results if item.get("error"))
            self._write(entry)
        return {
            "success": ok,
            "id": entry.id,
            "description": entry.description,
            "state": entry.state,
            "steps": results,
            "unrestored": unrestored,
            "preserved": preserved,
            "remaining": entry.steps_remaining(),
            "nothing_to_do": not entry.steps,
            "error": "" if ok else entry.error,
        }

    def _apply_step(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        op = str(step.get("op") or "")
        handler = {
            "restore_file": self._step_restore_file,
            "remove_file": self._step_remove_file,
            "create_dir": self._step_create_dir,
            "remove_dir": self._step_remove_dir,
            "move": self._step_move,
            "set_setting": self._step_set_setting,
            "call_tool": self._step_call_tool,
            "forget_memory": self._step_forget_memory,
            "restore_memory": self._step_restore_memory,
            "forget_embedding": self._step_forget_embedding,
            "delete_checkpoint": self._step_delete_checkpoint,
            "restore_checkpoint": self._step_restore_checkpoint,
            "restore_pointer": self._step_restore_pointer,
            "restore_focus": self._step_restore_focus,
            "close_app": self._step_close_app,
        }.get(op)
        if handler is None:
            return {"op": op, "ok": False, "error": f"unknown undo step '{op}'"}
        try:
            return handler(step, force=force, unsealed=unsealed, since=since, preserve=preserve)
        except Exception as exc:  # noqa: BLE001 - one step's failure never aborts the rest
            return {"op": op, "path": step.get("path") or step.get("src"), "ok": False, "error": str(exc)}

    def _is_intended_prefix(self, step: dict[str, Any], data: bytes) -> bool:
        """Whether ``data`` is a shorter prefix of the bytes the action intended."""
        if not data:
            return False
        for expected_blob in step.get("expected_blobs") or []:
            try:
                intended = self.get_blob(expected_blob)
            except (OSError, ValueError):
                continue
            if len(data) < len(intended) and intended.startswith(data):
                return True
        return False

    def _proves_ours(self, step: dict[str, Any], path: Path) -> bool:
        """Whether the bytes at ``path`` are provably the action's own output."""
        live = file_sha256(path)
        if live is None:
            return False
        if live in (step.get("expected_after") or []):
            return True
        try:
            return self._is_intended_prefix(step, path.read_bytes())
        except OSError:
            return False

    def _step_restore_file(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        path = Path(step["path"])
        data = self.get_blob(step["blob"])
        digest = sha256_bytes(data)
        if path.exists() and file_sha256(path) == digest:
            return {"op": "restore_file", "path": str(path), "ok": True, "already_restored": True, "sha256": digest}
        preserved: str | None = None
        if unsealed and not step.get("expected") and path.exists() and not self._proves_ours(step, path):
            # The action died before it recorded what it left, and these bytes are
            # not provably its own: a shell command's output cannot be proven by
            # content at all, and a clock cannot prove who wrote a file. So the
            # bytes stay until the person says otherwise; force saves them first.
            if not force:
                return {
                    "op": "restore_file",
                    "path": str(path),
                    "ok": False,
                    "error": (
                        f"{path} holds bytes the interrupted action cannot be shown to have written"
                        f" (sha256 {str(file_sha256(path))[:12]}), so recovery left them alone. The prior bytes are"
                        f" still in the journal: rerun with force=True to restore them, and the bytes there now"
                        f" are saved to a new undo entry first."
                    ),
                }
            try:
                preserved = preserve(step, path) if preserve is not None else _no_preserve(path)
            except PreserveUnavailableError as exc:
                return {
                    "op": "restore_file",
                    "path": str(path),
                    "ok": False,
                    "error": f"{exc}, so recovery refuses to overwrite it. Nothing was changed.",
                }
        if path.exists() and not _matches(path, step.get("expected")) and not force:
            return {
                "op": "restore_file",
                "path": str(path),
                "ok": False,
                "error": _changed_since("action", path, step.get("expected"), live_state(path)),
            }
        missing = _missing_ancestors(path)
        for directory in missing:
            directory.mkdir(exist_ok=True)
        tmp = path.with_name(f".{path.name}.undo-{os.getpid()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        mode = step.get("mode")
        if mode is not None:
            try:
                os.chmod(path, int(mode))
            except OSError:
                pass
        if file_sha256(path) != digest:
            return {
                "op": "restore_file",
                "path": str(path),
                "ok": False,
                "error": f"{path} did not match the journaled bytes after the write (sha256 {file_sha256(path) or 'unreadable'} != {digest}); the path may be locked or a filter is rewriting it",
            }
        outcome = {"op": "restore_file", "path": str(path), "ok": True, "sha256": digest, "created_dirs": len(missing)}
        if preserved:
            outcome["preserved_undo"] = preserved
        return outcome

    def _step_remove_file(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        path = Path(step["path"])
        if not path.exists():
            return {"op": "remove_file", "path": str(path), "ok": True, "note": "already absent"}
        if path.is_dir():
            return {"op": "remove_file", "path": str(path), "ok": False, "error": "path is a directory"}
        expected = step.get("expected")
        preserved: str | None = None
        if unsealed and not expected:
            # The action died before it could seal what it left here, so verify
            # the bytes against what the call said it would write. A file this
            # action did not write is only removed on an explicit force, and then
            # its bytes are saved to a new undo entry first.
            candidates = list(step.get("expected_after") or [])
            live = file_sha256(path)
            if not candidates or (live not in candidates and not self._proves_ours(step, path)):
                if not force:
                    why = (
                        f"it is not the file the interrupted action would have written (sha256 {str(live)[:12]},"
                        f" expected one of {[c[:12] for c in candidates]})"
                        if candidates
                        else "the action never recorded what it wrote there"
                    )
                    return {
                        "op": "remove_file",
                        "path": str(path),
                        "ok": False,
                        "error": (
                            f"{path} exists, but {why}. Undo left it alone; rerun with force=true to remove it,"
                            f" and the bytes there now are saved to a new undo entry first."
                        ),
                    }
                try:
                    preserved = preserve(step, path) if preserve is not None else _no_preserve(path)
                except PreserveUnavailableError as exc:
                    return {
                        "op": "remove_file",
                        "path": str(path),
                        "ok": False,
                        "error": f"{exc}, so recovery refuses to delete it. Nothing was changed.",
                    }
        elif not _matches(path, expected) and not force:
            return {
                "op": "remove_file",
                "path": str(path),
                "ok": False,
                "error": _changed_since("action", path, expected, live_state(path)),
            }
        path.unlink()
        outcome = {"op": "remove_file", "path": str(path), "ok": True}
        if preserved:
            outcome["preserved_undo"] = preserved
        return outcome

    def _step_create_dir(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        path = Path(step["path"])
        if path.is_dir():
            return {"op": "create_dir", "path": str(path), "ok": True, "note": "already present"}
        if path.exists():
            return {"op": "create_dir", "path": str(path), "ok": False, "error": "path exists and is not a directory"}
        path.mkdir(parents=True)
        return {"op": "create_dir", "path": str(path), "ok": True}

    def _step_remove_dir(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        path = Path(step["path"])
        if not path.exists():
            return {"op": "remove_dir", "path": str(path), "ok": True, "note": "already absent"}
        if not path.is_dir():
            return {"op": "remove_dir", "path": str(path), "ok": False, "error": "path is not a directory"}
        if any(path.iterdir()):
            return {
                "op": "remove_dir",
                "path": str(path),
                "ok": False,
                "error": "directory is not empty; refusing to delete content this action did not create",
            }
        path.rmdir()
        return {"op": "remove_dir", "path": str(path), "ok": True}

    def _step_move(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        source = Path(step["src"])
        dest = Path(step["dst"])
        if not source.exists():
            if dest.exists():
                return {"op": "move", "src": str(source), "dst": str(dest), "ok": True, "note": "already back"}
            return {
                "op": "move",
                "src": str(source),
                "dst": str(dest),
                "ok": False,
                "error": f"neither {source} nor {dest} exists, so the moved file cannot be put back",
            }
        if not _matches(source, step.get("expected")) and not force:
            return {
                "op": "move",
                "src": str(source),
                "dst": str(dest),
                "ok": False,
                "error": _changed_since("move", source, step.get("expected"), live_state(source)),
            }
        if dest.exists() and not force:
            return {
                "op": "move",
                "src": str(source),
                "dst": str(dest),
                "ok": False,
                "error": (
                    f"{dest} exists again, so undo left it untouched rather than overwrite it; "
                    f"{source} is still in place. Move the newer file aside, or rerun undo with force=true."
                ),
            }
        for directory in _missing_ancestors(dest):
            directory.mkdir(exist_ok=True)
        os.replace(source, dest)
        return {"op": "move", "src": str(source), "dst": str(dest), "ok": True}

    def _step_delete_checkpoint(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        """Delete the checkpoint this call created, by its own id."""
        checkpoint_id = str(step.get("checkpoint_id") or "")
        if not checkpoint_id:
            return {"op": "delete_checkpoint", "ok": False, "error": "the step names no checkpoint"}
        manager = _rollback_manager()
        if manager.get_checkpoint(checkpoint_id) is None:
            return {"op": "delete_checkpoint", "checkpoint_id": checkpoint_id, "ok": True, "note": "already gone"}
        if not manager.delete_checkpoint(checkpoint_id):
            return {
                "op": "delete_checkpoint",
                "checkpoint_id": checkpoint_id,
                "ok": False,
                "error": f"checkpoint {checkpoint_id} could not be deleted",
            }
        return {"op": "delete_checkpoint", "checkpoint_id": checkpoint_id, "ok": True}

    def _step_restore_checkpoint(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        """Put the working tree back from the checkpoint taken before the action."""
        checkpoint_id = str(step.get("checkpoint_id") or "")
        if not checkpoint_id:
            return {"op": "restore_checkpoint", "ok": False, "error": "the step names no checkpoint"}
        manager = _rollback_manager()
        if manager.get_checkpoint(checkpoint_id) is None:
            return {
                "op": "restore_checkpoint",
                "checkpoint_id": checkpoint_id,
                "ok": False,
                "error": f"checkpoint {checkpoint_id} is gone, so the tree it held cannot be put back",
            }
        result = manager.restore(checkpoint_id)
        ok = bool(result.get("success"))
        if ok:
            # The pre-restore checkpoint existed only to make this undo possible.
            try:
                manager.delete_checkpoint(checkpoint_id)
            except Exception:  # noqa: BLE001 - cleanup never fails an undo that worked
                pass
        return {
            "op": "restore_checkpoint",
            "checkpoint_id": checkpoint_id,
            "ok": ok,
            "error": "" if ok else str(result.get("error") or "the restore reported failure"),
        }

    def _step_forget_memory(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        """Forget the memory row this call created - and only while it is that row.

        A row the person has edited since the call is theirs: it is reported and
        kept, and only an explicit force forgets it anyway.
        """
        from .memory import memory

        store = str(step.get("store") or "")
        expected = str(step.get("expected_sha") or "")
        row_id = int(step.get("row_id") or 0)
        key = str(step.get("key") or "")
        try:
            if store == "curated":
                row = memory.row_state("curated", key=key)
                label = f"the memory keyed {key!r}"
                live = _memory_row_sha(row, store) if row else ""
            else:
                row = memory.row_by_id(store, row_id) if row_id else None
                label = f"memory {row_id}"
                live = _memory_row_sha(row, store) if row else ""
        except Exception as exc:  # noqa: BLE001 - an unreadable store is a refusal
            return {"op": "forget_memory", "ok": False, "error": f"could not read {store} memory: {exc}"}
        if row is None:
            return {"op": "forget_memory", "ok": True, "note": "already gone"}
        if unsealed and not expected and not force:
            return {
                "op": "forget_memory",
                "ok": False,
                "error": (
                    f"the action died before it could record what it wrote, so {label} cannot be proven to be its "
                    f"own ({str(step.get('unproven_value') or '')[:60]!r}). Undo left it; rerun with force=true to "
                    "forget it."
                ),
            }
        if expected and live != expected and not force:
            return {
                "op": "forget_memory",
                "ok": False,
                "error": (
                    f"{label} has changed since the action (sha256 {live[:12]}, expected {expected[:12]}), so it is "
                    "not this call's row any more. Undo left it; rerun with force=true to forget it anyway."
                ),
            }
        result = memory.forget_row(store, row_id=row_id, key=key)
        return {"op": "forget_memory", "ok": bool(result.get("success")), "error": str(result.get("error") or "")}

    def _step_restore_memory(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        """Put back the row fields this call bumped, unless the row moved on since."""
        from .memory import memory

        store = str(step.get("store") or "")
        expected = str(step.get("expected_sha") or "")
        prior = dict(step.get("row") or {})
        edit = str(step.get("digest") or "") == "edit"
        if not prior:
            return {"op": "restore_memory", "ok": False, "error": "the entry holds no prior row to put back"}
        row_id = int(prior.get("id") or 0)
        key = str(prior.get("key") or "")
        try:
            if store == "curated":
                live_row = memory.row_state("curated", key=key)
                live = _memory_row_sha(live_row, store) if live_row else ""
                label = f"the memory keyed {key!r}"
            else:
                live_row = memory.row_by_id(store, row_id) if row_id else None
                if edit:
                    live = _memory_edit_sha(live_row) if live_row else ""
                else:
                    live = _memory_row_sha(live_row, store) if live_row else ""
                label = f"memory {row_id}"
        except Exception as exc:  # noqa: BLE001 - an unreadable store is a refusal
            return {"op": "restore_memory", "ok": False, "error": f"could not read {store} memory: {exc}"}
        if unsealed and not expected and not force:
            return {
                "op": "restore_memory",
                "ok": False,
                "error": (
                    f"the action died before it could record what it wrote, so putting {label}'s old fields back "
                    "could overwrite work that is not its own. Undo left it; rerun with force=true to restore it."
                ),
            }
        if expected and live != expected and not force:
            return {
                "op": "restore_memory",
                "ok": False,
                "error": (
                    f"{label} has changed since the action (sha256 {live[:12]}, expected {expected[:12]}), so putting "
                    "the old fields back would overwrite newer work. Undo left it; rerun with force=true to restore it."
                ),
            }
        result = memory.restore_row(store, prior)
        return {"op": "restore_memory", "ok": bool(result.get("success")), "error": str(result.get("error") or "")}

    def _step_forget_embedding(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        """Remove one index chunk this call added, and only while its text is unchanged."""
        from .embeddings import embedding_store

        chunk_id = str(step.get("chunk_id") or "")
        expected = str(step.get("expected_sha") or "")
        if not chunk_id:
            return {"op": "forget_embedding", "ok": False, "error": "the step names no chunk id"}
        live = embedding_store.chunk_digest(chunk_id)
        if live is None:
            return {"op": "forget_embedding", "chunk_id": chunk_id, "ok": True, "note": "already absent"}
        if unsealed and not expected and not force:
            return {
                "op": "forget_embedding",
                "chunk_id": chunk_id,
                "ok": False,
                "error": (
                    f"the action died before it could record what it wrote, so index chunk {chunk_id} cannot be "
                    "proven to be its own. Undo left it; rerun with force=true to remove it."
                ),
            }
        if expected and live != expected and not force:
            return {
                "op": "forget_embedding",
                "chunk_id": chunk_id,
                "ok": False,
                "error": (
                    f"index chunk {chunk_id} has changed since the action (sha256 {live[:12]}, expected "
                    f"{expected[:12]}), so it is not this call's row any more. Undo left it; rerun with force=true."
                ),
            }
        deleted = embedding_store.forget_chunk(chunk_id)
        return {"op": "forget_embedding", "chunk_id": chunk_id, "ok": deleted > 0, "deleted": deleted}

    def _step_call_tool(self, step: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Run the one tool that undoes this one, from a closed set.

        The journal never stores an arbitrary tool name to run later: the pair is
        declared in ``INVERSE_TOOLS``, and this refuses anything outside it. A
        watcher's inverse is idempotent, so running it after a crash that never
        started the watcher is harmless; the result is reported either way.
        """
        tool = str(step.get("tool") or "")
        allowed = {inverse for inverse, _args in INVERSE_TOOLS.values()}
        if tool not in allowed:
            return {"op": "call_tool", "ok": False, "error": f"{tool!r} is not a declared inverse tool"}
        try:
            from .tool_registry import tool_registry

            result = tool_registry.execute(tool, dict(step.get("args") or {}))
        except Exception as exc:  # noqa: BLE001 - a failing inverse is reported, not raised
            return {"op": "call_tool", "tool": tool, "ok": False, "error": str(exc)}
        if isinstance(result, dict) and (result.get("error") or result.get("success") is False):
            return {
                "op": "call_tool",
                "tool": tool,
                "ok": False,
                "error": str(result.get("error") or "the inverse tool reported failure"),
            }
        return {"op": "call_tool", "tool": tool, "ok": True}

    # -- desktop inverses ---------------------------------------------------
    def _step_restore_pointer(self, step: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Put the pointer back where it was, unless the person has moved it since.

        A pointer that has been moved by someone else stays where it is: taking it
        back would yank the cursor out from under their hand, which is worse than
        leaving a cosmetic difference. The report says which happened.
        """
        mouse, _windows = desktop_backends()
        try:
            live = mouse.position()
        except Exception as exc:  # noqa: BLE001 - an unreadable pointer is a refusal
            return {"op": "restore_pointer", "ok": False, "error": f"could not read the pointer position: {exc}"}
        if not live.get("ok"):
            return {"op": "restore_pointer", "ok": False, "error": str(live.get("error") or "pointer position unavailable")}
        target_x = float(step.get("x") or 0.0)
        target_y = float(step.get("y") or 0.0)
        after_x = step.get("after_x")
        after_y = step.get("after_y")
        live_x = float(live.get("x") or 0.0)
        live_y = float(live.get("y") or 0.0)
        if after_x is not None and after_y is not None:
            moved_since = abs(live_x - float(after_x)) > 4.0 or abs(live_y - float(after_y)) > 4.0
            if moved_since:
                return {
                    "op": "restore_pointer",
                    "ok": True,
                    "skipped": True,
                    "note": "the pointer has been moved since the action, so it was left where it is",
                    "x": live_x,
                    "y": live_y,
                }
        try:
            moved = mouse.move(target_x, target_y)
        except Exception as exc:  # noqa: BLE001
            return {"op": "restore_pointer", "ok": False, "error": f"could not move the pointer back: {exc}"}
        if isinstance(moved, dict) and moved.get("ok") is False:
            return {"op": "restore_pointer", "ok": False, "error": str(moved.get("error") or "pointer move refused")}
        return {"op": "restore_pointer", "ok": True, "x": target_x, "y": target_y}

    def _step_restore_focus(self, step: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Bring back the window that was in front before the action focused another."""
        _mouse, windows = desktop_backends()

        title = str(step.get("title") or "").strip()
        if not title:
            return {
                "op": "restore_focus",
                "ok": False,
                "error": "the foreground window could not be read before the action, so it cannot be restored",
            }
        try:
            result = windows.focus_window(title)
        except Exception as exc:  # noqa: BLE001
            return {"op": "restore_focus", "ok": False, "error": f"could not refocus '{title}': {exc}"}
        if not result.get("ok"):
            return {
                "op": "restore_focus",
                "ok": False,
                "error": str(result.get("error") or f"'{title}' could not be focused again (it may have closed)"),
            }
        try:
            live = windows.foreground()
        except Exception:  # noqa: BLE001
            live = {}
        if live.get("ok") and title.lower() not in str(live.get("title") or "").lower():
            return {
                "op": "restore_focus",
                "ok": False,
                "error": f"refocused '{title}' but the foreground is '{live.get('title')}'",
            }
        return {"op": "restore_focus", "ok": True, "title": title}

    def _step_close_app(self, step: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Close the application this action launched, and only that one."""
        _mouse, windows = desktop_backends()

        name = str(step.get("name") or "").strip()
        preexisting = step.get("preexisting")
        if not name:
            return {"op": "close_app", "ok": False, "error": "the launched application was not named"}
        if preexisting is None:
            return {
                "op": "close_app",
                "ok": False,
                "error": (
                    "whether an application of that name was already open could not be read before the launch, so "
                    "closing it now might close work this action did not start"
                ),
            }
        if preexisting:
            return {
                "op": "close_app",
                "ok": False,
                "error": (
                    f"'{name}' was already running before this launch; closing it would close work this action did "
                    "not start, so it was left open"
                ),
            }
        try:
            result = windows.close_application(name)
        except Exception as exc:  # noqa: BLE001
            return {"op": "close_app", "ok": False, "error": f"could not close '{name}': {exc}"}
        if not result.get("ok"):
            return {
                "op": "close_app",
                "ok": False,
                "error": str(result.get("error") or f"'{name}' could not be closed (it may already have exited)"),
            }
        return {"op": "close_app", "ok": True, "name": name}

    def _step_set_setting(
        self,
        step: dict[str, Any],
        *,
        force: bool,
        unsealed: bool = False,
        since: str = "",
        preserve: Any = None,
    ) -> dict[str, Any]:
        path = Path(step["path"])
        keys = list(step.get("keys") or [])
        if not keys:
            return {"op": "set_setting", "path": str(path), "ok": False, "error": "no key path recorded"}
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except Exception as exc:  # noqa: BLE001
            return {"op": "set_setting", "path": str(path), "ok": False, "error": f"unreadable settings file: {exc}"}
        expected = step.get("expected")
        live = _nested_value(data, keys)
        expected_value = (expected or {}).get("value") if isinstance(expected, dict) else None
        # An entry that never got sealed carries the *prior* value in
        # ``expected``: the action died before it could record what it left. So
        # the comparison says nothing about who changed the key since, and the
        # inverse — put the prior value back — is the recovery either way.
        never_sealed = unsealed and expected_value == step.get("value")
        if expected and live != expected_value and not force and not never_sealed:
            return {
                "op": "set_setting",
                "path": str(path),
                "ok": False,
                "error": f"{'.'.join(keys)} changed after the action (was {live!r}, action left {expected_value!r})",
            }
        if step.get("present"):
            _set_nested(data, keys, step.get("value"))
        else:
            _delete_nested(data, keys)
        if step.get("drop_if_empty") and not _has_values(data):
            path.unlink(missing_ok=True)
            return {"op": "set_setting", "path": str(path), "ok": True, "removed_empty_file": True}
        tmp = path.with_name(f".{path.name}.undo-{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
        return {
            "op": "set_setting",
            "path": str(path),
            "ok": True,
            "value": step.get("value"),
            "present": bool(step.get("present")),
        }

    # -- pruning --------------------------------------------------------
    def prune(self) -> dict[str, int]:
        """Trim oldest entries past the count and size caps, then drop dead blobs."""
        removed = 0
        with self._lock:
            entries = self._load_all()
            keep = entries[: self.max_entries]
            for entry in entries[self.max_entries :]:
                self._entry_path(entry.id).unlink(missing_ok=True)
                removed += 1
            while keep and self._store_bytes(keep) > self.max_store_bytes:
                entry = keep.pop()
                self._entry_path(entry.id).unlink(missing_ok=True)
                removed += 1
            referenced = {step.get("blob") for entry in keep for step in entry.steps if step.get("blob")}
            blobs = 0
            for blob in self.blobs_dir.glob("*"):
                if blob.suffix == ".tmp":
                    blob.unlink(missing_ok=True)
                    continue
                if blob.name not in referenced:
                    blob.unlink(missing_ok=True)
                    blobs += 1
        return {"entries_removed": removed, "blobs_removed": blobs}

    def _store_bytes(self, entries: list[UndoEntry]) -> int:
        total = 0
        for entry in entries:
            try:
                total += self._entry_path(entry.id).stat().st_size
            except OSError:
                pass
        for digest in {step.get("blob") for entry in entries for step in entry.steps if step.get("blob")}:
            try:
                total += (self.blobs_dir / digest).stat().st_size
            except OSError:
                pass
        return total


def _has_values(data: Any) -> bool:
    """True when a settings document still holds any setting at all."""
    if isinstance(data, dict):
        return any(_has_values(value) for value in data.values())
    if isinstance(data, (list, tuple)):
        return any(_has_values(value) for value in data)
    return data is not None


def _nested_value(data: dict[str, Any], keys: list[str]) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return current


def _set_nested(data: dict[str, Any], keys: list[str], value: Any) -> None:
    current = data
    for key in keys[:-1]:
        nxt = current.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            current[key] = nxt
        current = nxt
    current[keys[-1]] = value


def _delete_nested(data: dict[str, Any], keys: list[str]) -> None:
    parents: list[dict[str, Any]] = [data]
    current = data
    for key in keys[:-1]:
        nxt = current.get(key)
        if not isinstance(nxt, dict):
            return
        current = nxt
        parents.append(current)
    current.pop(keys[-1], None)
    for depth in range(len(keys) - 1, 0, -1):
        if parents[depth]:
            break
        parents[depth - 1].pop(keys[depth - 1], None)


# ---------------------------------------------------------------------------
# File and directory captures
# ---------------------------------------------------------------------------


def capture_path(journal: UndoJournal, path: Path | str) -> dict[str, Any]:
    """Everything needed to restore one path exactly, or an honest refusal."""
    p = Path(path)
    if not p.exists():
        return {"existed": False}
    if p.is_dir():
        return {"existed": True, "dir": True}
    size = p.stat().st_size
    if size > journal.max_blob_bytes:
        return {"existed": True, "dir": False, "too_large": size}
    try:
        data = p.read_bytes()
        mode = p.stat().st_mode & 0o777
    except OSError as exc:
        return {"existed": True, "dir": False, "unreadable": str(exc)}
    return {"existed": True, "dir": False, "blob": journal.put_blob(data), "size": size, "mode": mode}


def file_state_target(tool: str, args: dict[str, Any] | None = None) -> Path | None:
    """The one record file ``tool`` rewrites, or ``None`` when it is not known.

    Resolved at call time, never at import: a run pointed at a scratch home must
    journal that home's file, and a test must never reach the real one.
    """
    if tool in DASHBOARD_TOOLS:
        from .dashboard_state import dashboard_state

        return Path(dashboard_state.path)
    if tool in RECORDING_TOOLS:
        raw = str((args or {}).get("path") or "recording.mp4")
        try:
            from .computer import recording_policy

            return Path(recording_policy.output_path(raw))
        except Exception:  # noqa: BLE001 - an invalid or out-of-root path cannot be watched
            return None
    if tool == "public_api_refresh":
        from tools.public_apis import public_api_catalog

        return Path(public_api_catalog.cache_path)
    if tool == "pentest_add_finding":
        run_name = str((args or {}).get("run_name") or "").strip()
        if not run_name or "/" in run_name or "\\" in run_name:
            return None
        from pentest.reporting import report_manager

        return Path(report_manager.runs_dir) / run_name / "findings.jsonl"
    if tool == "mission_resume":
        mission_id = str((args or {}).get("mission_id") or "").strip()
        if not mission_id:
            return None
        from .mission import mission_engine

        return Path(mission_engine.storage_dir) / f"{mission_id}.json"
    return None


def file_state_step(journal: UndoJournal, path: Path | str) -> dict[str, Any] | None:
    """The inverse step for one record file: restore it, or remove it if new."""
    p = Path(path)
    before = capture_path(journal, p)
    if before.get("too_large") or before.get("unreadable"):
        return None
    if before.get("dir"):
        return None
    if not before.get("existed"):
        return {
            "op": "remove_file",
            "path": str(p),
            "verify": str(p),
            "expected_after": [],
            "expected_blobs": [],
        }
    return {
        "op": "restore_file",
        "path": str(p),
        "blob": before["blob"],
        "mode": before.get("mode"),
        "verify": str(p),
        "expected_after": [],
    }


DIR_SNAPSHOT_LIMIT = 500


def dir_snapshot_root(kind: str) -> Path | None:
    """The directory a result-named tool writes into, resolved at call time."""
    try:
        if kind == "missions":
            from .mission import mission_engine

            return Path(mission_engine.storage_dir)
        if kind == "speech":
            from .speech import speech_engine

            return Path(speech_engine.root)
        if kind == "speech_prompts":
            from .speech import speech_engine

            return Path(speech_engine.prompt_root())
        if kind == "pentest_runs":
            from pentest.reporting import report_manager

            return Path(report_manager.runs_dir)

        if kind == "avatar_audio":
            from .avatar import get_avatar_service

            return Path(get_avatar_service().audio_dir)
    except Exception:  # noqa: BLE001 - an unresolvable root is a refusal, not a guess
        return None
    return None


def snapshot_dir(root: Path) -> dict[str, Any] | None:
    """Every file under ``root``, so a later listing can tell what appeared.

    The cap is deliberate: a snapshot is evidence, not a mirror of the disk, and a
    directory too large to list cheaply is refused rather than truncated — a
    truncated snapshot would make an old file look new and let an undo delete it.
    """
    root = Path(root)
    if not root.exists() or not root.is_dir():
        return {"root": str(root), "files": [], "dirs": [], "missing": True}
    files: list[str] = []
    dirs: list[str] = []
    try:
        for path in root.rglob("*"):
            if path.is_file():
                files.append(str(path))
            elif path.is_dir():
                dirs.append(str(path))
            if len(files) > DIR_SNAPSHOT_LIMIT:
                return None
    except OSError:
        return None
    return {"root": str(root), "files": sorted(files), "dirs": sorted(dirs), "missing": False}


def new_dirs_since(snapshot: dict[str, Any]) -> list[Path]:
    """Directories under the snapshot root that were not there when it was taken."""
    root = Path(str(snapshot.get("root") or ""))
    known = set(snapshot.get("dirs") or [])
    if not root.is_dir():
        return []
    out: list[Path] = []
    try:
        for path in sorted(root.rglob("*")):
            if path.is_dir() and str(path) not in known:
                out.append(path)
    except OSError:
        return []
    return out


def _rollback_manager() -> Any:
    from .rollback import rollback_manager

    return rollback_manager


def _checkpoint_ids() -> list[str]:
    return [str(cp.id) for cp in _rollback_manager().list_checkpoints()]


def _begin_checkpoint_tool(journal: UndoJournal, tool: str, args: dict[str, Any], description: str) -> UndoEntry:
    """Journal the inverse of a checkpoint write before it runs."""
    manager = _rollback_manager()
    if tool == "rollback_restore":
        # A restore overwrites the working tree, so its inverse is a checkpoint of
        # the tree as it is now, taken before the restore touches anything.
        try:
            pre = manager.checkpoint(label=f"undo of rollback_restore {args.get('checkpoint_id') or ''}".strip())
        except Exception as exc:  # noqa: BLE001 - no pre-state means no claim
            return journal.begin(
                tool=tool,
                kind="checkpoint",
                description=description,
                targets=[],
                reversible=False,
                reason=f"a checkpoint of the working tree could not be taken before the restore: {exc}",
            )
        return journal.begin(
            tool=tool,
            kind="checkpoint",
            description=description,
            targets=[str(manager.workspace_dir)],
            steps=[{"op": "restore_checkpoint", "checkpoint_id": str(pre.id)}],
            reversible=True,
            meta={"pre_checkpoint": str(pre.id)},
        )
    try:
        known = _checkpoint_ids()
    except Exception as exc:  # noqa: BLE001 - an unreadable store is a refusal, not a guess
        return journal.begin(
            tool=tool,
            kind="checkpoint",
            description=description,
            targets=[],
            reversible=False,
            reason=f"the existing checkpoints could not be listed before the call: {exc}",
        )
    return journal.begin(
        tool=tool,
        kind="checkpoint",
        description=description,
        targets=[],
        reversible=True,
        meta={"checkpoints_before": known},
        deferred_steps=True,
    )


def _finish_checkpoint_tool(journal: UndoJournal, entry: UndoEntry, result: Any, *, ok: bool, note: str) -> UndoEntry:
    """Seal a checkpoint write: the new checkpoint is removed by its own id."""
    if entry.tool == "rollback_restore":
        return journal.finalize(entry, ok=ok, note=note, effect=True)
    known = set(entry.meta.get("checkpoints_before") or [])
    try:
        current = _checkpoint_ids()
    except Exception as exc:  # noqa: BLE001 - the action happened; say the inverse is unknown
        entry.reversible = False
        entry.reason = f"the checkpoints could not be re-listed after the call: {exc}"
        entry.steps = []
        return journal.finalize(entry, ok=ok, note=note)
    created = [cid for cid in current if cid not in known]
    steps = [{"op": "delete_checkpoint", "checkpoint_id": cid} for cid in created]
    return journal.finalize(entry, ok=ok, note=note, steps=steps, effect=bool(steps))


def _memory_live_row(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """The row a journaled memory write is about, as it is now."""
    from .memory import memory

    if str(snapshot.get("store") or "") == "curated":
        return memory.row_state("curated", key=str(snapshot.get("key") or ""))
    return memory.row_state(
        "typed",
        kind=str(snapshot.get("kind") or ""),
        content=str(snapshot.get("content") or ""),
        project=snapshot.get("project"),
    )


def _content_sha(value: Any) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


_MEMORY_FIELDS = {
    "curated": ("key", "value", "importance", "metadata"),
    "typed": ("kind", "content", "project", "importance", "success", "metadata"),
}


def _memory_row_sha(row: dict[str, Any] | None, store: str) -> str:
    """The fields a memory undo would write, not only the text.

    Content alone was not enough: a typed row whose importance or metadata
    changed after the call still has the same text, so an undo keyed on content
    forgot a row the person had since edited. Volatile bookkeeping (last access,
    access count) is excluded — a recall is not an edit.
    """
    if not row:
        return ""
    fields = {name: row.get(name) for name in _MEMORY_FIELDS.get(store, _MEMORY_FIELDS["typed"])}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode("utf-8")).hexdigest()


#: Every field an edit or a forget can touch (including the pin and the timestamp),
#: used by the id-addressed memory tools instead of the content-keyed digest.
_MEMORY_EDIT_FIELDS = (
    "kind",
    "content",
    "project",
    "importance",
    "success",
    "key",
    "metadata",
    "ts",
    "session",
    "expires_ts",
    "pinned",
    "decay",
    "archived",
)


def _memory_edit_sha(row: dict[str, Any] | None) -> str:
    """The digest of a typed row's editable fields; empty for a missing row."""
    if not row:
        return ""
    fields = {name: row.get(name) for name in _MEMORY_EDIT_FIELDS}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def memory_state_snapshot(tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """The memory row this call would create or bump, as it is right now.

    ``None`` means the store could not answer, which is a reason to declare the
    call not reversible rather than to guess which inverse applies.
    """
    store = MEMORY_ROW_TOOLS.get(tool)
    if store is None:
        return None
    try:
        from .memory import memory

        if tool in MEMORY_ID_TOOLS:
            raw = args.get("memory_id")
            if raw is None:
                raw = args.get("id")
            try:
                mid = int(raw)
            except (TypeError, ValueError):
                return None
            if mid <= 0:
                return None
            return {"store": store, "by_id": True, "row_id": mid, "row": memory.row_by_id("typed", mid)}
        if store == "curated":
            key = str(args.get("key") or "").strip()
            if not key:
                return None
            return {"store": store, "key": key, "row": memory.row_state("curated", key=key)}
        kind = str(args.get("kind") or "").strip()
        content = str(args.get("content") or "")
        if not kind:
            return None
        project = None
        try:
            from .integrations import resolve_active_project

            project = resolve_active_project()
        except Exception:  # noqa: BLE001 - the tool's own default is the store's default
            project = None
        return {
            "store": store,
            "kind": kind,
            "content": content,
            "project": project,
            "row": memory.row_state("typed", kind=kind, content=content, project=project),
        }
    except Exception:  # noqa: BLE001 - an unreadable store is a refusal, not a guess
        return None


def embedding_prefix(tool: str, args: dict[str, Any]) -> str:
    """The source prefix the embedding tool writes under."""
    source = str(args.get("source") or "").strip()
    if source:
        return source
    if tool in EMBEDDING_ADD_TOOLS:
        return "manual"
    return str(args.get("path") or "").strip()


def embedding_set_snapshot(tool: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """Every chunk id under the source this call writes into, before it runs."""
    prefix = embedding_prefix(tool, args)
    if not prefix:
        return None
    try:
        from .embeddings import embedding_store

        ids = embedding_store.chunk_ids(prefix)
    except Exception:  # noqa: BLE001 - an unreadable index is a refusal, not a guess
        return None
    if len(ids) > EMBEDDING_SNAPSHOT_LIMIT:
        return None
    return {"prefix": prefix, "ids": ids}


def new_files_since(snapshot: dict[str, Any]) -> list[Path]:
    """Files under the snapshot root that were not there when it was taken."""
    root = Path(str(snapshot.get("root") or ""))
    known = set(snapshot.get("files") or [])
    if not root.is_dir():
        return []
    out: list[Path] = []
    try:
        for path in sorted(root.rglob("*")):
            if path.is_file() and str(path) not in known:
                out.append(path)
    except OSError:
        return []
    return out


def expected_after_bytes(tool: str, args: dict[str, Any], before: bytes | None) -> list[bytes]:
    """What ``tool`` should leave at its path, computed from the call before it runs.

    The journal knows the intended new bytes from the call's own arguments, so an
    entry written before a crash can still tell, afterwards, whether the file at
    its path is the one that action wrote. Text writes may translate a newline to
    the platform's separator, so both variants are candidates.
    """
    newline = b"\n"
    crlf = b"\r\n"
    content = args.get("content")
    if tool in FILE_WRITE_TOOLS:
        raw = str(content if content is not None else "").encode("utf-8", "surrogateescape")
        return sorted({raw, raw.replace(newline, crlf)})
    if tool in FILE_APPEND_TOOLS:
        raw = str(content if content is not None else "").encode("utf-8", "surrogateescape")
        return [(before or b"") + raw]
    if tool in FILE_EDIT_TOOLS:
        old_text = str(args.get("old_text") or args.get("old_string") or args.get("find") or "")
        new_text = str(args.get("new_text") or args.get("new_string") or args.get("replace") or "")
        if before is None or not old_text:
            return []
        text = before.decode("utf-8", "surrogateescape")
        index = text.find(old_text)
        if index < 0:
            return []
        replaced = text[:index] + new_text + text[index + len(old_text) :]
        raw = replaced.encode("utf-8", "surrogateescape")
        return sorted({raw, raw.replace(newline, crlf)})
    if tool in FILE_MOVE_TOOLS and before is not None:
        return [before]
    return []


def expected_after_digests(tool: str, args: dict[str, Any], before: bytes | None) -> list[str]:
    """sha256 candidates of the bytes ``tool`` should leave behind."""
    return sorted({_sha256(candidate) for candidate in expected_after_bytes(tool, args, before)})


# ---------------------------------------------------------------------------
# Git pre-state for shell commands
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, binary: bool = False) -> str | bytes | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout if binary else result.stdout.decode("utf-8", "surrogateescape")


def git_root(path: Path | str) -> Path | None:
    candidate = Path(path)
    if candidate.is_file():
        candidate = candidate.parent
    out = _git(candidate, "rev-parse", "--show-toplevel")
    if not out:
        return None
    return Path(str(out).strip())


def _status(repo: Path) -> dict[str, str]:
    """`git status --porcelain -z` as ``{posix relpath: XY}``."""
    raw = _git(repo, "status", "--porcelain", "-z", "--untracked-files=all")
    if raw is None:
        return {}
    tokens = str(raw).split("\0")
    out: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if len(token) < 4:
            continue
        code, rel = token[:2], token[3:]
        out[rel] = code
        if "R" in code or "C" in code:
            index += 1  # the rename/copy source follows as its own token
    return out


def capture_git_pre_state(journal: UndoJournal, cwd: Path | str) -> dict[str, Any] | None:
    """Snapshot a git work tree so a shell command's effects can be undone."""
    root = git_root(cwd)
    if root is None:
        return None
    head = _git(root, "rev-parse", "HEAD")
    head_sha = str(head).strip() if head else ""
    status = _status(root)
    if len(status) > MAX_GIT_PATHS:
        return {
            "root": str(root),
            "head": head_sha,
            "error": f"{len(status)} changed paths exceed the {MAX_GIT_PATHS} journaling cap",
        }
    blobs: dict[str, str] = {}
    modes: dict[str, int] = {}
    unrestorable: list[str] = []
    for rel in status:
        path = root / rel
        if not path.is_file():
            continue
        try:
            if path.stat().st_size > journal.max_blob_bytes:
                unrestorable.append(rel)
                continue
            blobs[rel] = journal.put_blob(path.read_bytes())
            modes[rel] = path.stat().st_mode & 0o777
        except OSError:
            unrestorable.append(rel)
    return {
        "root": str(root),
        "head": head_sha,
        "status": status,
        "blobs": blobs,
        "modes": modes,
        "unrestorable": unrestorable,
    }


def _head_paths(root: Path, head: str) -> set[str] | None:
    raw = _git(root, "ls-tree", "-r", "--name-only", "-z", head)
    if raw is None:
        return None
    return {item for item in str(raw).split("\0") if item}


def build_shell_inverse(journal: UndoJournal, pre: dict[str, Any], post_cwd: Path | str) -> tuple[list[dict], list[str]]:
    """The steps that put a work tree back, plus paths that could not be known."""
    root = Path(pre["root"])
    pre_status: dict[str, str] = dict(pre.get("status") or {})
    pre_blobs: dict[str, str] = dict(pre.get("blobs") or {})
    unrestorable = list(pre.get("unrestorable") or [])
    if unrestorable:
        return [], unrestorable
    post = capture_git_pre_state(journal, post_cwd)
    if post is None or post["root"] != pre["root"]:
        return [], [str(root)]
    if post.get("error"):
        return [], [f"{root}: {post['error']}"]
    if post["head"] != pre["head"]:
        before, after = pre["head"][:8] or "(none)", post["head"][:8] or "(none)"
        return [], [f"{root} HEAD moved {before} -> {after}; undoing git history is not supported"]
    post_status: dict[str, str] = dict(post.get("status") or {})

    touched: set[str] = {rel for rel in set(pre_status) | set(post_status) if pre_status.get(rel) != post_status.get(rel)}
    for rel, digest in pre_blobs.items():
        if (file_sha256(root / rel) or "") != digest:
            touched.add(rel)
    head_set = _head_paths(root, pre["head"]) if pre["head"] else set()

    steps: list[dict] = []
    unknown: list[str] = []
    for rel in sorted(touched):
        path = root / rel
        pre_code = (pre_status.get(rel) or "").strip()
        in_head = rel in head_set
        pre_existed = rel in pre_blobs or (in_head and not pre_code.startswith("D"))
        post_exists = path.exists()
        if not pre_existed and not post_exists:
            continue
        if not pre_existed:
            steps.append({"op": "remove_file", "path": str(path), "verify": str(path)})
            continue
        data: bytes | None = None
        mode = (pre.get("modes") or {}).get(rel)
        if rel in pre_blobs:
            data = journal.get_blob(pre_blobs[rel])
        elif in_head:
            shown = _git(root, "show", f"{pre['head']}:{rel}", binary=True)
            data = shown if isinstance(shown, bytes) else None
            tree = _git(root, "ls-tree", pre["head"], "--", rel)
            if tree and str(tree).strip():
                mode = 0o755 if str(tree).split()[0] == "100755" else 0o644
        if data is None:
            unknown.append(rel)
            continue
        if post_exists and file_sha256(path) == sha256_bytes(data):
            continue
        steps.append({"op": "restore_file", "path": str(path), "blob": journal.put_blob(data), "mode": mode, "verify": str(path)})
        for directory in reversed(_missing_ancestors(path)):
            steps.append({"op": "create_dir", "path": str(directory), "verify": str(directory)})
    if unknown:
        return [], unknown
    return steps, []


# ---------------------------------------------------------------------------
# The tool-path front end
# ---------------------------------------------------------------------------


def _file_steps(journal: UndoJournal, tool: str, args: dict[str, Any]) -> tuple[list[dict], list[str], list[str]]:
    """Inverse steps + targets + unrestorable reasons for one file mutation."""
    steps: list[dict] = []
    targets: list[str] = []
    reasons: list[str] = []
    raw = _path_arg(args)
    if raw is None:
        return [], [], ["no path argument"]
    path = Path(raw).expanduser()
    targets.append(str(path))
    before = capture_path(journal, path)
    if before.get("too_large"):
        reasons.append(f"{path} is {before['too_large']} bytes, above the journaling cap")
    elif before.get("unreadable"):
        reasons.append(f"{path} could not be read: {before['unreadable']}")
    before_bytes: bytes | None = None
    if before.get("blob"):
        try:
            before_bytes = journal.get_blob(before["blob"])
        except (OSError, ValueError):
            before_bytes = None
    after = expected_after_digests(tool, args, before_bytes)

    if tool in FILE_DELETE_TOOLS:
        if before.get("existed") and before.get("blob"):
            steps.append({"op": "restore_file", "path": str(path), "blob": before["blob"], "mode": before.get("mode")})
        elif not before.get("existed"):
            reasons.append(f"{path} does not exist, so there is nothing to delete")
        else:
            reasons.append(f"{path} could not be captured before deleting it")
        return steps, targets, reasons

    if tool in FILE_MOVE_TOOLS:
        dest_raw = _path_arg(args, _DEST_KEYS)
        if dest_raw is None:
            return [], targets, ["no destination argument"]
        dest = Path(dest_raw).expanduser()
        targets.append(str(dest))
        if not before.get("existed"):
            reasons.append(f"{path} does not exist, so there is nothing to move")
            return steps, targets, reasons
        steps.append({"op": "move", "src": str(dest), "dst": str(path), "verify": str(dest), "expected_after": after})
        return steps, targets, reasons

    candidates = expected_after_bytes(tool, args, before_bytes)
    if not before.get("existed"):
        for directory in _missing_ancestors(path):
            steps.append({"op": "remove_dir", "path": str(directory)})
        steps.append(
            {
                "op": "remove_file",
                "path": str(path),
                "verify": str(path),
                "expected_after": after,
                # A crash can leave a prefix of the intended bytes on disk. The
                # whole intended content is journaled so recovery can prove, byte
                # for byte, that the file at this path is that partial write.
                "expected_blobs": [journal.put_blob(candidate) for candidate in candidates],
                "expected_size": max((len(candidate) for candidate in candidates), default=0),
            }
        )
        return steps, targets, reasons

    if before.get("dir"):
        return [], targets, [f"{path} is a directory"]

    if before.get("blob"):
        steps.append(
            {
                "op": "restore_file",
                "path": str(path),
                "blob": before["blob"],
                "mode": before.get("mode"),
                "verify": str(path),
                "expected_after": after,
                # The bytes this action was going to write, so recovery can prove
                # an interrupted write is its own before restoring over it.
                "expected_blobs": [journal.put_blob(candidate) for candidate in candidates],
            }
        )
    return steps, targets, reasons


_DESCRIPTIONS = {
    "write": "write {path}",
    "append": "append to {path}",
    "edit": "edit {path}",
    "delete": "delete {path}",
    "move": "move {path} to {dest}",
    "shell": "run a shell command",
}


def describe_tool(tool: str, args: dict[str, Any]) -> str:
    path = _path_arg(args) or "(no path)"
    if tool in FILE_WRITE_TOOLS:
        return _DESCRIPTIONS["write"].format(path=path)
    if tool in FILE_APPEND_TOOLS:
        return _DESCRIPTIONS["append"].format(path=path)
    if tool in FILE_EDIT_TOOLS:
        return _DESCRIPTIONS["edit"].format(path=path)
    if tool in FILE_DELETE_TOOLS:
        return _DESCRIPTIONS["delete"].format(path=path)
    if tool in FILE_MOVE_TOOLS:
        return _DESCRIPTIONS["move"].format(path=path, dest=_path_arg(args, _DEST_KEYS) or "(no destination)")
    if tool in SHELL_TOOLS:
        command = str(args.get("command") or "")[:120]
        return f"run shell command: {command}"
    if tool in FILE_STATE_TOOLS:
        target = file_state_target(tool, args)
        return f"{tool} rewrites {target or 'a record file'}"
    if tool in INVERSE_TOOLS:
        return f"{tool} (undone by {INVERSE_TOOLS[tool][0]})"
    if tool in DIR_SNAPSHOT_TOOLS:
        return f"{tool} creates files under {DIR_SNAPSHOT_TOOLS[tool]}"
    if tool == "rollback_checkpoint":
        return f"take checkpoint {args.get('label') or '(no label)'}"
    if tool == "rollback_restore":
        return f"restore checkpoint {args.get('checkpoint_id') or '(no id)'} over the working tree"
    if tool in MEMORY_ROW_TOOLS:
        store = MEMORY_ROW_TOOLS[tool]
        if tool in MEMORY_ID_TOOLS:
            verb = "update" if tool == "memory_update" else "forget"
            return f"{verb} typed memory {args.get('memory_id') if args.get('memory_id') is not None else '(no id)'}"
        if store == "curated":
            return f"curate the memory keyed {args.get('key') or '(no key)'}"
        return f"remember a {args.get('kind') or 'typed'} memory"
    if tool in EMBEDDING_TOOLS:
        return f"{tool} adds rows to the semantic index under {embedding_prefix(tool, args) or 'its source'}"
    return tool


def _kind_of(tool: str) -> str:
    if tool in FILE_STATE_TOOLS:
        return "file_state"
    if tool in FILE_WRITE_TOOLS:
        return "file_write"
    if tool in FILE_APPEND_TOOLS:
        return "file_append"
    if tool in FILE_EDIT_TOOLS:
        return "file_edit"
    if tool in FILE_DELETE_TOOLS:
        return "file_delete"
    if tool in FILE_MOVE_TOOLS:
        return "file_move"
    if tool in SHELL_TOOLS:
        return "shell"
    return "other"


def begin_tool(journal: UndoJournal, tool: str, args: dict[str, Any], *, cwd: Path | str | None = None) -> UndoEntry | None:
    """Journal the inverse of a known mutating tool before it runs.

    Returns ``None`` for tools this store does not know how to invert — the
    registry's permission gate still applies to those, but no undo is claimed.
    """
    if tool not in MUTATING_TOOLS:
        return None
    description = describe_tool(tool, args)
    if tool in CHECKPOINT_TOOLS:
        return _begin_checkpoint_tool(journal, tool, args, description)
    if tool in SHELL_TOOLS:
        workdir = Path(str(args.get("cwd") or cwd or Path.cwd()))
        command = str(args.get("command") or "")
        pre = capture_git_pre_state(journal, workdir)
        targets = [str(workdir)]
        meta: dict[str, Any] = {"command": command, "cwd": str(workdir)}
        if pre is None:
            return journal.begin(
                tool=tool,
                kind="shell",
                description=description,
                targets=targets,
                reversible=False,
                reason=f"{workdir} is not a git work tree, so a shell command's effects cannot be known",
                meta=meta,
            )
        if pre.get("error"):
            return journal.begin(
                tool=tool,
                kind="shell",
                description=description,
                targets=targets,
                reversible=False,
                reason=str(pre["error"]),
                meta=meta,
            )
        meta["git_pre"] = pre
        return journal.begin(
            tool=tool,
            kind="shell",
            description=description,
            targets=targets,
            reversible=True,
            meta=meta,
            deferred_steps=True,
        )

    if tool in INVERSE_TOOLS:
        inverse, inverse_args = INVERSE_TOOLS[tool]
        return journal.begin(
            tool=tool,
            kind="inverse_tool",
            description=description,
            targets=[],
            steps=[{"op": "call_tool", "tool": inverse, "args": dict(inverse_args)}],
            reversible=True,
            meta={"inverse_tool": inverse},
        )

    if tool in DIR_SNAPSHOT_TOOLS:
        root = dir_snapshot_root(DIR_SNAPSHOT_TOOLS[tool])
        if root is None:
            return journal.begin(
                tool=tool,
                kind="created_files",
                description=description,
                targets=[],
                reversible=False,
                reason=f"the directory {tool} writes into could not be resolved, so what it creates cannot be known",
            )
        snapshot = snapshot_dir(root)
        if snapshot is None:
            return journal.begin(
                tool=tool,
                kind="created_files",
                description=description,
                targets=[str(root)],
                reversible=False,
                reason=(
                    f"{root} holds more than {DIR_SNAPSHOT_LIMIT} files, so a listing taken before the call cannot "
                    "prove which files the call created"
                ),
            )
        return journal.begin(
            tool=tool,
            kind="created_files",
            description=description,
            targets=[str(root)],
            reversible=True,
            meta={"dir_snapshot": snapshot},
            deferred_steps=True,
        )

    if tool in MEMORY_ROW_TOOLS:
        snapshot = memory_state_snapshot(tool, args)
        if snapshot is None:
            return journal.begin(
                tool=tool,
                kind="memory_row",
                description=description,
                targets=[],
                reversible=False,
                reason=f"the memory store could not say which row {tool} would write, so its prior state is unknown",
            )
        return journal.begin(
            tool=tool,
            kind="memory_row",
            description=description,
            targets=[],
            reversible=True,
            meta={"memory": snapshot},
            deferred_steps=True,
        )

    if tool in EMBEDDING_TOOLS:
        snapshot = embedding_set_snapshot(tool, args)
        if snapshot is None:
            return journal.begin(
                tool=tool,
                kind="embedding_rows",
                description=description,
                targets=[],
                reversible=False,
                reason=(
                    f"the semantic index could not list the rows under {embedding_prefix(tool, args) or 'this source'}, "
                    "so which rows the call adds cannot be proved"
                ),
            )
        return journal.begin(
            tool=tool,
            kind="embedding_rows",
            description=description,
            targets=[],
            reversible=True,
            meta={"embedding": snapshot},
            deferred_steps=True,
        )

    if tool in FILE_STATE_TOOLS:
        target = file_state_target(tool, args)
        if target is None:
            return journal.begin(
                tool=tool,
                kind="file_state",
                description=description,
                targets=[],
                reversible=False,
                reason=f"{tool} writes a record file whose path could not be resolved, so its prior state is unknown",
            )
        step = file_state_step(journal, target)
        if step is None:
            return journal.begin(
                tool=tool,
                kind="file_state",
                description=description,
                targets=[str(target)],
                reversible=False,
                reason=f"{target} could not be captured before the change (missing, unreadable or above the journaling cap)",
            )
        steps = [step]
        targets = [str(target)]
        if tool in RECORDING_TOOLS:
            # The encoder writes a sibling scratch file and renames it onto the
            # target only when the whole recording is written. Journaling that
            # sibling too is what lets recovery remove the half a kill left, and
            # keeps the target's bytes out of the window where the two disagree.
            scratch = target.with_name(f"{target.stem}.part{target.suffix}")
            scratch_step = file_state_step(journal, scratch)
            if scratch_step is None:
                return journal.begin(
                    tool=tool,
                    kind="file_state",
                    description=description,
                    targets=[str(target), str(scratch)],
                    reversible=False,
                    reason=f"the recording's scratch file {scratch} could not be captured before the change",
                )
            steps.append(scratch_step)
            targets.append(str(scratch))
        return journal.begin(tool=tool, kind="file_state", description=description, targets=targets, steps=steps)

    steps, targets, reasons = _file_steps(journal, tool, args)
    if reasons:
        return journal.begin(
            tool=tool,
            kind=_kind_of(tool),
            description=description,
            targets=targets,
            reversible=False,
            reason="; ".join(reasons),
        )
    return journal.begin(tool=tool, kind=_kind_of(tool), description=description, targets=targets, steps=steps)


def finish_tool(journal: UndoJournal, entry: UndoEntry | None, result: Any) -> UndoEntry | None:
    """Seal the journaled entry once the tool has returned.

    A failure does not mean nothing happened: a shell command whose third step
    failed has already renamed two files, and a tool that crashed after writing
    left its bytes on disk. The inverse is therefore built from the captured
    pre-state whether or not the tool reported success, and the entry is sealed
    ``partial`` when the action changed something but did not finish cleanly.
    """
    if entry is None:
        return None
    ok, note = _result_status(result)
    effect: bool | None = None
    if entry.kind == "checkpoint":
        return _finish_checkpoint_tool(journal, entry, result, ok=ok, note=note)
    if entry.kind == "memory_row":
        return _finish_memory_row(journal, entry, result, ok=ok, note=note)
    if entry.kind == "embedding_rows":
        return _finish_embedding_rows(journal, entry, result, ok=ok, note=note)
    if entry.kind == "created_files":
        snapshot = entry.meta.get("dir_snapshot") or {}
        created = new_files_since(snapshot)
        steps: list[dict[str, Any]] = []
        for path in created:
            digest = file_sha256(path)
            if digest is None:
                continue
            steps.append(
                {
                    "op": "remove_file",
                    "path": str(path),
                    "verify": str(path),
                    # The inverse may only delete the bytes this call left behind:
                    # a file edited since is someone else's and is reported, not
                    # removed.
                    "expected_after": [digest],
                }
            )
        # Directories come first in the list because the undo runs the steps in
        # reverse: the files have to leave before their directory can.
        created_dirs = new_dirs_since(snapshot)
        dir_steps = [
            {"op": "remove_dir", "path": str(path), "verify": str(path)}
            for path in sorted(created_dirs, key=lambda p: len(p.parts))
        ]
        steps = [*dir_steps, *steps]
        entry.targets = list(dict.fromkeys([*entry.targets, *[step["path"] for step in steps]]))
        return journal.finalize(entry, ok=ok, note=note, steps=steps, effect=bool(steps))
    if entry.kind == "shell":
        pre = entry.meta.get("git_pre")
        if pre:
            steps, unknown = build_shell_inverse(journal, pre, Path(entry.meta.get("cwd") or Path.cwd()))
            if unknown:
                entry.reversible = False
                entry.reason = ("the command did not finish cleanly, and " if not ok else "") + (
                    "cannot know the pre-state of: " + ", ".join(unknown[:10])
                )
                entry.steps = []
                return journal.finalize(entry, ok=ok, note=note)
            return journal.finalize(entry, ok=ok, note=note, steps=steps, effect=bool(steps))
    if effect is None:
        effect = journal.observed_effect(entry)
    return journal.finalize(entry, ok=ok, note=note, effect=effect)


def _finish_memory_row(journal: UndoJournal, entry: UndoEntry, result: Any, *, ok: bool, note: str) -> UndoEntry:
    """Seal a memory write: forget the row it created, or put back the one it bumped."""
    snapshot = entry.meta.get("memory") or {}
    from .memory import memory

    store = str(snapshot.get("store") or "")
    prior = snapshot.get("row") or None
    try:
        if snapshot.get("by_id"):
            # Id-addressed edit or forget: the prior row is the inverse, and the
            # guard is every editable field (pin and timestamp included).
            row_id = int(snapshot.get("row_id") or 0)
            live = memory.row_by_id("typed", row_id) if row_id else None
            if prior is None:
                # Nothing existed before the call, so it created nothing to undo.
                return journal.finalize(entry, ok=ok, note=note, steps=[], effect=False)
            if live is None:
                step = {
                    "op": "restore_memory",
                    "store": "typed",
                    "row": prior,
                    "expected_sha": "",
                    "digest": "edit",
                }
                return journal.finalize(entry, ok=ok, note=note, steps=[step], effect=True)
            live_sha = _memory_edit_sha(live)
            if _memory_edit_sha(prior) == live_sha:
                return journal.finalize(entry, ok=ok, note=note, steps=[], effect=False)
            step = {
                "op": "restore_memory",
                "store": "typed",
                "row": prior,
                "expected_sha": live_sha,
                "digest": "edit",
            }
            return journal.finalize(entry, ok=ok, note=note, steps=[step], effect=True)
        if store == "curated":
            key = str(snapshot.get("key") or "")
            live = memory.row_state("curated", key=key)
            if live is None:
                return journal.finalize(entry, ok=ok, note=note, steps=[], effect=False)
            digest = _memory_row_sha(live, store)
            if prior is None:
                step = {"op": "forget_memory", "store": store, "key": key, "expected_sha": digest}
            else:
                step = {"op": "restore_memory", "store": store, "row": prior, "expected_sha": digest}
            changed = prior is None or _memory_row_sha(prior, store) != digest
            return journal.finalize(entry, ok=ok, note=note, steps=[step], effect=changed)
        kind = str(snapshot.get("kind") or "")
        live = memory.row_state("typed", kind=kind, content=str(snapshot.get("content") or ""), project=snapshot.get("project"))
        if live is None:
            return journal.finalize(entry, ok=ok, note=note, steps=[], effect=False)
        digest = _memory_row_sha(live, store)
        if prior is None:
            step = {"op": "forget_memory", "store": store, "row_id": int(live.get("id") or 0), "expected_sha": digest}
        else:
            step = {"op": "restore_memory", "store": store, "row": prior, "expected_sha": digest}
        changed = prior is None or _memory_row_sha(prior, store) != digest
        return journal.finalize(entry, ok=ok, note=note, steps=[step], effect=changed)
    except Exception as exc:  # noqa: BLE001 - the action happened; say the inverse is unknown
        entry.reversible = False
        entry.reason = f"the memory store could not be re-read after the call: {exc}"
        entry.steps = []
        return journal.finalize(entry, ok=ok, note=note)


def _finish_embedding_rows(journal: UndoJournal, entry: UndoEntry, result: Any, *, ok: bool, note: str) -> UndoEntry:
    """Seal an index write: forget exactly the chunk ids this call added."""
    snapshot = entry.meta.get("embedding") or {}
    from .embeddings import embedding_store

    prefix = str(snapshot.get("prefix") or "")
    known = set(snapshot.get("ids") or [])
    try:
        if entry.tool in EMBEDDING_ADD_TOOLS:
            added = str((result or {}).get("chunk_id") or "") if isinstance(result, dict) else ""
            if added and added in known:
                # The row already existed and was replaced: its prior content is
                # not in this entry, so no inverse is claimed for it.
                entry.reversible = False
                entry.reason = f"chunk {added} already existed and its content was replaced, which cannot be put back"
                entry.steps = []
                return journal.finalize(entry, ok=ok, note=note, effect=True)
        current = embedding_store.chunk_ids(prefix)
    except Exception as exc:  # noqa: BLE001 - the action happened; say the inverse is unknown
        entry.reversible = False
        entry.reason = f"the semantic index could not be re-listed after the call: {exc}"
        entry.steps = []
        return journal.finalize(entry, ok=ok, note=note)
    steps: list[dict[str, Any]] = []
    for chunk_id in current:
        if chunk_id in known:
            continue
        digest = embedding_store.chunk_digest(chunk_id)
        if digest is None:
            continue
        steps.append({"op": "forget_embedding", "chunk_id": chunk_id, "expected_sha": digest, "source": prefix})
    return journal.finalize(entry, ok=ok, note=note, steps=steps, effect=bool(steps))


def _result_status(result: Any) -> tuple[bool, str]:
    """Whether a tool's return value reports success, and why when it does not."""
    if not isinstance(result, dict):
        return True, ""
    error = str(result.get("error") or "").strip()
    failed = bool(error) or str(result.get("success", "")).lower() == "false" or result.get("ok") is False
    if not failed:
        return True, ""
    note = error
    if not note:
        parts: list[str] = []
        returncode = result.get("returncode")
        if returncode not in (None, 0):
            parts.append(f"exit code {returncode}")
        stderr = str(result.get("stderr") or "").strip().splitlines()
        if stderr:
            parts.append(stderr[-1][:200])
        note = ", ".join(parts) or "the action reported failure"
    return False, note


class PreserveUnavailableError(RuntimeError):
    """The bytes an undo would displace cannot be journaled, so the undo must not run."""


class UndoJournalUnavailableError(RuntimeError):
    """The inverse could not be journaled, so the mutation must not run."""

    def __init__(self, tool: str, reason: str):
        super().__init__(f"undo journal unavailable for {tool}: {reason}")
        self.tool = tool
        self.reason = reason


def journaled_tool_call(
    journal: UndoJournal,
    tool: str,
    args: dict[str, Any],
    fn: Any,
    *,
    acknowledgement: dict[str, Any] | None = None,
) -> Any:
    """Run ``fn`` with its inverse journaled before and verified after.

    A mutation whose inverse cannot be recorded is refused: the product never
    acts without an undo record (CREW rule 2), so a journal that cannot write is
    a stop condition rather than a reason to proceed unprotected.
    """
    entry = None
    try:
        entry = begin_tool(journal, tool, args)
    except Exception as exc:  # noqa: BLE001 - reported, never silently ignored
        if tool in MUTATING_TOOLS:
            raise UndoJournalUnavailableError(tool, str(exc)) from exc
        entry = None
    if entry is not None and acknowledgement:
        # The audit chain: this journal entry is the one the person's acceptance
        # authorised. A missing store never blocks an action already journaled.
        try:
            from .acknowledgement import get_acknowledgements

            get_acknowledgements().link(str(acknowledgement.get("id") or ""), entry.id)
        except Exception:  # noqa: BLE001
            pass
    try:
        result = fn()
    except Exception as exc:
        _seal(journal, entry, {"error": str(exc)})
        raise
    _seal(journal, entry, result)
    return result


def _seal(journal: UndoJournal, entry: UndoEntry | None, result: Any) -> None:
    """Seal an entry without ever letting a sealing failure hide the action.

    The inverse was written *before* the action, so even when the seal cannot be
    persisted the action is still recoverable: the entry stays on disk and the
    next start recovers it. In this process it is marked ``partial`` so a "take
    it back" works now instead of waiting for a restart.
    """
    if entry is None:
        return
    try:
        finish_tool(journal, entry, result)
    except Exception:  # noqa: BLE001 - the action already happened; its record must survive
        entry.state = PARTIAL
        entry.error = "the action ran but its journal entry could not be sealed; the inverse written before it is intact"
        try:
            journal._write(entry)
        except Exception:  # noqa: BLE001 - worst case the pre-action entry is recovered on restart
            pass


# ---------------------------------------------------------------------------
# Settings / policy journaling
# ---------------------------------------------------------------------------


def journal_setting(
    journal: UndoJournal,
    *,
    tool: str,
    description: str,
    path: Path | str,
    keys: list[str],
    value: Any,
    present: bool,
    targets: list[str] | None = None,
    drop_if_empty: bool = False,
) -> UndoEntry:
    """Journal a settings/policy key change before it is written."""
    return journal.begin(
        tool=tool,
        kind="settings",
        description=description,
        targets=targets or [str(path), ".".join(keys)],
        steps=[
            {
                "op": "set_setting",
                "path": str(path),
                "keys": list(keys),
                "value": value,
                "present": bool(present),
                "drop_if_empty": bool(drop_if_empty),
                "verify": "",
                "expected": {"value": value if present else None},
            }
        ],
        reversible=True,
    )


def finish_setting(journal: UndoJournal, entry: UndoEntry, value: Any, *, ok: bool = True, note: str = "") -> UndoEntry:
    """Seal a settings entry with the value the change left behind."""
    for step in entry.steps:
        step["expected"] = {"value": value}
    return journal.finalize(entry, ok=ok, note=note)


# ---------------------------------------------------------------------------
# Computer control
# ---------------------------------------------------------------------------


def computer_action_decision(action: str) -> str:
    """The inventory decision for one desktop action, or ``refused`` when unnamed."""
    from .undo_inventory import ACKNOWLEDGED, READ_ONLY, REFUSED, REVERSIBLE, decision_for

    entry = decision_for("computer_action", {"action": action})
    if entry is None:
        return REFUSED
    if entry.guarantee == REVERSIBLE:
        return REVERSIBLE
    if entry.guarantee == ACKNOWLEDGED:
        return ACKNOWLEDGED
    if entry.guarantee == READ_ONLY:
        return READ_ONLY
    return REFUSED


def begin_computer_action(
    journal: UndoJournal,
    action: str,
    args: dict[str, Any],
    *,
    steps: list[dict[str, Any]] | None = None,
    reversible: bool = False,
    reason: str = "",
    acknowledgement: dict[str, Any] | None = None,
) -> UndoEntry:
    """Journal a desktop action before it runs.

    A pointer move, a window focus and an application launch each carry a real
    inverse (``steps``), journaled before the action so a crash cannot leave them
    unrecoverable. A keystroke or a click has none: the entry is written as not
    reversible, and it records the person's named acknowledgement when one was
    given, so the audit shows who accepted an action that cannot be taken back.
    """
    preview = ", ".join(f"{k}={v}" for k, v in args.items() if v is not None)[:200]
    meta: dict[str, Any] = {"action": action, "args": dict(args)}
    if acknowledgement:
        meta["acknowledged"] = dict(acknowledgement)
    return journal.begin(
        tool="computer_action",
        kind="computer",
        description=f"computer action {action} ({preview})",
        targets=[],
        steps=list(steps or []),
        reversible=bool(reversible) and bool(steps),
        reason=reason or "pointer and keyboard actions cannot be replayed backwards",
        meta=meta,
        deferred_steps=False,
    )


# The undo path runs in whichever process asks to take an action back, and it
# needs the same desktop backends the action used. Production reads the defaults;
# a test injects its own so recovery can be proven without touching a real
# pointer or window.
_desktop_override: tuple[Any, Any] | None = None


def desktop_backends() -> tuple[Any, Any]:
    """(mouse, window manager) used to perform a desktop inverse."""
    if _desktop_override is not None:
        return _desktop_override
    from .computer.mouse import default_mouse
    from .computer.window_manager import default_window_manager

    return default_mouse(), default_window_manager()


def set_desktop_backends(mouse: Any = None, windows: Any = None) -> None:
    """Point the desktop inverses at specific backends (tests, or a host app)."""
    global _desktop_override
    if mouse is None and windows is None:
        _desktop_override = None
        return
    current_mouse, current_windows = desktop_backends()
    _desktop_override = (mouse or current_mouse, windows or current_windows)


_journal: UndoJournal | None = None
_journal_lock = threading.Lock()


def get_undo_journal(root: Path | str | None = None) -> UndoJournal:
    global _journal
    if root is not None:
        return UndoJournal(root)
    with _journal_lock:
        if _journal is None:
            _journal = UndoJournal()
        return _journal


def reset_undo_journal() -> None:
    """Drop the process-wide journal (tests, or a ROVER_HOME change)."""
    global _journal
    with _journal_lock:
        _journal = None


__all__ = [
    "ABORTED",
    "APPLIED",
    "DASHBOARD_TOOLS",
    "DIR_SNAPSHOT_TOOLS",
    "FAILED",
    "FILE_STATE_TOOLS",
    "INVERSE_TOOLS",
    "RECORDING_TOOLS",
    "MUTATING_TOOLS",
    "NOT_REVERSIBLE",
    "PARTIAL",
    "PENDING",
    "PreserveUnavailableError",
    "UNDOABLE_STATES",
    "UNDONE",
    "UndoEntry",
    "UndoJournal",
    "UndoJournalUnavailableError",
    "begin_computer_action",
    "begin_tool",
    "computer_action_decision",
    "build_shell_inverse",
    "capture_git_pre_state",
    "capture_path",
    "desktop_backends",
    "dir_snapshot_root",
    "expected_after_digests",
    "describe_tool",
    "file_sha256",
    "file_state_step",
    "file_state_target",
    "finish_setting",
    "finish_tool",
    "get_undo_journal",
    "git_root",
    "journal_setting",
    "journaled_tool_call",
    "live_state",
    "new_files_since",
    "reset_undo_journal",
    "set_desktop_backends",
    "sha256_bytes",
    "snapshot_dir",
]
