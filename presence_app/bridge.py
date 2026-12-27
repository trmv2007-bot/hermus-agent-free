"""The presence bridge: one thread-safe state store the whole app reads from.

Writers (the computer-use controller, the HTTP API, the CLI demo) mutate state;
readers (the SSE/WebSocket stream, the shell's renderer) read snapshots. Three
rules make it safe to call from anywhere in ROVER:

* **Every mutation is total.** It validates, clamps, expires and returns a new
  snapshot — it never raises out to a caller, so a bad payload cannot break an
  agent run or the gateway.
* **Nothing blocks.** There is no network hop between the controller and this
  object, and subscribers poll a version counter instead of being pushed to, so
  a caller on the agent's worker thread can never be slowed by a slow reader.
* **Time is injectable.** ``clock`` defaults to wall time; tests pass a fake so
  TTL expiry is deterministic rather than sleep-dependent.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any

from .cursor import travel
from .geometry import (
    MAX_LABEL_CHARS,
    MAX_SAY_CHARS,
    MAX_SAY_TITLE_CHARS,
    PresencePayloadError,
    normalize_space,
    parse_displays,
    parse_rect,
    virtual_bounds,
)
from .states import STATES, normalize_state, resolve_transition, transition_duration_ms

DEFAULT_POINT_TTL_MS = 4_200
#: A point made while a turn is running stays until that turn ends. The answer
#: is the thing the person is waiting for; an arrow that left before it is a
#: point that never meant anything.
TURN_POINT_TTL_MS = 600_000
DEFAULT_SAY_TTL_MS = 4_500
#: Reading time: below ~55 characters a subtitle keeps the old fixed hold, past
#: that it lingers ~60 ms per character so a two-line sentence can be read.
SAY_MS_PER_CHAR = 60
SAY_TTL_BASE_MS = 1_200
DEFAULT_STATE_TTL_MS = 0  # 0 = the state stands until something replaces it
MIN_TTL_MS = 300
MAX_TTL_MS = 60_000

#: Look preferences the renderer applies live: character size, page opacity,
#: captions on/off. Validated here so a bad value can never reach the canvas.
PREFS_SCALE_MIN = 0.6
PREFS_SCALE_MAX = 1.6
PREFS_OPACITY_MIN = 0.3
PREFS_OPACITY_MAX = 1.0
DEFAULT_PREFS: dict[str, Any] = {"scale": 1.0, "opacity": 1.0, "captions": True}
#: A state set with a TTL decays back to this one (``error`` reads, then clears).
DECAY_STATE = "idle"
#: Kept for the control room and for tests; the stream only needs the latest.
HISTORY = 24


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def say_ttl_ms(text: str) -> int:
    """How long a subtitle without an explicit TTL stays up, scaled to its length."""
    length = len(text or "")
    wanted = max(DEFAULT_SAY_TTL_MS, SAY_TTL_BASE_MS + SAY_MS_PER_CHAR * length)
    return max(MIN_TTL_MS, min(MAX_TTL_MS, int(wanted)))


def _pref_number(value: Any, field: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or value is None:
        raise PresencePayloadError(f"{field} must be a number")
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except (TypeError, ValueError) as exc:
            raise PresencePayloadError(f"{field} must be a number") from exc
    if not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        raise PresencePayloadError(f"{field} must be a finite number")
    return round(max(lo, min(hi, float(value))), 2)


def parse_prefs(payload: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge a look preference payload over the current one; never raises anything else."""
    current = dict(DEFAULT_PREFS)
    if base:
        current.update({k: base[k] for k in DEFAULT_PREFS if k in base})
    if not isinstance(payload, dict):
        raise PresencePayloadError("prefs must be an object")
    out = dict(current)
    if "scale" in payload:
        out["scale"] = _pref_number(payload["scale"], "scale", PREFS_SCALE_MIN, PREFS_SCALE_MAX)
    if "opacity" in payload:
        out["opacity"] = _pref_number(payload["opacity"], "opacity", PREFS_OPACITY_MIN, PREFS_OPACITY_MAX)
    if "captions" in payload:
        captions = payload["captions"]
        if isinstance(captions, str):
            lowered = captions.strip().lower()
            if lowered in ("on", "true", "yes", "1"):
                captions = True
            elif lowered in ("off", "false", "no", "0"):
                captions = False
        if not isinstance(captions, bool):
            raise PresencePayloadError("captions must be true or false")
        out["captions"] = captions
    return out


