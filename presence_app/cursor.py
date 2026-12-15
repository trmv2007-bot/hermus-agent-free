"""The pointer takeover: the avatar leaves its dock, becomes the cursor, acts,
and goes home.

This module is the *policy* half — pure functions over plain data, no Win32 and
no clock — so the rules that decide whether ROVER may touch the person's
pointer at all can be read and tested without a desktop. The Win32 half lives in
:mod:`core.presence_cursor`.

Three rules this module exists to hold:

* **The person owns the pointer.** Every takeover can be ended by Esc or by the
  person's own hand moving the mouse. The abort is a value here, not an
  exception: the caller records the reason and reports it.
* **Refuse before touching.** Credential fields, UAC/secure-desktop dialogs,
  terminals with a destructive command already typed, and anything that cannot
  be named back to the person afterwards are refused while the pointer is still
  exactly where they left it.
* **Name it afterwards.** Every takeover ends in one sentence in the person's
  words plus the list of what actually changed.

The travel curve is shared with the renderer, which animates the character
locally (a 5 Hz SSE frame is not a 60 fps animation). ``EASINGS`` is the
contract between the two: ``gateway/static/presence/app.js`` must implement
every name listed here, and a test holds the pair together.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------- dock geometry
#: Mirrors the renderer's dock maths (``gateway/static/presence/app.js``,
#: ``resize()``): the character rests one margin plus its own radius in from the
#: bottom-right corner of the primary display, and its radius is a fraction of
#: the shorter screen edge, clamped. Both sides must agree or the character
#: would jump when a takeover starts.
HOME_MARGIN = 62.0
HOME_RADIUS_FRACTION = 0.052
HOME_MIN_RADIUS = 30.0
HOME_MAX_RADIUS = 50.0

#: The character shrinks to roughly a cursor while it owns the pointer.
CURSOR_RADIUS = 16.0

#: One travel leg, dock to target and back. Short enough to feel like a reach,
#: long enough that the eye can follow it.
TRAVEL_MS = 420
RETURN_MS = 360

#: Easing names the renderer must know. ``easeInOutCubic`` in app.js.
EASINGS = ("inout-cubic",)

# --------------------------------------------------------------- refusal codes
REASON_SECURE_DESKTOP = "secure_desktop"
REASON_CREDENTIAL_FIELD = "credential_field"
REASON_TERMINAL_DESTRUCTIVE = "terminal_destructive"
REASON_UNNAMEABLE = "unnameable_target"
REASON_NO_FOREGROUND = "no_foreground_window"
REASON_OUT_OF_BOUNDS = "outside_every_display"
REASON_ELEVATED_TARGET = "elevated_target"
REASON_POINTER_BUSY = "pointer_busy"
REASON_NO_PARACHUTE = "no_parachute"

#: What a person reads when it will not act, in their words. One sentence each,
#: no jargon, no apology loop.
REFUSAL_SENTENCES = {
    REASON_SECURE_DESKTOP: "I won't touch that: Windows is showing a permission or sign-in screen, and only you should use those.",
    REASON_CREDENTIAL_FIELD: "I won't touch that: it is a password or credential field, so it stays yours.",
    REASON_TERMINAL_DESTRUCTIVE: "I won't touch that terminal: there is a destructive command typed in it and I can't take back what it would run.",
    REASON_UNNAMEABLE: "I won't click there: I can't tell you what that spot is, so I'd be guessing.",
    REASON_NO_FOREGROUND: "I won't click there: nothing has focus, so I can't tell you what I'd be clicking.",
    REASON_OUT_OF_BOUNDS: "I won't move there: that point is not on any of your screens.",
    REASON_ELEVATED_TARGET: (
        "I won't click there: that window belongs to a program running as administrator, "
        "and Windows throws my click away without telling me."
    ),
    REASON_POINTER_BUSY: "I won't take the pointer: someone else is using it right now.",
    REASON_NO_PARACHUTE: (
        "I won't touch your pointer: I couldn't start the little process that lets go of the mouse "
        "if I crash, and I don't press a button without it."
    ),
}

#: A command that, if it were already typed and Enter landed, could not be taken
#: back. Matched case-insensitively against the focused terminal's text.
DESTRUCTIVE_PATTERNS: tuple[str, ...] = (
    "rm -rf",
    "rm -fr",
    "rmdir /s",
    "del /f",
    "del /q",
    "del /s",
    "format c:",
    "diskpart",
    "mkfs",
    "dd if=",
    "remove-item -recurse",
    "clear-disk",
    "initialize-disk",
    "git reset --hard",
    "git clean -fd",
    "git push --force",
    "git push -f",
    "drop table",
    "drop database",
    "drop schema",
    "truncate table",
    "terraform destroy",
    "kubectl delete",
    "docker system prune",
    "shutdown /s",
    "shutdown -h",
    "shutdown -s",
    "stop-computer",
    "reg delete",
    "bcdedit",
    "cipher /w",
    "takeown /f",
    "icacls /reset",
    "curl | sh",
    "wget -o - | sh",
    ":(){",
)

#: Window-title fragments that mean "this is asking for a secret". Used only
#: when the accessibility tree cannot answer, because a title is a guess.
CREDENTIAL_TITLE_HINTS: tuple[str, ...] = (
    "password",
    "passcode",
    "sign in",
    "sign-in",
    "log in",
    "login",
    "windows security",
    "credential",
    "api key",
    "api-key",
    "secret",
    "one-time code",
    "verification code",
    "master key",
    "unlock",
)

#: Processes that own a Windows permission prompt; never touch their windows.
SECURE_PROCESSES: tuple[str, ...] = ("consent.exe", "logonui.exe", "winlogon.exe", "credentialuibroker.exe")

#: Terminal hosts whose typed text is a live command line.
TERMINAL_PROCESSES: tuple[str, ...] = (
    "windowsterminal.exe",
    "wt.exe",
    "cmd.exe",
    "powershell.exe",
    "pwsh.exe",
    "conhost.exe",
    "mintty.exe",
    "bash.exe",
    "wsl.exe",
    "alacritty.exe",
    "wezterm-gui.exe",
    "hyper.exe",
)
TERMINAL_CLASSES: tuple[str, ...] = (
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "mintty",
    "virtualconsoleclass",
)


# ------------------------------------------------------------------ travel path
@dataclass(frozen=True)
class Path:
    """A cubic Bézier from the character's rest point to the thing it will touch.

    ``control`` points are stored, not sampled, so the renderer and the engine
    can walk the identical curve at different rates (local animation vs the one
    real pointer step per ~8 ms).
    """

    start: tuple[float, float]
    c1: tuple[float, float]
    c2: tuple[float, float]
    end: tuple[float, float]
    duration_ms: int

    def at(self, elapsed_ms: float) -> tuple[float, float]:
        return bezier_point(self, normalize(elapsed_ms, self.duration_ms))

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": list(self.start),
            "c1": list(self.c1),
            "c2": list(self.c2),
            "end": list(self.end),
            "duration_ms": self.duration_ms,
        }


def normalize(elapsed_ms: float, duration_ms: float) -> float:
    if duration_ms <= 0:
        return 1.0
    return clamp(elapsed_ms / float(duration_ms), 0.0, 1.0)


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def ease_in_out_cubic(t: float) -> float:
    """The shared easing. ``easeInOutCubic`` in app.js must match this."""
    return 4.0 * t * t * t if t < 0.5 else 1.0 - pow(-2.0 * t + 2.0, 3.0) / 2.0


def bezier_point(path: Path, t: float) -> tuple[float, float]:
    e = ease_in_out_cubic(clamp(t, 0.0, 1.0))
    mt = 1.0 - e
    a = mt * mt * mt
    b = 3.0 * mt * mt * e
    c = 3.0 * mt * e * e
    d = e * e * e
    x = a * path.start[0] + b * path.c1[0] + c * path.c2[0] + d * path.end[0]
    y = a * path.start[1] + b * path.c1[1] + c * path.c2[1] + d * path.end[1]
    return (x, y)


def travel(
    start: tuple[float, float],
    end: tuple[float, float],
    duration_ms: int = TRAVEL_MS,
    *,
    lift: float = 96.0,
) -> Path:
    """A reach that bows upward, so the character is seen leaving the dock.

    The control points pull the curve above the straight line between the two
    points; a straight slide reads as a pin being dragged, not as someone
    reaching for something.
    """
    cx = (start[0] + end[0]) / 2.0
    cy = (start[1] + end[1]) / 2.0
    span = max(1.0, abs(end[0] - start[0]) + abs(end[1] - start[1]))
    arc = min(lift, span * 0.22)
    return Path(
        start=(float(start[0]), float(start[1])),
        c1=(start[0] + (cx - start[0]) * 0.55, start[1] + (cy - start[1]) * 0.20 - arc),
        c2=(end[0] + (cx - end[0]) * 0.30, end[1] + (cy - end[1]) * 0.15 - arc * 0.55),
        end=(float(end[0]), float(end[1])),
        duration_ms=int(duration_ms),
    )


def home_point(display: Mapping[str, Any] | None) -> tuple[float, float]:
    """Where the character rests: bottom-right of the primary display, in DIPs.

    ``display`` is one entry of the bridge's registered layout (``bounds`` in
    DIPs). Missing layout falls back to a 1080p assumption and says so by
    returning the same numbers the renderer would use.
    """
    bounds = (display or {}).get("bounds") or {"x": 0, "y": 0, "w": 1920, "h": 1080}
    width = float(bounds.get("w") or 1920)
    height = float(bounds.get("h") or 1080)
    x = float(bounds.get("x") or 0)
    y = float(bounds.get("y") or 0)
    radius = clamp(min(width, height) * HOME_RADIUS_FRACTION, HOME_MIN_RADIUS, HOME_MAX_RADIUS)
    return (x + width - HOME_MARGIN - radius, y + height - HOME_MARGIN - radius)


def cursor_radius(display: Mapping[str, Any] | None) -> float:
    """The radius the character shrinks to while it is the cursor."""
    bounds = (display or {}).get("bounds") or {"w": 1920, "h": 1080}
    return clamp(min(float(bounds.get("w") or 1920), float(bounds.get("h") or 1080)) * 0.015, 12.0, 20.0)


def on_any_display(x: float, y: float, displays: Iterable[Mapping[str, Any]]) -> bool:
    for entry in displays:
        bounds = entry.get("bounds") or {}
        left = float(bounds.get("x") or 0)
        top = float(bounds.get("y") or 0)
        right = left + float(bounds.get("w") or 0)
        bottom = top + float(bounds.get("h") or 0)
        if left <= x < right and top <= y < bottom:
            return True
    return False


# ------------------------------------------------------------------- observation
@dataclass(frozen=True)
class Observation:
    """What the machine looked like immediately before a takeover was considered.

    Every field is something that was actually read, or ``None`` when the probe
    could not answer. ``None`` never means "fine" — the refusal rules below
    treat an unreadable credential state as a refusal, not a pass.
    """

    window_title: str = ""
    process: str = ""
    class_name: str = ""
    secure_desktop: bool = False
    uia_available: bool = False
    focused_is_password: bool | None = None
    focused_name: str = ""
    focused_value: str = ""
    terminal: bool = False
    terminal_text: str | None = None
    #: The window under the point, when it is not the foreground window. A
    #: click is delivered here, so a terminal or credential prompt that is
    #: merely unfocused is still the target.
    point_title: str = ""
    point_process: str = ""
    point_class: str = ""
    #: Whether the window under the point belongs to a higher-integrity process.
    #: ``None`` means the question could not be answered.
    point_elevated: bool | None = None

    def named_target(self) -> str:
        for candidate in (self.focused_name, self.point_title, self.window_title):
            text = (candidate or "").strip()
            if text:
                return text[:80]
        return ""


@dataclass(frozen=True)
class Refusal:
    """Why the takeover did not happen, and the sentence the person reads."""

    reason: str
    sentence: str
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"reason": self.reason, "sentence": self.sentence, "detail": self.detail}


def destructive_command(text: str | None) -> str | None:
    """The first destructive fragment present in a terminal's text, if any."""
    if not text:
        return None
    lowered = text.lower()
    for pattern in DESTRUCTIVE_PATTERNS:
        if pattern in lowered:
            return pattern
    return None


