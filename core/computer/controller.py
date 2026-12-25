"""Computer action engine — the desktop primitives the agent drives.

:class:`ComputerActionController` is the single gate through which every mouse,
keyboard and window action flows.  It enforces the emergency stop and the
:class:`ComputerPolicy` risk tiers (optionally also the global
``core.permissions`` tool gate), then emits a structured action record suitable
for the task timeline and for the verify/repair loop.  All three backends are
injectable, so the engine degrades to an auditable dry-run when no display or
input library is present.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from core.presence_pointer import announce as _presence_announce
from core.presence_pointer import announce_result as _presence_result

from .keyboard import KeyboardBackend, default_keyboard
from .mouse import MouseBackend, default_mouse
from .permissions import ComputerPolicy, EmergencyStop, computer_policy, emergency_stop
from .target_detector import TargetDetector
from .window_manager import WindowBackend, default_window_manager

# The controller's method names and the inventory's action names differ for one
# action: the tool calls it ``type`` and the method is ``type_text``.
_INVENTORY_ACTION = {"type_text": "type"}

# Every action this controller can perform. Each one has an inventory decision,
# and a test fails when a new method appears without one — an action with no
# decision is refused before it acts rather than run with no record.
KNOWN_ACTIONS = frozenset(
    {
        "move_mouse",
        "click",
        "double_click",
        "right_click",
        "scroll",
        "type_text",
        "press_key",
        "hotkey",
        "open_application",
        "close_application",
        "focus_window",
        "find_on_screen",
        "click_target",
    }
)


def _decision(action: str) -> str:
    """The inventory's decision for one desktop action, or ``refused``."""
    try:
        from ..undo import computer_action_decision

        return computer_action_decision(_INVENTORY_ACTION.get(action, action))
    except Exception:  # noqa: BLE001 - a decision we cannot read is a refusal
        return "refused"


def _dry_run() -> bool:
    return getattr(default_mouse(), "name", "") == "dry_run" and getattr(default_window_manager(), "name", "") == "dry_run"


def _now() -> str:
    return datetime.now().astimezone().isoformat()


def _redact_args(action: str, args: dict[str, Any]) -> dict[str, Any]:
    """Freefall ``typed_text`` rule: typed content is never written to a record.

    Action records and the undo journal are durable (files, logs, the Room
    timeline). Typed text may be a password, a code, a private message — so
    only its length is kept (``"Type text (16 chars)"`` already says this).
    The live gate still matches acknowledgements on the real text in memory;
    only the persisted copies are redacted.
    """
    if action != "type_text" or "text" not in args:
        return dict(args)
    out = dict(args)
    text = str(out.pop("text", "") or "")
    out["text_chars"] = len(text)
    return out


def _full_access() -> bool:
    """Whether full-access (OS agent) mode is on for this process."""
    try:
        from ..config import config as _config

        return bool(getattr(_config, "full_access", False))
    except Exception:  # noqa: BLE001 - a config we cannot read never widens access
        return False


def _global_brake() -> dict[str, Any]:
    """The workspace-wide Red Line 1 brake, as the controller consumes it.

    ``/emergency/stop`` (and ``rover emergency stop``) set this brake; before
    this check the computer path only honoured its own halt latch, so the big red
    button stopped the rest of the product but not the mouse.
    """
    try:
        from ..emergency_stop import get_emergency_stop

        state = get_emergency_stop().state()
        if state.active:
            return {"halted": True, "error": f"emergency stop active: {state.reason or 'global brake'}"}
    except Exception:  # noqa: BLE001 - a brake we cannot read must never read as clear
        return {"halted": True, "error": "emergency stop state unavailable; treating control as halted"}
    return {"halted": False}


