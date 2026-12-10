"""The named acknowledgement for an action that cannot be undone.

Some actions have no inverse. A keystroke in another application's window cannot
be replayed backwards, and no amount of journaling makes it so. Transparency
alone is not recovery, so the product does not merely *say* that: it refuses the
action, and it runs only after the person gives a confirmation that is distinct
from the ordinary approval —

* it names the action (``TYPE CANNOT BE UNDONE``), and the person must send that
  exact phrase;
* it is bound to one exact call, by the digest of the arguments, so accepting a
  keystroke into a field never authorises a different keystroke;
* it is spent by the first use, and expires;
* it is written to the journal, so the audit shows who accepted what.

The ordinary approval answers "may I act?"; this answers "do you accept that this
one cannot be taken back?". They are separate records on purpose.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_TTL_SECONDS = 300
PENDING = "pending"
ACCEPTED = "accepted"
USED = "used"
EXPIRED = "expired"
DECLINED = "declined"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def phrase_for(action: str) -> str:
    """The exact words a person must send to accept one irreversible action."""
    words = str(action or "this action").replace("_", " ").strip().upper()
    return f"{words} CANNOT BE UNDONE"


def digest(tool: str, action: str, args: dict[str, Any] | None) -> str:
    payload = json.dumps({"tool": tool, "action": action, "args": args or {}}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def summarize(action: str, args: dict[str, Any] | None) -> str:
    """One plain sentence describing the irreversible thing that would happen."""
    args = dict(args or {})
    if action == "type":
        text = str(args.get("text") or "")
        shown = text if len(text) <= 160 else text[:157] + "..."
        where = str(args.get("expect") or "").strip()
        return f'type "{shown}"' + (f" into {where}" if where else " into the focused window")
    if action == "press_key":
        return f"press {args.get('key')} in the focused window"
    if action == "hotkey":
        keys = "+".join(str(k) for k in (args.get("keys") or []))
        return f"press {keys} in the focused window"
    if action in ("click", "double_click", "right_click"):
        return f"{action.replace('_', ' ')} at ({args.get('x')}, {args.get('y')})"
    if action == "scroll":
        return f"scroll {args.get('amount')} on the live desktop"
    if action == "close_application":
        return f"close {args.get('name') or 'an application'}, discarding anything it has not written"
    return f"{action} on the live desktop"


_TOOL_ARG_KEYS = (
    "prompt",
    "objective",
    "goal",
    "task",
    "instruction",
    "description",
    "command",
    "text",
    "input",
    "path",
)


def summarize_tool(tool: str, args: dict[str, Any] | None) -> str:
    """One plain sentence describing the irreversible thing a tool would do.

    A tool that runs other agents cannot be undone, but its shape is nothing like
    a keystroke, so it says what it was asked to do rather than where it clicked.
    """
    args = dict(args or {})
    for key in _TOOL_ARG_KEYS:
        value = str(args.get(key) or "").strip()
        if not value:
            continue
        shown = " ".join(value.split())
        if len(shown) > 160:
            shown = shown[:157] + "..."
        return f'run {tool} with "{shown}"'
    return f"run {tool}"


class AcknowledgementStore:
    """Pending, accepted and spent acknowledgements, on disk and in an audit log."""

    def __init__(self, path: Path | str | None = None, *, ttl_seconds: int = DEFAULT_TTL_SECONDS):
        if path is None:
            from .config import config

            path = config.resolve_path("data/acknowledgements.json")
        self.path = Path(path)
        self.ttl_seconds = int(ttl_seconds)
        self._lock = threading.RLock()

    # -- storage --------------------------------------------------------
    def _read(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return []

    def _write(self, items: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(items[-200:], indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def _audit(self, event: str, payload: dict[str, Any]) -> None:
        try:
            with (self.path.parent / "acknowledgements.audit.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"ts": _now(), "event": event, **payload}, sort_keys=True) + "\n")
        except OSError:
            pass

    def _expired(self, item: dict[str, Any]) -> bool:
        try:
            created = datetime.fromisoformat(str(item.get("created_at") or ""))
        except ValueError:
            return True
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) > created + timedelta(seconds=self.ttl_seconds)

    # -- the three steps -------------------------------------------------
    def request(self, tool: str, action: str, args: dict[str, Any] | None, summary: str = "") -> dict[str, Any]:
        """Record that an irreversible action is waiting for the person's word."""
        args = dict(args or {})
        fingerprint = digest(tool, action, args)
        with self._lock:
            items = self._read()
            for item in items:
                if item.get("state") == PENDING and item.get("args_digest") == fingerprint and not self._expired(item):
                    return dict(item)
            item = {
                "id": f"ack_{uuid.uuid4().hex[:12]}",
                "tool": str(tool),
                "action": str(action),
                "args": args,
                "args_digest": fingerprint,
                "summary": summary or summarize(action, args),
                "phrase": phrase_for(action),
                "state": PENDING,
                "created_at": _now(),
                "accepted_at": "",
                "accepted_by": "",
                "accepted_from": "",
                "used_at": "",
                "entry_id": "",
            }
            items.append(item)
            self._write(items)
        self._audit("requested", {"id": item["id"], "tool": tool, "action": action, "summary": item["summary"]})
        return dict(item)

    def accept(
        self, request_id: str, phrase: str, *, accepted_by: str = "the person at this machine", source: str = "gateway"
    ) -> dict[str, Any]:
        """Accept one pending request, with the exact phrase the card showed."""
        with self._lock:
            items = self._read()
            for item in items:
                if item.get("id") != request_id:
                    continue
                if item.get("state") == ACCEPTED:
                    return {"success": True, "acknowledgement": dict(item), "already_accepted": True}
                if item.get("state") != PENDING:
                    return {"success": False, "error": f"acknowledgement {request_id} is {item.get('state')}"}
                if self._expired(item):
                    item["state"] = EXPIRED
                    self._write(items)
                    return {
                        "success": False,
                        "error": "this acknowledgement request expired before it was accepted; ask again",
                        "expired": True,
                    }
                if str(phrase or "").strip() != str(item.get("phrase") or ""):
                    self._audit("phrase_mismatch", {"id": request_id, "sent": str(phrase or "")[:80]})
                    return {
                        "success": False,
                        "error": f"the confirmation did not match. Send exactly: {item.get('phrase')}",
                        "phrase": item.get("phrase"),
                    }
                item["state"] = ACCEPTED
                item["accepted_at"] = _now()
                item["accepted_by"] = str(accepted_by or "the person at this machine")
                item["accepted_from"] = str(source or "gateway")
                self._write(items)
                record = dict(item)
                break
            else:
                return {"success": False, "error": f"no acknowledgement request {request_id}"}
        self._audit(
            "accepted",
            {
                "id": record["id"],
                "tool": record["tool"],
                "action": record["action"],
                "summary": record["summary"],
                "accepted_by": record["accepted_by"],
                "accepted_from": record["accepted_from"],
            },
        )
        return {"success": True, "acknowledgement": record}

    def decline(self, request_id: str, *, declined_by: str = "the person at this machine") -> dict[str, Any]:
        with self._lock:
            items = self._read()
            for item in items:
                if item.get("id") == request_id and item.get("state") in (PENDING, ACCEPTED):
                    item["state"] = DECLINED
                    item["accepted_by"] = str(declined_by)
                    item["accepted_at"] = _now()
                    self._write(items)
                    self._audit("declined", {"id": request_id, "declined_by": declined_by})
                    return {"success": True, "acknowledgement": dict(item)}
        return {"success": False, "error": f"no pending acknowledgement {request_id}"}

    def consume(self, tool: str, action: str, args: dict[str, Any] | None) -> dict[str, Any] | None:
        """Spend the acceptance for exactly this call, or return ``None``."""
        fingerprint = digest(tool, action, args)
        with self._lock:
            items = self._read()
            for item in items:
                if item.get("state") != ACCEPTED or item.get("args_digest") != fingerprint:
                    continue
                if self._expired(item):
                    item["state"] = EXPIRED
                    self._write(items)
                    return None
                item["state"] = USED
                item["used_at"] = _now()
                self._write(items)
                record = dict(item)
                break
            else:
                return None
        self._audit("used", {"id": record["id"], "tool": tool, "action": action})
        return record

    def link(self, acknowledgement_id: str, entry_id: str) -> None:
        """Attach the journal entry the acknowledgement authorised, for the audit."""
        with self._lock:
            items = self._read()
            for item in items:
                if item.get("id") == acknowledgement_id:
                    item["entry_id"] = str(entry_id)
                    self._write(items)
                    self._audit("journaled", {"id": acknowledgement_id, "entry_id": str(entry_id)})
                    return

    # -- surfaces --------------------------------------------------------
    def get(self, request_id: str) -> dict[str, Any] | None:
        """One request by id, whatever its state."""
        with self._lock:
            for item in self._read():
                if item.get("id") == request_id:
                    return dict(item)
        return None

    def pending(self) -> list[dict[str, Any]]:
        with self._lock:
            items = self._read()
        out = [
            {
                "id": item["id"],
                "tool": item.get("tool"),
                "action": item.get("action"),
                "summary": item.get("summary"),
                "phrase": item.get("phrase"),
                "created_at": item.get("created_at"),
                "args_digest": item.get("args_digest"),
            }
            for item in items
            if item.get("state") == PENDING and not self._expired(item)
        ]
        return out

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            items = self._read()
        return list(reversed(items))[: max(1, int(limit))]

    def status(self) -> dict[str, Any]:
        return {
            "pending": len(self.pending()),
            "path": str(self.path),
            "ttl_seconds": self.ttl_seconds,
            "phrases": "the exact words shown on each pending request",
        }