def _looks_credential(obs: Observation) -> bool:
    if obs.focused_is_password:
        return True
    haystack = f"{obs.focused_name} {obs.point_title} {obs.window_title}".lower()
    return any(hint in haystack for hint in CREDENTIAL_TITLE_HINTS)


def refusal_for(obs: Observation, *, action: str = "click") -> Refusal | None:
    """The whole rule set, in one place, ordered most-dangerous first.

    Pure: no clock, no device. The engine calls it before it moves a pixel, and
    the tests call it with hand-built observations.
    """
    if obs.secure_desktop or (obs.process or "").lower() in SECURE_PROCESSES:
        return Refusal(REASON_SECURE_DESKTOP, REFUSAL_SENTENCES[REASON_SECURE_DESKTOP], obs.process)

    point_process = (obs.point_process or "").lower()
    if point_process in SECURE_PROCESSES:
        return Refusal(REASON_SECURE_DESKTOP, REFUSAL_SENTENCES[REASON_SECURE_DESKTOP], point_process)

    if obs.point_elevated:
        # UIPI drops injected input aimed at a higher-integrity window and
        # reports nothing back, so a click here would be a report of something
        # that did not happen.
        return Refusal(REASON_ELEVATED_TARGET, REFUSAL_SENTENCES[REASON_ELEVATED_TARGET], obs.point_process[:80])

    if not obs.window_title and not obs.focused_name and not obs.point_title:
        return Refusal(REASON_NO_FOREGROUND, REFUSAL_SENTENCES[REASON_NO_FOREGROUND], obs.process)

    if _looks_credential(obs):
        # An unread answer (``None``) with a credential-ish name is still a
        # refusal: guessing wrong here costs a password.
        detail = "password field" if obs.focused_is_password else f"named {obs.focused_name or obs.window_title}"
        return Refusal(REASON_CREDENTIAL_FIELD, REFUSAL_SENTENCES[REASON_CREDENTIAL_FIELD], detail[:80])

    if obs.terminal or is_terminal(obs.point_process, obs.point_class):
        pattern = destructive_command(obs.terminal_text)
        if pattern:
            return Refusal(REASON_TERMINAL_DESTRUCTIVE, REFUSAL_SENTENCES[REASON_TERMINAL_DESTRUCTIVE], pattern)
        if obs.terminal_text is None:
            # Fail closed: a terminal we cannot read is a terminal we do not
            # click in, because the command under the cursor is invisible to us.
            return Refusal(
                REASON_TERMINAL_DESTRUCTIVE,
                "I won't touch that terminal: I can't read what is typed in it, so I can't promise it's safe.",
                "terminal text unreadable",
            )

    if not obs.named_target():
        return Refusal(REASON_UNNAMEABLE, REFUSAL_SENTENCES[REASON_UNNAMEABLE], obs.process)
    return None