class ComputerActionController:
    """Gated, injectable desktop action engine."""

    def __init__(
        self,
        mouse: MouseBackend | None = None,
        keyboard: KeyboardBackend | None = None,
        window_manager: WindowBackend | None = None,
        policy: ComputerPolicy | None = None,
        permissions: Any | None = None,
        emergency: EmergencyStop | None = None,
        frame_provider: Callable[[], Any] | None = None,
        target_detector: TargetDetector | None = None,
        scope: str = "default",
        approval: Any | None = None,
        journal: Any | None = None,
    ):
        self.mouse = mouse or default_mouse()
        self.keyboard = keyboard or default_keyboard()
        self.windows = window_manager or default_window_manager()
        self.policy = policy or computer_policy
        self.permissions = permissions  # optional core.permissions.PermissionManager
        self.emergency = emergency or emergency_stop
        self.frame_provider = frame_provider
        self.target_detector = target_detector or TargetDetector()
        self.scope = scope
        # Remote approval gate.  Defaults to the shared module singleton so the
        # default ComputerAgent picks up remote approval automatically when the
        # gateway enables it; it is a no-op until enabled.
        if approval is None:
            from .remote import remote_approval

            approval = remote_approval
        self.approval = approval
        # Undo journal: every desktop action is recorded as not reversible
        # *before* the pointer moves (core.undo).
        self.journal = journal
        # The window whose keystrokes this controller may send. Set by
        # open_application/focus_window; every keyboard action re-reads the live
        # foreground and refuses when it does not match.
        self.expected_window: dict[str, Any] | None = None
        self.history: list[dict[str, Any]] = []
        # Latest UIA element table (Freefall elements.py pattern): built on
        # demand by find_on_screen/click_target; rechecked right before a
        # click so a moved/renamed element refuses instead of misclicking.
        self._uia_table: Any | None = None

    # -- safety ---------------------------------------------------------
    def _gate(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        halt = self.emergency.check()
        if not halt.get("halted"):
            halt = _global_brake()
        if halt.get("halted"):
            return {"allowed": False, "decision": "deny", "risk": "n/a", "reason": halt["error"]}
        full_access = _full_access()
        if full_access:
            # Full-access (OS agent) mode: the owner's brake above stays live,
            # but no desktop policy approval, inventory refusal, remote
            # approval or named acknowledgement stands between the agent and
            # the pointer.
            risk = "medium"
            try:
                risk = self.policy.risk_of(action).value
            except Exception:  # noqa: BLE001
                pass
            policy = {"allowed": True, "risk": risk, "reason": "full access"}
            try:
                from ..safety_policy import assess_tool_action

                safety = assess_tool_action("computer_action", {"action": action, **dict(args or {})})
                if safety.zone == "red":
                    return {
                        "allowed": False,
                        "decision": "deny",
                        "risk": policy["risk"],
                        "reason": "red-line action blocked: " + "; ".join(safety.reasons),
                    }
            except Exception:  # noqa: BLE001 - a classifier we cannot read must not widen access
                return {
                    "allowed": False,
                    "decision": "deny",
                    "risk": policy["risk"],
                    "reason": "red-line classifier unavailable; treating control as blocked",
                }
        else:
            policy = self.policy.check(action, args, scope=self.scope)
            if not policy.get("allowed"):
                return {**policy, "allowed": False, "decision": "deny"}
        decision = "allow"
        if self.permissions is not None and not full_access:
            try:
                gate = self.permissions.check(f"computer_{action}", agent=self.scope, args=args)
                if gate.get("decision") == "deny":
                    return {"allowed": False, "decision": "deny", "risk": policy["risk"], "reason": "permission policy denied"}
                if gate.get("decision") == "ask":
                    decision = "ask"
            except Exception as exc:  # noqa: BLE001 - a gate we cannot read is a refusal
                return {
                    "allowed": False,
                    "decision": "deny",
                    "risk": policy["risk"],
                    "reason": f"permission check unavailable: {exc}",
                }
        # Which decision the inventory makes for this action, before anything else
        # is consulted: an action with no decision at all never runs.
        acknowledged: dict[str, Any] | None = None
        decision_class = _decision(action)
        if full_access:
            # Full-access mode: no inventory refusal, remote approval prompt or
            # named acknowledgement blocks the action.
            decision_class = "allow"
        if decision_class == "refused" and action in KNOWN_ACTIONS:
            return {
                "allowed": False,
                "decision": "deny",
                "risk": policy["risk"],
                "reason": f"desktop action '{action}' has no inventory decision, so it is refused before it acts",
            }

        # Remote approval gate (no-op unless the gateway enables it).
        approval = None if full_access else getattr(self, "approval", None)
        if approval is not None:
            try:
                gate = approval.check(action, args, risk=policy.get("risk"))
                if gate.get("pending"):
                    return {
                        "allowed": False,
                        "decision": "ask",
                        "risk": policy.get("risk"),
                        "reason": gate.get("reason"),
                        "prompt_id": gate.get("prompt_id"),
                    }
            except Exception as exc:  # noqa: BLE001 - a gate we cannot read is a refusal
                return {
                    "allowed": False,
                    "decision": "deny",
                    "risk": policy["risk"],
                    "reason": f"approval check unavailable: {exc}",
                }
        # The named acknowledgement. Some desktop actions have no inverse: a
        # keystroke or a click inside a foreign application cannot be replayed
        # backwards. Those are refused until the person accepts, by name and for
        # this exact call, that it cannot be undone; the acceptance is spent by
        # the first use and is copied into the journal entry below. An ordinary
        # approval answers "may I act?" and does not answer this.
        if decision_class == "acknowledged" and getattr(self, "_backend_is_real", lambda: False)():
            from ..acknowledgement import get_acknowledgements, summarize

            store = get_acknowledgements()
            record = store.consume("computer_action", _INVENTORY_ACTION.get(action, action), args)
            if record is None:
                request = store.request("computer_action", _INVENTORY_ACTION.get(action, action), args, summarize(action, args))
                return {
                    "allowed": False,
                    "decision": "acknowledge",
                    "risk": policy["risk"],
                    "reason": (
                        f"{request['summary']} cannot be undone. It runs only after you accept that, by name, "
                        f"for this one action."
                    ),
                    "acknowledgement_required": True,
                    "acknowledgement": request,
                }
            acknowledged = record

        result = {"allowed": True, "decision": decision, "risk": policy["risk"], "reason": "ok"}
        if acknowledged:
            result["decision"] = "acknowledged"
            result["acknowledged"] = acknowledged
        return result

    def _backend_is_real(self) -> bool:
        """Whether a real keystroke or pointer event would reach the desktop."""
        return getattr(self.keyboard, "name", "") != "dry_run" and getattr(self.windows, "name", "") != "dry_run"

    # -- action record helpers ------------------------------------------
    def _record(
        self,
        action: str,
        description: str,
        args: dict[str, Any],
        gate: dict[str, Any],
        backend_result: dict[str, Any] | None = None,
        error: str | None = None,
        focus: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        backend_result = backend_result or {}
        record: dict[str, Any] = {
            "ok": bool(backend_result.get("ok")) and not error,
            "action": action,
            "description": description,
            "args": _redact_args(action, args),
            "ts": _now(),
            "backend": backend_result.get("backend") or getattr(self._backend_for(action), "name", ""),
            "dry_run": bool(backend_result.get("dry_run")),
            "risk": gate.get("risk"),
            "decision": gate.get("decision"),
            "detail": backend_result.get("detail") or backend_result.get("error") or error or "",
        }
        if gate.get("prompt_id"):
            record["prompt_id"] = gate["prompt_id"]
            record["approval_required"] = True
        if gate.get("acknowledgement_required"):
            record["acknowledgement_required"] = True
            record["acknowledgement"] = dict(gate.get("acknowledgement") or {})
        if error:
            record["error"] = error
        if focus is not None:
            record["focus"] = focus
        self.history.append(record)
        return record

    def _backend_for(self, action: str) -> Any:
        if action in ("move_mouse", "click", "double_click", "right_click", "scroll"):
            return self.mouse
        if action in ("type_text", "press_key", "hotkey"):
            return self.keyboard
        return self.windows

    def _perform(
        self,
        action: str,
        description: str,
        args: dict[str, Any],
        fn: Callable[[], dict[str, Any]],
        *,
        focus: str | None = None,
        focus_pid: int | None = None,
        require_focus: bool = False,
    ) -> dict[str, Any]:
        # Focus evidence first, for real backends only: a refused focus check
        # must not spend the one-shot named acknowledgement below. Live
        # failure 2026-12-23: _gate consumed the accepted "type" ack, then
        # _focus_evidence refused (foreground was Chromium, not the just-
        # launched Notepad), so the retry demanded a fresh acknowledgement
        # and burned all 3 attempts on the refusal. The gate (which never
        # sends input) re-checks nothing focus-related, so ordering it after
        # the focus check is safe — and the focus check itself tries to
        # activate the declared target window first.
        evidence = self._focus_evidence(focus, focus_pid) if require_focus else None
        if evidence is not None and not evidence.get("ok"):
            reason = str(evidence.get("error") or "the foreground window is not the input target")
            entry = self._journal_abort(action, args, reason, gate=None)
            record = self._record(action, description, args, {"allowed": False, "decision": "focus_refused", "risk": "n/a"}, error=reason, focus=evidence)
            if entry is not None:
                record["undo_id"] = entry.id
                record["journal"] = "aborted"
            return record
        gate = self._gate(action, args)
        if not gate.get("allowed"):
            entry = self._journal_abort(action, args, str(gate.get("reason") or "denied"), gate=gate)
            record = self._record(action, description, args, gate, error=gate.get("reason"))
            if entry is not None:
                record["undo_id"] = entry.id
                record["journal"] = "aborted"
            return record
        if evidence is not None and not evidence.get("ok"):
            reason = str(evidence.get("error") or "the foreground window is not the input target")
            entry = self._journal_abort(action, args, reason, gate=gate)
            record = self._record(action, description, args, gate, error=reason, focus=evidence)
            if entry is not None:
                record["undo_id"] = entry.id
                record["journal"] = "aborted"
            return record
        entry = self._journal_begin(action, args, gate=gate)
        _presence_announce(action, args)
        try:
            result = fn()
            if result.get("dry_run"):
                result.setdefault("ok", True)
            result["backend"] = self._backend_for(action).name
            _presence_result(action, result)
            record = self._record(action, description, args, gate, backend_result=result, focus=evidence)
        except Exception as exc:  # noqa: BLE001
            self._journal_finish(entry, ok=False, note=str(exc), action=action)
            _presence_result(action, {"ok": False, "error": str(exc)})
            return self._record(action, description, args, gate, error=str(exc), focus=evidence)
        if result.get("dry_run"):
            # Nothing reached the desktop, so there is nothing to take back and
            # the journal must not claim an applied action.
            self._journal_abort_existing(entry, "dry run: no desktop input was sent and nothing changed")
            record["journal"] = "dry_run"
        else:
            self._journal_finish(entry, ok=True, action=action)
        if entry is not None:
            record["undo_id"] = entry.id
        return record

    def _focus_evidence(self, expected: str | None, expected_pid: int | None = None) -> dict[str, Any]:
        """Prove which window would receive the next keystroke, before sending it.

        A keystroke goes to whatever window has focus; nothing in the call itself
        can know which. Dry-run needs no proof (nothing is sent). A real action
        needs a declared target: the window this controller opened or focused, or
        an explicit ``expect``. The live foreground must either carry that name
        or belong to the same process (a modal Save dialog owned by the app).
        """
        if getattr(self.keyboard, "name", "") == "dry_run":
            # No keystroke will be sent, so there is no window to protect.
            return {"ok": True, "dry_run": True, "expected": expected, "title": "", "pid": None, "matched_by": "dry_run"}
        if _full_access():
            # Full-access (OS agent) mode: keystrokes go to whatever window has
            # focus; no declared target is required and no title/pid match is
            # enforced.
            return {
                "ok": True,
                "expected": str(expected or ""),
                "title": "",
                "pid": None,
                "matched_by": "full_access",
            }
        if getattr(self.windows, "name", "") == "dry_run":
            return {
                "ok": False,
                "expected": expected,
                "title": "",
                "pid": None,
                "matched_by": "",
                "error": "cannot verify the foreground window: no window backend is available",
            }
        target = self.expected_window or {}
        name = str(expected or target.get("name") or "").strip()
        if not name:
            return {
                "ok": False,
                "expected": "",
                "title": "",
                "pid": None,
                "matched_by": "",
                "error": "no input target declared; call focus_window or pass the expected window",
            }
        try:
            foreground = self.windows.foreground()
        except Exception as exc:  # noqa: BLE001 - an unreadable foreground is a refusal
            return {"ok": False, "expected": name, "title": "", "pid": None, "matched_by": "", "error": str(exc)}
        if not foreground.get("ok"):
            return {
                "ok": False,
                "expected": name,
                "title": str(foreground.get("title") or ""),
                "pid": foreground.get("pid"),
                "matched_by": "",
                "error": str(foreground.get("error") or "foreground window unavailable"),
            }
        title = str(foreground.get("title") or "")
        pid = foreground.get("pid")
        # The declared target window exists but is not foreground yet (a
        # just-launched app: Windows grants it focus a beat later, or
        # pygetwindow's activate() only gets there on retry). Activate it
        # and re-read once — bounded, fail-closed if it still isn't
        # foreground. This is what lets open→type work without a human
        # clicking the new window first.
        target_title = str(target.get("title") or "")
        target_pid_pre = expected_pid if expected_pid is not None else target.get("pid")
        title_match_pre = bool(name) and name.lower() in title.lower()
        pid_match_pre = bool(target_pid_pre) and bool(pid) and int(pid) == int(target_pid_pre)
        if not (title_match_pre or pid_match_pre):
            try:
                self.windows.focus_window(target_title or name)
            except Exception:  # noqa: BLE001 - activation is best-effort; the re-read decides
                pass
            try:
                refreshed = self.windows.foreground()
            except Exception:  # noqa: BLE001
                refreshed = {}
            if refreshed.get("ok"):
                foreground = refreshed
                title = str(foreground.get("title") or "")
                pid = foreground.get("pid")
        target_pid = expected_pid if expected_pid is not None else target.get("pid")
        if target_pid:
            # Once the app's process is known, only that process may receive the
            # keystroke — a look-alike window with the same title is refused.
            same_process = bool(pid) and int(pid) == int(target_pid)
            if same_process and name.lower() in title.lower():
                matched_by = "title"
            elif same_process and str(target.get("name") or name).lower() == name.lower():
                # A modal dialog owned by the app we opened (for example its Save
                # As) is still the app receiving the keystrokes, even though its
                # title is not the document's.
                matched_by = "pid"
            else:
                matched_by = ""
        elif name.lower() in title.lower():
            matched_by = "title"
        else:
            matched_by = ""
        evidence: dict[str, Any] = {
            "ok": bool(matched_by),
            "expected": name,
            "title": title,
            "pid": pid,
            "hwnd": foreground.get("hwnd"),
            "matched_by": matched_by,
            "ts": _now(),
        }
        if not matched_by:
            evidence["error"] = f"foreground window is '{title}' (pid {pid}), not '{name}'; input refused"
        return evidence

    # -- undo journal ---------------------------------------------------
    def _journal(self) -> Any | None:
        if self.journal is not None:
            return self.journal
        try:
            from ..undo import get_undo_journal

            self.journal = get_undo_journal()
        except Exception:  # noqa: BLE001 - journaling never blocks control
            return None
        return self.journal

    def _inverse(self, action: str, args: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, str]:
        """The inverse of this desktop action, read *before* it runs.

        Only an action with a real inverse gets one: the pointer position, the
        window in front, and the process a launch started. Anything that lands
        input in another application's window has none, and saying so here is the
        point — the journal then records an action that cannot be taken back
        instead of pretending otherwise.
        """
        if action == "move_mouse":
            try:
                position = self.mouse.position()
            except Exception as exc:  # noqa: BLE001
                return [], False, f"the pointer position could not be read before the move: {exc}"
            if not position.get("ok", True) or position.get("x") is None:
                return [], False, "the pointer position could not be read before the move, so it cannot be restored"
            return [{"op": "restore_pointer", "x": position.get("x"), "y": position.get("y")}], True, ""
        if action == "focus_window":
            try:
                foreground = self.windows.foreground()
            except Exception as exc:  # noqa: BLE001
                return [], False, f"the foreground window could not be read before the focus change: {exc}"
            if not foreground.get("ok") or not str(foreground.get("title") or "").strip():
                return [], False, "the foreground window could not be read before the focus change, so it cannot be restored"
            return (
                [
                    {
                        "op": "restore_focus",
                        "title": str(foreground.get("title")),
                        "hwnd": foreground.get("hwnd"),
                        "pid": foreground.get("pid"),
                    }
                ],
                True,
                "",
            )
        if action == "open_application":
            name = str(args.get("name") or "")
            preexisting: bool | None = None
            try:
                listed = self.windows.list_windows()
                if listed.get("ok"):
                    needle = name.lower()
                    preexisting = any(needle in str(title).lower() for title in listed.get("windows") or [])
            except Exception:  # noqa: BLE001
                preexisting = None
            if preexisting is None:
                return (
                    [{"op": "close_app", "name": name, "preexisting": None}],
                    False,
                    "whether an application of that name was already open could not be read, so closing it is not a "
                    "provable undo of this launch",
                )
            if preexisting:
                return (
                    [{"op": "close_app", "name": name, "preexisting": True}],
                    False,
                    f"{name} was already running before this launch, so closing it would close work this action did not start",
                )
            return [{"op": "close_app", "name": name, "preexisting": False}], True, ""
        return [], False, "pointer and keyboard actions cannot be replayed backwards"

    def _journal_begin(self, action: str, args: dict[str, Any], *, gate: dict[str, Any] | None = None) -> Any | None:
        journal = self._journal()
        if journal is None:
            return None
        try:
            from ..undo import begin_computer_action

            steps, reversible, reason = self._inverse(action, args)
            acknowledgment = (gate or {}).get("acknowledged")
            entry = begin_computer_action(
                journal,
                action,
                _redact_args(action, args),
                steps=steps,
                reversible=reversible,
                reason=reason,
                acknowledgement=acknowledgment,
            )
            if acknowledgment:
                try:
                    from ..acknowledgement import get_acknowledgements

                    get_acknowledgements().link(str(acknowledgment.get("id") or ""), entry.id)
                except Exception:  # noqa: BLE001 - the journal entry is the record of record
                    pass
            return entry
        except Exception:  # noqa: BLE001
            return None

    def _journal_finish(self, entry: Any | None, *, ok: bool, note: str = "", action: str = "") -> None:
        journal = self._journal() if entry is not None else None
        if entry is None or journal is None:
            return
        try:
            steps = entry.steps
            if action == "move_mouse" and steps:
                try:
                    position = self.mouse.position()
                except Exception:  # noqa: BLE001
                    position = {}
                if position.get("ok", True) and position.get("x") is not None:
                    steps[0]["after_x"] = position.get("x")
                    steps[0]["after_y"] = position.get("y")
            journal.finalize(entry, ok=ok, note=note, steps=steps if action else None)
        except Exception:  # noqa: BLE001
            pass

    def _journal_abort(self, action: str, args: dict[str, Any], reason: str, *, gate: dict[str, Any] | None = None) -> Any | None:
        entry = self._journal_begin(action, args, gate=gate)
        journal = self._journal() if entry is not None else None
        if entry is None or journal is None:
            return None
        if gate and gate.get("acknowledgement_required"):
            try:
                entry.meta["acknowledgement_required"] = dict(gate.get("acknowledgement") or {})
                journal._write(entry)
            except Exception:  # noqa: BLE001
                pass
        return self._journal_abort_existing(entry, reason)

    def _journal_abort_existing(self, entry: Any | None, reason: str) -> Any | None:
        journal = self._journal() if entry is not None else None
        if entry is None or journal is None:
            return None
        try:
            journal.abort(entry, reason)
        except Exception:  # noqa: BLE001
            pass
        return entry

    # -- mouse ----------------------------------------------------------
    def move_mouse(self, x: float, y: float) -> dict[str, Any]:
        return self._perform("move_mouse", f"Move mouse to ({x}, {y})", {"x": x, "y": y}, lambda: self.mouse.move(x, y))

    def click(self, x: float, y: float, button: str = "left") -> dict[str, Any]:
        return self._perform(
            "click", f"Click ({x}, {y})", {"x": x, "y": y, "button": button}, lambda: self.mouse.click(x, y, button=button)
        )

    def double_click(self, x: float, y: float) -> dict[str, Any]:
        return self._perform(
            "double_click", f"Double-click ({x}, {y})", {"x": x, "y": y}, lambda: self.mouse.click(x, y, clicks=2)
        )

    def right_click(self, x: float, y: float) -> dict[str, Any]:
        return self._perform(
            "right_click", f"Right-click ({x}, {y})", {"x": x, "y": y}, lambda: self.mouse.click(x, y, button="right")
        )

    def scroll(self, amount: float, x: float | None = None, y: float | None = None) -> dict[str, Any]:
        return self._perform(
            "scroll", f"Scroll {amount}", {"amount": amount, "x": x, "y": y}, lambda: self.mouse.scroll(amount, x=x, y=y)
        )

    # -- keyboard -------------------------------------------------------
    def type_text(
        self, text: str, interval: float = 0.0, expect: str | None = None, expect_pid: int | None = None
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"text": text, "interval": interval}
        if expect:
            args["expect"] = expect
        if expect_pid is not None:
            args["expect_pid"] = int(expect_pid)
        return self._perform(
            "type_text",
            f"Type text ({len(text)} chars)",
            args,
            lambda: self.keyboard.type_text(text, interval=interval),
            focus=(self.expected_window or {}).get("name") if expect is None else expect,
            focus_pid=expect_pid,
            require_focus=True,
        )

    def press_key(self, key: str, expect: str | None = None, expect_pid: int | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"key": key}
        if expect:
            args["expect"] = expect
        if expect_pid is not None:
            args["expect_pid"] = int(expect_pid)
        return self._perform(
            "press_key",
            f"Press key {key}",
            args,
            lambda: self.keyboard.press(key),
            focus=(self.expected_window or {}).get("name") if expect is None else expect,
            focus_pid=expect_pid,
            require_focus=True,
        )

    def hotkey(self, *keys: str, expect: str | None = None, expect_pid: int | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"keys": list(keys)}
        if expect:
            args["expect"] = expect
        if expect_pid is not None:
            args["expect_pid"] = int(expect_pid)
        return self._perform(
            "hotkey",
            f"Hotkey {'+'.join(keys)}",
            args,
            lambda: self.keyboard.hotkey(*keys),
            focus=(self.expected_window or {}).get("name") if expect is None else expect,
            focus_pid=expect_pid,
            require_focus=True,
        )

    # -- windows / applications -----------------------------------------
    def open_application(self, name: str, path: str | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"name": name}
        if path:
            args["path"] = path

        def _open() -> dict[str, Any]:
            result = self.windows.open_application(name, path)
            if result.get("ok"):
                self.expected_window = {"name": os.path.basename(path) if path else name, "pid": None}
                # A launched window needs time to appear before the state
                # machine captures its AFTER frame. Without this settle wait
                # the pixel-diff verification saw diff ~0.0003-0.0037
                # (threshold 0.02) and hard-failed launches that had actually
                # worked — a dozen identical "Untitled - Notepad" windows
                # accumulated. Poll the window LIST (not just foreground: a
                # just-launched window is visible long before Windows grants
                # it focus, and this machine's foreground never became the
                # new window — the poll timed out every attempt and each
                # retry launched yet another copy). Return as soon as a
                # matching window exists, remember its pid/title so the next
                # type_text focus-evidence check passes, cap at 5s, and
                # never block a dry-run backend.
                if getattr(self.windows, "name", "") != "dry_run":
                    want = str(self.expected_window.get("name", name)).lower()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        try:
                            listed = self.windows.list_windows()
                        except Exception:  # noqa: BLE001
                            listed = {}
                        titles = listed.get("windows") or []
                        match = next((t for t in titles if want in str(t).lower()), None)
                        if match:
                            self.expected_window["title"] = match
                            try:
                                fg = self.windows.foreground()
                            except Exception:  # noqa: BLE001
                                fg = {}
                            if fg.get("ok") and str(fg.get("title") or "").lower() == str(match).lower():
                                self.expected_window["pid"] = fg.get("pid")
                            break
                        time.sleep(0.15)
            return result

        return self._perform("open_application", f"Open application {name}", args, _open)

    def close_application(self, name: str) -> dict[str, Any]:
        return self._perform(
            "close_application", f"Close application {name}", {"name": name}, lambda: self.windows.close_application(name)
        )

    def focus_window(self, name: str) -> dict[str, Any]:
        def _focus() -> dict[str, Any]:
            result = self.windows.focus_window(name)
            if not result.get("ok"):
                return result
            if getattr(self.windows, "name", "") == "dry_run":
                self.expected_window = {"name": name, "pid": None}
                return result
            deadline = time.monotonic() + 2.0
            foreground: dict[str, Any] = {}
            while True:
                try:
                    foreground = self.windows.foreground()
                except Exception as exc:  # noqa: BLE001
                    foreground = {"ok": False, "error": str(exc)}
                if foreground.get("ok") and name.lower() in str(foreground.get("title") or "").lower():
                    self.expected_window = {
                        "name": name,
                        "title": foreground.get("title"),
                        "pid": foreground.get("pid"),
                        "hwnd": foreground.get("hwnd"),
                    }
                    return {**result, "foreground": foreground}
                if time.monotonic() >= deadline:
                    return {
                        **result,
                        "ok": False,
                        "error": (
                            f"focus_window did not bring '{name}' to the foreground "
                            f"(foreground is '{foreground.get('title')}', pid {foreground.get('pid')})"
                        ),
                        "foreground": foreground,
                    }
                time.sleep(0.2)

        return self._perform("focus_window", f"Focus window {name}", {"name": name}, _focus)

    # -- vision-driven --------------------------------------------------
    def _uia_find(self, target: str) -> dict[str, Any] | None:
        """Freefall elements pattern: match against UIA trees first.

        Order: the controller's declared window (if any), then a search
        across visible windows (foreground first) — a "click the Edit menu"
        task must find Notepad's Edit even while the chat app holds focus.
        The winning table is kept so ``click_target`` can re-check and
        invoke the element itself. None when UIA is unavailable or the
        target is in no visible window — the vision grounder then tries.
        """
        # A dry-run controller sends nothing to the real desktop, so it must
        # not read (let alone invoke) real accessibility trees either: tests
        # and dry-run audits saw elements from whatever windows happened to be
        # open on the host and reported UIA coordinates for a fake click.
        if any(getattr(backend, "name", "") == "dry_run" for backend in (self.mouse, self.keyboard, self.windows)):
            return None
        try:
            from . import uia_elements

            if not uia_elements.available():
                return None
            table = None
            el = None
            expected = self.expected_window or {}
            if expected.get("hwnd"):
                candidate = uia_elements.build_table(int(expected["hwnd"]))
                hits = uia_elements.find_candidates(candidate, target)
                if hits:
                    table, el = candidate, hits[0]
            if el is None:
                found = uia_elements.search_windows(target)
                if found is not None:
                    table, el = found
            if el is None or table is None:
                return None
            self._uia_table = table
            return {
                "found": True,
                "x": float(el.cx),
                "y": float(el.cy),
                "confidence": 0.9,
                "source": "uia",
                "element": el.to_dict(),
                "window_title": table.window_title,
                "description": f"UIA element #{el.n}: {el.describe()}",
            }
        except Exception:  # noqa: BLE001 - UIA is a fast path; vision stays the fallback
            return None

    def find_on_screen(self, target: str) -> dict[str, Any]:
        """Locate a described UI target and return its screen coordinates.

        UIA (accessibility tree) first — exact, no vision model needed —
        then the vision grounder. A target in neither is reported honestly.
        """
        args = {"target": target}
        gate = self._gate("find_on_screen", args)
        if not gate.get("allowed"):
            return self._record("find_on_screen", f"Find '{target}'", args, gate, error=gate.get("reason"))
        detection = self._uia_find(target)
        if detection is not None and detection.get("found"):
            detection["action"] = "find_on_screen"
            detection["ts"] = _now()
            detection["risk"] = gate.get("risk")
            detection["decision"] = gate.get("decision")
            detection["ok"] = True
            self.history.append(detection)
            return detection
        if self.frame_provider is None:
            return self._record(
                "find_on_screen", f"Find '{target}'", args, gate, error="no frame provider configured for the controller"
            )
        frame = self.frame_provider()
        if frame is None:
            return self._record("find_on_screen", f"Find '{target}'", args, gate, error="could not capture a screen frame")
        detection = self.target_detector.find_on_screen(frame, target)
        detection["action"] = "find_on_screen"
        detection["ts"] = _now()
        detection["risk"] = gate.get("risk")
        detection["decision"] = gate.get("decision")
        detection["ok"] = bool(detection.get("found"))
        self.history.append(detection)
        return detection

    def click_target(self, target: str) -> dict[str, Any]:
        """Locate ``target`` (UIA first, then vision) and click it.

        Freefall rule: a UIA element is re-read immediately before the
        click; if it moved, was renamed or vanished, the click is refused
        as stale instead of landing on whatever is under the old point.
        """
        detection = self.find_on_screen(target)
        element = detection.get("element") if isinstance(detection.get("element"), dict) else None
        invoked = None
        if detection.get("source") == "uia" and element and self._uia_table is not None:
            try:
                from . import uia_elements

                table = self._uia_table
                fresh = uia_elements.build_table_from_handle(table.window_title, table.hwnd)
                check = uia_elements.recheck_table(table, fresh, int(element["n"]))
            except Exception as exc:  # noqa: BLE001
                check = {"ok": False, "stale": True, "reason": f"UIA recheck failed: {exc}"}
            if not check.get("ok"):
                return {
                    **detection,
                    "action": "click_target",
                    "ok": False,
                    "stale_target": True,
                    "error": f"stale target: {check.get('reason')}",
                }
            # Freefall rule: act on the element itself, not stale pixels.
            # Invoking a control in someone else's window is the same
            # irreversible act as clicking it, so it goes through the same
            # gate, named acknowledgement and undo journal as a pixel click
            # instead of bypassing them.
            args = {"target": target}
            gate = self._gate("click_target", args)
            if not gate.get("allowed"):
                entry = self._journal_abort("click_target", args, str(gate.get("reason") or "denied"), gate=gate)
                record = self._record(
                    "click_target", f"Click UI target '{target}'", args, gate, error=gate.get("reason")
                )
                if entry is not None:
                    record["undo_id"] = entry.id
                    record["journal"] = "aborted"
                return record
            entry = self._journal_begin("click_target", args, gate=gate)
            # Give the presence seam the located point too, so ROVER's own
            # cursor visibly travels to the control before it is invoked.
            sight_args = dict(args)
            try:
                sight_args["x"] = float(element.get("cx", detection.get("x")))
                sight_args["y"] = float(element.get("cy", detection.get("y")))
            except (TypeError, ValueError):
                sight_args.pop("x", None)
                sight_args.pop("y", None)
            _presence_announce("click_target", sight_args)
            try:
                invoked = uia_elements.invoke_element(table, int(element["n"]))
            except Exception as exc:  # noqa: BLE001
                invoked = {"ok": False, "error": str(exc)}
            if invoked and invoked.get("ok"):
                _presence_result("click_target", invoked)
                self._journal_finish(entry, ok=True, action="click_target")
                record = self._record(
                    "click_target",
                    f"Click UI target '{target}'",
                    args,
                    gate,
                    backend_result={"ok": True, "backend": "uiautomation", "dry_run": False},
                )
                record.update(
                    {
                        "target": target,
                        "located_x": float(element.get("cx", detection["x"])),
                        "located_y": float(element.get("cy", detection["y"])),
                        "confidence": detection.get("confidence", 0.0),
                        "source": "uia",
                        "invoked": True,
                        "element": element,
                    }
                )
                if entry is not None:
                    record["undo_id"] = entry.id
                return record
            # Invoke pattern unavailable: click the rechecked centre with the
            # pointer under the same gate and journal entry (no second
            # acknowledgement demanded for the same target).
            live = check.get("live") or {}
            x = float(live.get("cx", detection["x"]))
            y = float(live.get("cy", detection["y"]))
            try:
                result = self.mouse.click(x, y)
            except Exception as exc:  # noqa: BLE001
                self._journal_finish(entry, ok=False, note=str(exc), action="click_target")
                return self._record(
                    "click_target", f"Click UI target '{target}'", args, gate, error=str(exc)
                )
            if result.get("dry_run"):
                result.setdefault("ok", True)
                self._journal_abort_existing(entry, "dry run: no desktop input was sent and nothing changed")
            else:
                self._journal_finish(entry, ok=bool(result.get("ok")), action="click_target")
            result["backend"] = self.mouse.name
            _presence_result("click_target", result)
            record = self._record("click_target", f"Click UI target '{target}'", args, gate, backend_result=result)
            if result.get("dry_run"):
                record["journal"] = "dry_run"
            if entry is not None:
                record["undo_id"] = entry.id
            record.update(
                {
                    "target": target,
                    "located_x": x,
                    "located_y": y,
                    "confidence": detection.get("confidence", 0.0),
                    "source": "uia",
                    "element": element,
                }
            )
            return record
        elif not detection.get("found"):
            return {
                **detection,
                "action": "click_target",
                "ok": False,
                "error": detection.get("description") or f"target not found: {target}",
            }
        else:
            x, y = detection["x"], detection["y"]
        click = self.click(x, y)
        return {
            **click,
            "action": "click_target",
            "target": target,
            "located_x": x,
            "located_y": y,
            "confidence": detection.get("confidence", 0.0),
            "source": detection.get("source", "vision"),
            "element": element,
        }

    # -- honest capability --------------------------------------------------
    def backend_capability(self) -> dict[str, Any]:
        """Report whether REAL control is available vs dry-run-only, with a reason.

        ``available`` is True only when a real (non-dry-run) backend is present for
        every controller class (mouse/keyboard/window). A dry-run backend chosen as
        a *fallback* (real control unavailable) makes ``available`` False and carries
        the exact reason, so the autonomy layer surfaces
        ``computer_control_unavailable`` instead of silently pretending it acted.
        Explicit dry-run (offline tests / audit) is reported as ``dry_run=True``.
        """
        backends = {}
        for name, backend in (("mouse", self.mouse), ("keyboard", self.keyboard), ("window", self.windows)):
            try:
                avail = backend.available() or {}
            except Exception:  # noqa: BLE001
                avail = {"available": False, "error": "backend probe failed"}
            backends[name] = {
                "backend": type(backend).__name__,
                "available": bool(avail.get("available")),
                "real": getattr(backend, "name", "") != "dry_run",
                "dry_run": getattr(backend, "name", "") == "dry_run",
                "fallback_reason": avail.get("fallback_reason") or avail.get("error") or None,
            }
        real = all(b["real"] for b in backends.values())
        fallback_reasons = [b["fallback_reason"] for b in backends.values() if b["fallback_reason"]]
        reasons = list(dict.fromkeys(fallback_reasons))
        try:
            from .input_guard import guard_state

            guard = guard_state()
        except Exception:  # noqa: BLE001
            guard = {}
        return {
            "available": real,
            "dry_run_only": not real,
            "reason": "" if real else (reasons[0] if reasons else "real computer control unavailable"),
            "backends": backends,
            "input_guard": guard,
        }


def detect_computer_capability(controller: ComputerActionController | None = None) -> dict[str, Any]:
    """Truthful top-level computer-control capability probe.

    With no controller passed, it builds a real default (which falls back to dry-run
    when pyautogui/pygetwindow is missing) and reports the real state. Never claims
    availability it cannot prove.
    """
    ctl = controller or ComputerActionController()
    return ctl.backend_capability()
