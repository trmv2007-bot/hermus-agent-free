"""Instant commands: a small English grammar matched before any model call.

Ported from Freefall's ``instant.py`` (MIT, walidboulanouar/freefall),
adapted to Rover's action vocabulary:

    open <app>                 -> open_application
    scroll up|down [N|pages]   -> scroll (Rover's mouse.scroll takes a click
                                   count; positive scrolls down in pyautogui,
                                   so "down" is positive)
    next/previous tab          -> hotkey ctrl+tab / ctrl+shift+tab
    zoom in|out                -> hotkey ctrl+= / ctrl+-
    find|back|forward|reload|new tab -> hotkey (browser only; checked
                                   against the foreground app when known)
    undo                       -> hotkey ctrl+z (global)
    press <chord>              -> press_key / hotkey
    click|double click|right click -> at the pointer (no pointer position
                                   is known here, so this goes to the model)
    type <text>                -> type_text (unquoted only when it does not
                                   read like a task: "type a reply to Anna"
                                   goes to the model)

A match becomes ordinary Rover plan nodes, so it still runs through the
controller's risk gate, focus evidence and named acknowledgement exactly
like a planner-written step. Anything else returns None and the LLM planner
handles it as before. No model, network or key is needed for a match.

Multi-clause tasks ("open notepad and type hello") deliberately do NOT match
here — they go through the planner/fallback decomposition as before.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

_TASKY = re.compile(
    r"\b(and|then|into|onto|with|for|from|about|after|before|until|so|that|which|if)\b|[,;:!?]", re.I
)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_POLITE = re.compile(r"^(?:please\s+|hey\s+rover[,\s]+|rover[,\s]+|can you\s+|could you\s+)+", re.I)
_PLEASE_SUFFIX = re.compile(r"\splease[.!]*$", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|one|two|three|four|five|\d{1,2})\s+(?:full\s+|whole\s+|entire\s+)?)"
    r"(?:page|screen)s?$",
    re.I,
)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_NUM = {"a": 1, "one": 1, "1": 1, "two": 2, "three": 3, "four": 4, "five": 5}

_SHORTCUT_PHRASES = {
    "find": (
        r"find|find\s+(?:on|in)\s+(?:this\s+|the\s+)?page|(?:open|show)\s+(?:the\s+)?find(?:\s+bar)?"
        r"|search\s+(?:on\s+)?(?:this|the)\s+page"
    ),
    "back": r"(?:go\s+)?back|go\s+back\s+a\s+page",
    "forward": r"go\s+forward",
    "reload": r"(?:reload|refresh)(?:\s+(?:the|this)\s+page)?",
    "new_tab": r"(?:open\s+)?(?:a\s+)?new\s+tab",
    "undo": r"undo(?:\s+(?:that|it|this))?",
}
_SHORTCUT = re.compile("^(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _SHORTCUT_PHRASES.items()) + ")$", re.I)
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab"})

_BROWSER_NAMES = frozenset(
    {
        "chrome", "msedge", "edge", "arc", "orion", "zen", "zen browser",
        "duckduckgo", "librewolf", "tor browser", "brave", "opera",
        "vivaldi", "yandex browser", "epiphany", "gnome web",
        "konqueror", "waterfox", "floorp",
    }
)
_BROWSER_FAMILY = re.compile(
    r"^(?:google\s+chrome|chromium|microsoft\s+edge|mozilla\s+firefox|firefox|safari|brave(?:\s+browser)?|opera)(?:\s.*)?$"
)

# Keys accepted in "press <chord>". pyautogui key names; keep conservative.
_KNOWN_KEYS = frozenset(
    {
        "enter", "tab", "space", "esc", "escape", "backspace", "delete", "insert",
        "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
        "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
        "capslock", "numlock", "scrolllock", "printscreen", "pause",
        "ctrl", "control", "alt", "shift", "win", "cmd", "command", "super",
        "volumeup", "volumedown", "volumemute",
    }
    | {chr(c) for c in range(ord("a"), ord("z") + 1)}
    | {str(d) for d in range(10)}
    | {"=", "-", "[", "]", ";", "'", ",", ".", "/", "\\", "`"}
)
_MODIFIER_ALIASES = {"control": "ctrl", "cmd": "win", "command": "win", "super": "win"}


def is_browser(app: str | None) -> bool:
    """True when `app` is a known web browser (name may carry .exe / title text)."""
    if not isinstance(app, str):
        return False
    haystack = re.sub(r"\.exe\b", "", app.strip().lower())
    name = haystack.strip()
    if name in _BROWSER_NAMES or _BROWSER_FAMILY.match(name):
        return True
    # A window title like "GitHub - Google Chrome": match a known browser
    # token inside it rather than demanding the whole string be the name.
    for cand in _BROWSER_NAMES:
        if re.search(rf"\b{re.escape(cand)}\b", name):
            return True
    return bool(_BROWSER_FAMILY.match(name)) or bool(
        re.search(r"\b(google chrome|chromium|microsoft edge|mozilla firefox|firefox)\b", name)
    )


@dataclass(frozen=True)
class Intent:
    kind: str  # open | scroll | press | hotkey | type | click_at_pointer
    # open: app name; type: the text; press: single key; hotkey: keys tuple
    text: str = ""
    keys: tuple[str, ...] = ()
    amount: int = 0  # scroll: pyautogui clicks (down positive)
    click_button: str = "left"
    click_count: int = 1


def parse_chord(text: str) -> tuple[str, ...] | None:
    """Validate a "press" chord like ``ctrl+l`` / ``ctrl l``. None if invalid."""
    words = [w for w in re.split(r"[\s+]+", text.strip().lower()) if w]
    if not words or len(words) > 5:
        return None
    keys = tuple(_MODIFIER_ALIASES.get(w, w) for w in words)
    if any(k not in _KNOWN_KEYS for k in keys):
        return None
    return keys


def _shortcut_keys(name: str) -> tuple[str, ...]:
    # Windows/Linux chords (Freefall's macOS branches dropped: Rover runs here).
    if name == "back":
        return ("alt", "left")
    if name == "forward":
        return ("alt", "right")
    return ("ctrl", {"find": "f", "reload": "r", "new_tab": "t", "undo": "z"}[name])


def _quoted(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'“”‘«»":
        return s[1:-1]
    return None


def match(text: str, *, app: str | None = None) -> Intent | None:
    """The instant command `text` asks for, or None (send it to the model).

    `app` is the foreground app/window input goes to; browser-only shortcuts
    match only when it is a known browser.
    """
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > 2016:
        return None
    request = _POLITE.sub("", text.strip())
    if please := _PLEASE_SUFFIX.search(request):
        request = request[: please.start()].rstrip().removesuffix(",")
    s = request.replace("’", "'").rstrip(" .!").strip()
    if not s:
        return None
    low = s.lower()
    verb_match = re.match(r"^(\S+)(?:\s+(.*))?$", s, re.S)
    if verb_match is None:
        return None
    verb = verb_match.group(1).lower()
    rest = (verb_match.group(2) or "").strip()

    # Quoted words are text to act on, never a shortcut ("search 'undo'").
    if not any(q in s for q in "\"'“”‘«»"):
        m = _SHORTCUT.match(unicodedata.normalize("NFC", low).lstrip("¡¿").strip())
        if m and m.lastgroup:
            if m.lastgroup in BROWSER_ONLY and not is_browser(app):
                return None
            return Intent("hotkey", keys=_shortcut_keys(m.lastgroup))

    if verb == "type" and rest:
        q = _quoted(rest)
        if q is not None:
            body = q
        else:
            # Unquoted: literal text only when it does not read like a task.
            body = rest
            if verb in ("type",) and (_ARTICLE.match(body) or _TASKY.search(body) or "," in body):
                return None
        if not body or len(body) > 2000 or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)

    if verb == "open" and rest:
        name = re.sub(r"^(?:the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s(?:app|application|folder)$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > 60
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or name.lower() in {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
        ):
            return None
        return Intent("open", text=name)

    m = _SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        notches = 3
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= 30:
                return None
        elif m.group(3):
            notches = 8 if "lot" in m.group(3) else 3 if m.group(3) == "more" else 1
        return Intent("scroll", amount=sign * notches * 3)

    m = _PAGE_SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        if m.group(2):
            return Intent("scroll", amount=sign * 15)  # half a page ≈ 5 notches
        n = _NUM.get(m.group(3)) or int(m.group(3))
        if not 1 <= n <= 10:
            return None
        return Intent("scroll", amount=sign * n * 30)  # a page ≈ 10 notches of 3 lines

    m = _PAGE_KEY.match(low)
    if m:
        return Intent("press", text="pagedown" if m.group(1) == "down" else "pageup")

    m = _TAB.match(low)
    if m:
        keys = ("ctrl", "tab") if m.group(1) == "next" else ("ctrl", "shift", "tab")
        return Intent("hotkey", keys=keys)

    m = _ZOOM.match(low)
    if m:
        return Intent("hotkey", keys=("ctrl", "=") if m.group(1) == "in" else ("ctrl", "-"))

    if verb == "press" and rest:
        chord_raw = re.sub(r"^(?:the\s+)", "", rest, flags=re.I)
        chord_raw = re.sub(r"\s(?:key|keys)$", "", chord_raw, flags=re.I).strip()
        keys = parse_chord(chord_raw)
        if keys is None:
            return None
        if len(keys) == 1:
            return Intent("press", text=keys[0])
        return Intent("hotkey", keys=keys)

    if re.fullmatch(r"(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?", low):
        modifier = re.match(r"(double|right)", low)
        if modifier and modifier.group(1) == "double":
            return Intent("click_at_pointer", click_count=2)
        if modifier and modifier.group(1) == "right":
            return Intent("click_at_pointer", click_button="right")
        return Intent("click_at_pointer")

    return None


@dataclass(frozen=True)
class InstantPlan:
    nodes: list[dict] = field(default_factory=list)
    intent: Intent | None = None


def intent_to_plan(intent: Intent, *, pointer: tuple[float, float] | None = None) -> InstantPlan | None:
    """Turn an Intent into Rover plan-node dicts (same shape the planner emits).

    Returns None when the intent cannot run yet (click-at-pointer with no
    known pointer position) — the caller then sends the task to the model.
    """
    if intent.kind == "open":
        return InstantPlan([{"name": "INSTANT_OPEN_1", "action": {"kind": "open_application", "name": intent.text}}], intent)
    if intent.kind == "type":
        return InstantPlan([{"name": "INSTANT_TYPE_1", "action": {"kind": "type_text", "text": intent.text}}], intent)
    if intent.kind == "press":
        return InstantPlan([{"name": "INSTANT_PRESS_1", "action": {"kind": "press_key", "key": intent.text}}], intent)
    if intent.kind == "hotkey":
        return InstantPlan([{"name": "INSTANT_HOTKEY_1", "action": {"kind": "hotkey", "keys": list(intent.keys)}}], intent)
    if intent.kind == "scroll":
        action: dict = {"kind": "scroll", "amount": intent.amount}
        if pointer is not None:
            action["x"], action["y"] = pointer[0], pointer[1]
        return InstantPlan([{"name": "INSTANT_SCROLL_1", "action": action}], intent)
    if intent.kind == "click_at_pointer":
        if pointer is None:
            return None
        kind = "double_click" if intent.click_count == 2 else "right_click" if intent.click_button == "right" else "click"
        return InstantPlan(
            [{"name": "INSTANT_CLICK_1", "action": {"kind": kind, "x": pointer[0], "y": pointer[1]}}], intent
        )
    return None


def match_plan(task: str, *, app: str | None = None, pointer: tuple[float, float] | None = None) -> InstantPlan | None:
    """One-shot: match `task` as an instant command and build its plan nodes."""
    intent = match(task, app=app)
    if intent is None:
        return None
    return intent_to_plan(intent, pointer=pointer)