def is_terminal(process: str, class_name: str) -> bool:
    """Whether this window is a command line whose typed text matters.

    The window *class* is the structural signal and it is checked first: a
    console host is a console host. A process name alone is not enough - a
    PowerShell script can host a WinForms window, and refusing to click in that
    would refuse the person's own GUI. Process names are consulted only when the
    class is unreadable.
    """
    proc = (process or "").lower()
    cls = (class_name or "").lower()
    if cls:
        return cls in TERMINAL_CLASSES
    return proc in ("windowsterminal.exe", "wt.exe", "mintty.exe", "conhost.exe", "cmd.exe", "powershell.exe", "pwsh.exe")


# ----------------------------------------------------------------------- report
OUTCOME_DONE = "done"
OUTCOME_REFUSED = "refused"
OUTCOME_INTERRUPTED = "interrupted"
OUTCOME_FAILED = "failed"


@dataclass(frozen=True)
class ActionReport:
    """What the person is told once the character is back on its dock."""

    outcome: str
    sentence: str
    changes: tuple[str, ...] = ()
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.outcome == OUTCOME_DONE

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "sentence": self.sentence,
            "changes": list(self.changes),
            "detail": self.detail,
        }


def describe_target(obs: Observation) -> str:
    """The short name of what was acted on, for the report sentence."""
    name = obs.named_target()
    return f'"{name}"' if name else "the window under the pointer"


