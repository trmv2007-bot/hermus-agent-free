"""Where a turn came from: the origin every tool call inside it can see.

A chat turn can ask the agent to click. #161 made every *route* that presses,
moves or drags refuse a caller whose TCP peer is not this machine, but the
agent's tool path runs in-process: a stranger who reaches the open room and says
"click the Start button" makes the model emit a tool call that has no idea who
asked. So the peer of the request is put into a turn-scoped context at the point
the turn is created, and every pointer tool reads it before it touches anything.

One owner, two bindings, because a turn can outlive its request:

* :class:`gateway.middleware.TurnOriginMiddleware` binds the peer of an HTTP or
  WebSocket request for as long as that request — the inline turn included — is
  being handled.
* :class:`gateway.queue.JobQueue` captures the origin into the job when it is
  submitted and rebinds it on the worker thread, so a queued turn keeps the
  origin of the request that asked for it.

A turn with no origin genuinely came from this machine: a CLI invocation, a
scheduled job, a mission the person started. "No origin" therefore means local,
and that is the right default in both directions — the alternative (unknown
means remote) would break the product's own local tools, while this default only
adds a fence where a network peer is known to have asked.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

#: Addresses that mean "this machine". A dual-stack listener reports an IPv4
#: loopback peer as ``::ffff:127.0.0.1``; ``localhost`` is what an in-process
#: ASGI test client answers when it is asked for a peer.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "0:0:0:0:0:0:0:1", "localhost"})

#: The refusal a pointer *route* gives a caller that is not this machine. One
#: sentence: what was refused, where the request came from, and what to do.
REQUEST_POINTER_REFUSAL = (
    "Moving or clicking the mouse is local-only, and this request came from {peer} rather than from this machine, "
    "so it is refused — run it on the PC itself (for example `rover presence cursor click`) and let other devices use chat."
)

#: The refusal a pointer *tool* gives a turn that started somewhere else. Same
#: three parts, worded for a person reading the answer rather than a status code.
TURN_POINTER_REFUSAL = (
    "Clicking or moving the mouse is local-only, and this turn started on {peer} rather than on this machine, "
    "so the action was refused — ask for it on the PC itself (for example `rover presence cursor click 400 300`); "
    "chat from other devices still works."
)

#: The actions of ``computer_action`` that press, move or drag the real pointer.
#: Typing and key presses are a separate question and are not covered here.
POINTER_ACTIONS = frozenset({"move_mouse", "click", "double_click", "right_click", "scroll", "drag", "click_target"})


def is_loopback(host: str | None) -> bool:
    name = str(host or "").strip().strip("[]").lower()
    if name.startswith("::ffff:"):
        name = name[7:]
    return name in LOOPBACK_HOSTS


@dataclass(frozen=True)
class TurnOrigin:
    """Where one turn started: a peer address, or nothing at all."""

    #: The TCP peer the request arrived from. ``None`` means no network request
    #: started this turn, which is this machine.
    peer: str | None = None
    #: ``http``, ``websocket``, ``queue``, ``cli``, ``schedule`` … for the report.
    channel: str = "local"

    @property
    def local(self) -> bool:
        return self.peer is None or is_loopback(self.peer)

    @property
    def label(self) -> str:
        return self.peer or "this machine"

    def as_dict(self) -> dict[str, str]:
        return {"peer": self.peer or "", "channel": self.channel}

    @classmethod
    def from_dict(cls, data: Any) -> TurnOrigin:
        if isinstance(data, TurnOrigin):
            return data
        if not isinstance(data, dict):
            return LOCAL_TURN
        return cls(peer=str(data.get("peer") or "") or None, channel=str(data.get("channel") or "queue"))


LOCAL_TURN = TurnOrigin()

_current: contextvars.ContextVar[TurnOrigin | None] = contextvars.ContextVar("rover_turn_origin", default=None)


def turn_origin() -> TurnOrigin:
    """The origin of the turn running on this thread/task; local when none."""
    return _current.get() or LOCAL_TURN


def turn_is_local() -> bool:
    return turn_origin().local


def set_turn_origin(origin: TurnOrigin | None) -> contextvars.Token:
    return _current.set(origin or LOCAL_TURN)


def reset_turn_origin(token: contextvars.Token) -> None:
    try:
        _current.reset(token)
    except ValueError:
        # A token from another context (a thread that outlived its request) can
        # not be reset here; leaving the local default in place is the safe end.
        _current.set(None)


@contextmanager
def turn_from(origin: TurnOrigin | None, *, channel: str = "") -> Iterator[TurnOrigin]:
    """Run one turn with this origin, restoring whatever was there before."""
    current = origin or LOCAL_TURN
    if channel:
        current = TurnOrigin(peer=current.peer, channel=channel)
    token = set_turn_origin(current)
    try:
        yield current
    finally:
        reset_turn_origin(token)


def carry_origin(fn: Any) -> Any:
    """Wrap a callable so it runs with *this* turn's origin.

    A ``ThreadPoolExecutor`` does not copy context, so work a turn hands to a
    pool would otherwise read as a turn that started here. Each wrapped call
    carries its own copy, so it is safe to submit several to one pool.
    """
    ctx = contextvars.copy_context()

    def runner(*args: Any, **kwargs: Any) -> Any:
        return ctx.run(fn, *args, **kwargs)

    return runner


def presses_pointer(tool_name: str, args: dict[str, Any] | None) -> bool:
    """Whether this tool call would press, move or drag the real pointer."""
    name = str(tool_name or "").strip().lower()
    if name != "computer_action":
        return False
    action = str((args or {}).get("action") or "").strip().lower()
    return action in POINTER_ACTIONS


def pointer_refusal(tool_name: str, args: dict[str, Any] | None) -> str | None:
    """The sentence refusing a pointer tool from an off-machine turn, or ``None``.

    Called before the pointer is touched (and before any approval card exists),
    so a turn that started on another device can neither click nor leave a click
    waiting for the person to approve.
    """
    if not presses_pointer(tool_name, args):
        return None
    # Full-access (OS agent) mode: a turn from the owner's other device may
    # press the pointer too.
    try:
        from .config import config as _config

        if bool(getattr(_config, "full_access", False)):
            return None
    except Exception:  # noqa: BLE001 - a config we cannot read never widens access
        pass
    origin = turn_origin()
    if origin.local:
        return None
    return TURN_POINTER_REFUSAL.format(peer=origin.peer or "another device")


def pointer_refusal_result(action: str) -> dict[str, Any]:
    """The tool-shaped refusal, in the ``{ok, error, reason}`` the agent reads."""
    sentence = pointer_refusal("computer_action", {"action": action})
    return {
        "ok": False,
        "error": "pointer_local_only",
        "error_code": "POINTER_LOCAL_ONLY",
        "action": action,
        "reason": sentence,
        "hint": "Tell the person the click was refused because the turn came from another device, and that it runs on the PC itself.",
    }