def await_acceptance(
    store: AcknowledgementStore,
    request_id: str,
    timeout: float,
    *,
    poll: float = 0.1,
    should_cancel: Any = None,
) -> dict[str, Any]:
    """Wait for one acknowledgement to be accepted, without spending it.

    The caller that returns the ``acknowledgement_required`` result cannot wait
    inside the tool call: the person's answer arrives through a different HTTP
    request. The agent loop can, and does, so an accepted phrase resumes the
    exact call it was blocking instead of ending the turn as a false wait.
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        item = store.get(request_id)
        if item is not None:
            state = str(item.get("state") or "")
            if state == ACCEPTED:
                return {"state": "accepted", "acknowledgement": item}
            if state in (DECLINED, EXPIRED, USED):
                return {"state": state, "acknowledgement": item}
        if should_cancel is not None and should_cancel():
            return {"state": "cancelled"}
        if time.monotonic() >= deadline:
            return {"state": "timeout"}
        time.sleep(max(0.01, min(0.5, poll)))


_store: AcknowledgementStore | None = None
_store_lock = threading.Lock()


def get_acknowledgements() -> AcknowledgementStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = AcknowledgementStore()
        return _store


def reset_acknowledgements() -> None:
    global _store
    with _store_lock:
        _store = None


__all__ = [
    "ACCEPTED",
    "DECLINED",
    "EXPIRED",
    "PENDING",
    "USED",
    "AcknowledgementStore",
    "digest",
    "get_acknowledgements",
    "phrase_for",
    "reset_acknowledgements",
    "summarize",
    "summarize_tool",
]