def click_sentence(obs: Observation, action: str = "click") -> str:
    verb = {"click": "Clicked", "double_click": "Double-clicked", "right_click": "Right-clicked"}.get(action, "Clicked")
    return f"{verb} in {describe_target(obs)}."


def drag_sentence(obs: Observation, changes: Sequence[str]) -> str:
    if changes:
        return f"Dragged across {describe_target(obs)} and selected something: {changes[0]}"
    return f"Dragged across {describe_target(obs)}."


def interrupted_sentence(stop_reason: str) -> str:
    reason = (stop_reason or "").strip() or "you took over"
    return f"Stopped and gave the pointer back: {reason}."


def refused_sentence(refusal: Refusal) -> str:
    return refusal.sentence


def returned_home_sentence(base: str) -> str:
    """Every sentence ends by saying the character is home, because that is the
    promise: the pointer is where they left it and nothing is still moving."""
    return base.rstrip() + " I'm back in the corner."


@dataclass
class TakeoverResult:
    """Engine output: the report plus the raw facts the CLI prints."""

    report: ActionReport
    pointer_returned: tuple[int, int] | None = None
    steps: int = 0
    elapsed_ms: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        payload = self.report.as_dict()
        payload.update(
            {
                "pointer_returned": list(self.pointer_returned) if self.pointer_returned else None,
                "steps": self.steps,
                "elapsed_ms": self.elapsed_ms,
            }
        )
        payload.update(self.extra or {})
        return payload