def _cursor_point(value: Any, field_name: str) -> tuple[float, float]:
    """One ``[x, y]`` of the cursor payload, validated like every other rect."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise PresencePayloadError(f"cursor {field_name} must be [x, y]")
    try:
        x, y = float(value[0]), float(value[1])
    except (TypeError, ValueError) as exc:
        raise PresencePayloadError(f"cursor {field_name} must be numbers") from exc
    if x != x or y != y or abs(x) > 1e6 or abs(y) > 1e6:
        raise PresencePayloadError(f"cursor {field_name} is not a finite point")
    return (x, y)


class PresenceBridge:
    """Thread-safe floating-presence state with TTLs and versioned snapshots."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._state = "idle"
        self._state_since = self._clock()
        self._state_ttl_ms = 0
        self._rationale = ""
        # Hidden until something real reveals it: watching the PC, a computer
        # interaction, or a finished-task bubble. Plain chat never shows it.
        self._visible = False
        self._point: dict[str, Any] | None = None
        self._turn_depth = 0
        self._cursor: dict[str, Any] | None = None
        self._say: dict[str, Any] | None = None
        self._prefs: dict[str, Any] = dict(DEFAULT_PREFS)
        self._input_idle_ms: int | None = None
        self._displays: list[dict[str, Any]] = []
        self._canvas: dict[str, float] = {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}
        self._history: deque[dict[str, Any]] = deque(maxlen=HISTORY)
        self._version = 0
        self._clients = 0

    # ------------------------------------------------------------- lifecycle
    def _touch(self) -> None:
        self._version += 1

    def _record(self, state: str, reason: str) -> None:
        self._history.append({"state": state, "at": round(self._clock(), 3), "reason": reason})

    def _expire(self, now: float) -> bool:
        """Drop expired point/say/state in place. Returns True if anything changed."""
        changed = False
        if self._point and now >= float(self._point.get("expires_at", 0)):
            self._point = None
            changed = True
        if self._say and now >= float(self._say.get("expires_at", 0)):
            self._say = None
            changed = True
        if self._cursor and now >= float(self._cursor.get("expires_at", 0)):
            self._cursor = None
            changed = True
        if self._state_ttl_ms and self._state != DECAY_STATE and now - self._state_since >= self._state_ttl_ms / 1000.0:
            self._state = DECAY_STATE
            self._state_ttl_ms = 0
            self._state_since = now
            self._rationale = "ttl expired"
            self._record(self._state, "ttl")
            changed = True
        return changed

    # ------------------------------------------------------------------ reads
    def snapshot(self) -> dict[str, Any]:
        """Current state as a JSON-safe dict; expires stale pieces first."""
        with self._lock:
            if self._expire(self._clock()):
                self._touch()
            now = self._clock()
            return {
                "ok": True,
                "version": self._version,
                "state": self._state,
                "previous": self._history[-2]["state"] if len(self._history) > 1 else None,
                "transition_ms": transition_duration_ms(
                    self._history[-2]["state"] if len(self._history) > 1 else self._state, self._state
                ),
                "state_age_ms": int((now - self._state_since) * 1000),
                "state_ttl_ms": self._state_ttl_ms,
                "rationale": self._rationale,
                "visible": self._visible,
                "turn_active": self._turn_depth > 0,
                "point": dict(self._point) if self._point else None,
                "cursor": dict(self._cursor) if self._cursor else None,
                "say": dict(self._say) if self._say else None,
                "prefs": dict(self._prefs),
                "input_idle_ms": self._input_idle_ms,
                "displays": [dict(d) for d in self._displays],
                "canvas": dict(self._canvas),
                "clients": self._clients,
                "states": list(STATES),
                "history": list(self._history)[-8:],
            }

    def version(self) -> int:
        with self._lock:
            if self._expire(self._clock()):
                self._touch()
            return self._version

    @property
    def visible(self) -> bool:
        with self._lock:
            return self._visible

    # -------------------------------------------------------------- mutations
    def set_state(self, state: Any, ttl_ms: int | None = None, rationale: str = "", *, reveal: bool = True) -> dict[str, Any]:
        """Move the character to ``state``. Unknown names leave everything as-is."""
        with self._lock:
            try:
                target = normalize_state(state)
            except ValueError:
                return {**self.snapshot(), "ok": False, "error": f"unknown state {state!r}"}
            now = self._clock()
            dwell = (now - self._state_since) * 1000.0 if self._state != target else None
            painted, reason = resolve_transition(self._state, target, dwell)
            requested_ttl = int(ttl_ms or 0)
            ttl = 0 if requested_ttl <= 0 else max(MIN_TTL_MS, min(MAX_TTL_MS, requested_ttl))
            if painted == self._state and reason == "unchanged":
                # Same state: only a longer TTL or a new rationale is meaningful.
                # Those still move the version, otherwise an SSE reader never
                # hears that the reason changed (e.g. idle -> idle with a
                # different rationale) and the shell keeps the stale sentence.
                before = (self._state_ttl_ms, self._rationale, self._visible)
                self._state_ttl_ms = ttl or self._state_ttl_ms
                if rationale:
                    self._rationale = rationale[:200]
                if reveal:
                    self._visible = True
                if (self._state_ttl_ms, self._rationale, self._visible) != before:
                    self._touch()
                return self.snapshot()
            previous = self._state
            self._state = painted
            self._state_since = now
            self._state_ttl_ms = ttl
            self._rationale = (rationale or "")[:200]
            if reveal:
                self._visible = True
            self._record(painted, reason)
            if previous != painted:
                self._touch()
            return self.snapshot()

    # ------------------------------------------------------------- turn scope
    def begin_turn(self) -> None:
        """Mark a turn as running, so its action points outlive a short TTL."""
        with self._lock:
            self._turn_depth += 1
            self._touch()

    def end_turn(self) -> dict[str, Any]:
        """Close a turn and drop the point that was only alive for its duration."""
        with self._lock:
            self._turn_depth = max(0, self._turn_depth - 1)
            if self._turn_depth == 0 and self._point and self._point.get("turn"):
                self._point = None
            self._touch()
            return self.snapshot()

    def point(
        self,
        rect: Any,
        label: str = "",
        ttl_ms: int | None = None,
        *,
        space: str = "dip",
        source: str = "api",
    ) -> dict[str, Any]:
        """Point at a screen rect. Raises :class:`PresencePayloadError` on bad input."""
        parsed = parse_rect(rect)
        with self._lock:
            displays = list(self._displays)
            turn_hold = self._turn_depth > 0 and str(source or "api") == "computer"
        dip, mapped = normalize_space(parsed, space, displays)
        now = self._clock()
        ttl = max(MIN_TTL_MS, min(MAX_TTL_MS, int(ttl_ms or DEFAULT_POINT_TTL_MS)))
        if turn_hold:
            ttl = TURN_POINT_TTL_MS
        entry = {
            "id": uuid.uuid4().hex[:12],
            "x": round(dip["x"], 2),
            "y": round(dip["y"], 2),
            "w": round(dip["w"], 2),
            "h": round(dip["h"], 2),
            "label": str(label or "")[:MAX_LABEL_CHARS],
            "space": "dip",
            "mapped": bool(mapped),
            "source": str(source or "api")[:24],
            "turn": bool(turn_hold),
            "created_at": round(now, 3),
            "expires_at": round(now + ttl / 1000.0, 3),
            "ttl_ms": ttl,
        }
        with self._lock:
            self._point = entry
            self._visible = True
            if self._state not in ("acting", "error"):
                # Pointing is acting: the character's attention is on the target
                # while the arrow is out, so the mood and the arrow agree.
                self._state_since = now
                self._state = "acting"
                self._record("acting", "point")
            self._touch()
            return self.snapshot()

    def cursor(self, payload: Any) -> dict[str, Any]:
        """The character becomes the pointer: travel, come home, or stand down.

        One entry, replaced whole, exactly like ``point``: the renderer animates
        a leg locally (a 5 Hz frame cannot carry a 60 fps reach), so it needs the
        two endpoints and a duration, never a stream of positions.
        """
        if payload is None or (isinstance(payload, dict) and str(payload.get("mode") or "").lower() in ("off", "none", "")):
            with self._lock:
                self._cursor = None
                self._touch()
                return self.snapshot()
        if not isinstance(payload, dict):
            raise PresencePayloadError("cursor payload must be an object")
        mode = str(payload.get("mode") or "take").lower()
        if mode not in ("take", "home", "hold"):
            raise PresencePayloadError(f"unknown cursor mode {mode!r}")
        start = _cursor_point(payload.get("from"), "from")
        end = _cursor_point(payload.get("to"), "to")
        duration = payload.get("duration_ms", 420)
        radius = payload.get("radius", 16)
        try:
            duration_ms = max(80, min(2_000, int(float(duration))))
            radius_px = max(6.0, min(64.0, float(radius)))
        except (TypeError, ValueError) as exc:
            raise PresencePayloadError(f"bad cursor duration/radius: {exc}") from exc
        ttl = payload.get("ttl_ms", duration_ms + 400)
        try:
            ttl_ms = max(120, min(MAX_TTL_MS, int(float(ttl))))
        except (TypeError, ValueError) as exc:
            raise PresencePayloadError(f"bad cursor ttl: {exc}") from exc
        now = self._clock()
        arc = travel(start, end, duration_ms)
        entry = {
            "id": uuid.uuid4().hex[:12],
            "mode": mode,
            "from": [round(start[0], 2), round(start[1], 2)],
            "to": [round(end[0], 2), round(end[1], 2)],
            "c1": [round(arc.c1[0], 2), round(arc.c1[1], 2)],
            "c2": [round(arc.c2[0], 2), round(arc.c2[1], 2)],
            "duration_ms": duration_ms,
            "radius": round(radius_px, 2),
            "easing": "inout-cubic",
            "label": str(payload.get("label") or "")[:MAX_LABEL_CHARS],
            "started_at": round(now, 3),
            "expires_at": round(now + ttl_ms / 1000.0, 3),
            "ttl_ms": ttl_ms,
        }
        with self._lock:
            self._cursor = entry
            self._visible = True
            self._touch()
            return self.snapshot()

    def say(
        self,
        text: Any,
        ttl_ms: int | None = None,
        *,
        source: str = "api",
        title: str = "",
        speak: bool = False,
    ) -> dict[str, Any]:
        """Show a subtitle (max two lines). Empty text clears the bubble.

        title is an optional few-word headline above the text, and speak asks
        the renderer to read the text aloud - only for short summaries a person
        asked to hear, never for raw answer text.
        """
        if not isinstance(text, str):
            raise PresencePayloadError("text must be a string")
        if not isinstance(title, str):
            raise PresencePayloadError("title must be a string")
        clean = " ".join(text.split())[:MAX_SAY_CHARS]
        with self._lock:
            if not clean:
                self._say = None
                self._touch()
                return self.snapshot()
            now = self._clock()
            wanted = int(ttl_ms) if ttl_ms else say_ttl_ms(clean)
            ttl = max(MIN_TTL_MS, min(MAX_TTL_MS, wanted))
            self._say = {
                "id": uuid.uuid4().hex[:12],
                "text": clean,
                "title": " ".join(title.split())[:MAX_SAY_TITLE_CHARS],
                "speak": bool(speak),
                "source": str(source or "api")[:24],
                "created_at": round(now, 3),
                "expires_at": round(now + ttl / 1000.0, 3),
                "ttl_ms": ttl,
            }
            self._visible = True
            if self._state == "sleeping":
                self._state_since = now
                self._state = "speaking"
                self._record("speaking", "wake:say")
            self._touch()
            return self.snapshot()

    def set_prefs(self, payload: Any) -> dict[str, Any]:
        """Update the renderer's look (size, opacity, captions); unknown keys ignored."""
        with self._lock:
            try:
                merged = parse_prefs(payload, self._prefs)
            except PresencePayloadError:
                raise
            if merged != self._prefs:
                self._prefs = merged
                self._touch()
            return self.snapshot()

    def prefs(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._prefs)

    def retract(self) -> dict[str, Any]:
        """Drop the current point (keeps the character and any subtitle)."""
        with self._lock:
            if self._point is not None:
                self._point = None
                self._touch()
            return self.snapshot()

    def hide(self) -> dict[str, Any]:
        with self._lock:
            self._visible = False
            self._point = None
            self._say = None
            self._state = "sleeping"
            self._state_since = self._clock()
            self._state_ttl_ms = 0
            self._record("sleeping", "hide")
            self._touch()
            return self.snapshot()

    def show(self) -> dict[str, Any]:
        with self._lock:
            self._visible = True
            if self._state == "sleeping":
                self._state = "idle"
                self._state_since = self._clock()
                self._record("idle", "show")
            self._touch()
            return self.snapshot()

    def note_input(self, idle_ms: Any) -> dict[str, Any]:
        """Record how long the person's keyboard has been quiet (from the shell)."""
        try:
            value = int(float(idle_ms))
        except (TypeError, ValueError):
            raise PresencePayloadError("idle_ms must be a number") from None
        with self._lock:
            clamped = max(0, min(86_400_000, value))
            if clamped != self._input_idle_ms:
                self._input_idle_ms = clamped
                self._touch()
            return self.snapshot()

    def set_displays(self, payload: Any) -> dict[str, Any]:
        """Register the shell's monitor layout so physical rects scale correctly."""
        displays = parse_displays(payload)
        with self._lock:
            self._displays = displays
            self._canvas = virtual_bounds(displays, "dip")
            self._touch()
            return self.snapshot()

    def enter(self) -> None:
        with self._lock:
            self._clients += 1

    def leave(self) -> None:
        with self._lock:
            self._clients = max(0, self._clients - 1)


_bridge = PresenceBridge()


def get_presence_bridge() -> PresenceBridge:
    """Process-wide bridge (the gateway and the controller share one instance)."""
    return _bridge


def reset_presence_bridge(clock: Callable[[], float] | None = None) -> PresenceBridge:
    """Replace the singleton — for tests, and for a clean demo run."""
    global _bridge
    _bridge = PresenceBridge(clock=clock)
    return _bridge


def iter_states() -> Iterable[str]:
    return STATES


__all__ = [
    "DECAY_STATE",
    "DEFAULT_POINT_TTL_MS",
    "DEFAULT_PREFS",
    "DEFAULT_SAY_TTL_MS",
    "PREFS_OPACITY_MAX",
    "PREFS_OPACITY_MIN",
    "PREFS_SCALE_MAX",
    "PREFS_SCALE_MIN",
    "TURN_POINT_TTL_MS",
    "MAX_LABEL_CHARS",
    "MAX_SAY_CHARS",
    "PresenceBridge",
    "PresencePayloadError",
    "get_presence_bridge",
    "parse_prefs",
    "reset_presence_bridge",
    "say_ttl_ms",
]
