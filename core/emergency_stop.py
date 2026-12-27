"""Global emergency-stop state for Red Line 1.

This is the small central brake that other subsystems can consult before doing
risky work. It is deliberately dependency-free and persists outside the repo in
Rover workspace runtime state.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class EmergencyStopState:
    active: bool = False
    reason: str = ""
    set_by: str = "user"
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EmergencyStop:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def state(self) -> EmergencyStopState:
        if not self.path.exists():
            return EmergencyStopState(updated_at="")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return EmergencyStopState(
                active=bool(data.get("active", False)),
                reason=str(data.get("reason") or ""),
                set_by=str(data.get("set_by") or "user"),
                updated_at=str(data.get("updated_at") or ""),
            )
        except Exception:
            # Fail safe: unreadable stop-state means treat the brake as active.
            return EmergencyStopState(active=True, reason="emergency stop state unreadable", set_by="system", updated_at=_now())

    def active(self) -> bool:
        return self.state().active

    def activate(self, reason: str = "", *, set_by: str = "user") -> dict[str, Any]:
        state = EmergencyStopState(
            active=True, reason=reason or "manual emergency stop", set_by=set_by or "user", updated_at=_now()
        )
        self._write(state)
        self._publish("emergency.stop.activated", state)
        return {"success": True, "state": state.to_dict()}

    def clear(self, reason: str = "", *, set_by: str = "user") -> dict[str, Any]:
        state = EmergencyStopState(active=False, reason=reason or "manual resume", set_by=set_by or "user", updated_at=_now())
        self._write(state)
        self._publish("emergency.stop.cleared", state)
        return {"success": True, "state": state.to_dict()}

    def _write(self, state: EmergencyStopState) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(state.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def _publish(self, command: str, state: EmergencyStopState) -> None:
        try:
            from .contracts import Actor, CommandSource, CommandStatus, EventEnvelope, EventType
            from .events import get_bus

            get_bus().publish(
                EventEnvelope(
                    actor=Actor.SYSTEM.value,
                    source=CommandSource.INTERNAL.value,
                    type=EventType.STATE_CHANGED.value,
                    command=command,
                    target="emergency_stop",
                    args_redacted=state.to_dict(),
                    status=CommandStatus.SUCCEEDED.value,
                )
            )
        except Exception:
            pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_emergency_stop: EmergencyStop | None = None


def get_emergency_stop(path: Path | None = None) -> EmergencyStop:
    global _emergency_stop
    if path is not None:
        return EmergencyStop(path)
    if _emergency_stop is None:
        from .workspace import workspace

        _emergency_stop = EmergencyStop(workspace.dirs["root"] / "emergency_stop.json")
    return _emergency_stop


def emergency_stop_block_reason() -> str:
    """Return a refusal sentence while the global brake is active, else "".

    Subsystems that can start work outside the permission gate (the built-in
    browser, the web gateway) call this directly. Fails closed: an unreadable
    or broken stop state is treated as an active stop.
    """
    try:
        state = get_emergency_stop().state()
    except Exception as exc:  # noqa: BLE001 - fail closed when state is unavailable
        return f"emergency stop check failed closed: {type(exc).__name__}: {exc}"
    if not state.active:
        return ""
    reason = str(state.reason or "").strip() or "manual emergency stop"
    return f"emergency stop active: {reason}"


__all__ = ["EmergencyStop", "EmergencyStopState", "emergency_stop_block_reason", "get_emergency_stop"]