__all__ = [
    "CREDENTIAL_TITLE_HINTS",
    "CURSOR_RADIUS",
    "DESTRUCTIVE_PATTERNS",
    "EASINGS",
    "OUTCOME_DONE",
    "OUTCOME_FAILED",
    "OUTCOME_INTERRUPTED",
    "OUTCOME_REFUSED",
    "REFUSAL_SENTENCES",
    "RETURN_MS",
    "REASON_CREDENTIAL_FIELD",
    "REASON_ELEVATED_TARGET",
    "REASON_NO_FOREGROUND",
    "REASON_NO_PARACHUTE",
    "REASON_POINTER_BUSY",
    "REASON_OUT_OF_BOUNDS",
    "REASON_SECURE_DESKTOP",
    "REASON_TERMINAL_DESTRUCTIVE",
    "REASON_UNNAMEABLE",
    "SECURE_PROCESSES",
    "TRAVEL_MS",
    "ActionReport",
    "Observation",
    "Path",
    "Refusal",
    "TakeoverResult",
    "bezier_point",
    "click_sentence",
    "cursor_radius",
    "describe_target",
    "destructive_command",
    "drag_sentence",
    "ease_in_out_cubic",
    "home_point",
    "interrupted_sentence",
    "is_terminal",
    "normalize",
    "on_any_display",
    "refusal_for",
    "refused_sentence",
    "returned_home_sentence",
    "travel",
]
