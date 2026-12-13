"""What is the answer talking about?

The character can point at what it is discussing only if it can name it first.
This module is the naming: given the answer's words and the windows actually open
on the person's desktop, decide whether exactly one of them is what was meant.

The rule that matters: **a wrong point is worse than no point.** A tie is not
resolved by picking the first candidate or the biggest window; it is reported as
"cannot tell", and the character does not move. Everything here is a pure
function over data so that rule can be tested without a desktop.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: A term must be at least this long to name something: "cmd", "wt" and "ps"
#: appear inside ordinary sentences far more often than as window names.
MIN_TERM = 4

#: Window titles that name a subsystem, not a thing a person is looking at.
IGNORED_TITLES = frozenset(
    {
        "program manager",
        "windows input experience",
        "default ime",
        "msctfime ui",
        "shell_traywnd",
        "start",
        "search",
        "task view",
        "notification center",
        "windows push notifications",
    }
)

#: Title separators used by most applications: "notes.txt - Notepad".
TITLE_SPLIT = re.compile(r"\s+[-–—|]\s+")

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class WindowRef:
    """One window that is actually on screen right now."""

    title: str
    process: str
    rect: Mapping[str, float]
    hwnd: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"title": self.title, "process": self.process, "rect": dict(self.rect), "hwnd": self.hwnd}


@dataclass(frozen=True)
class Reference:
    """The one window an answer is about, and the words that said so."""

    window: WindowRef
    term: str
    sentence: str

    def as_dict(self) -> dict[str, Any]:
        return {"window": self.window.as_dict(), "term": self.term, "sentence": self.sentence}


def _stem(process: str) -> str:
    name = (process or "").strip().lower()
    for suffix in (".exe", ".com"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


def names_for(window: WindowRef) -> list[str]:
    """Every name this window answers to, longest first.

    The process stem catches "the notepad window"; the title segments catch a
    document name; the whole title catches a full-title quote.
    """
    out: list[str] = []
    stem = _stem(window.process)
    if stem:
        out.append(stem)
    title = (window.title or "").strip()
    if title:
        out.append(title)
        for part in TITLE_SPLIT.split(title):
            part = part.strip()
            if part:
                out.append(part)
    cleaned = {name.lower() for name in out if len(name) >= MIN_TERM}
    return sorted(cleaned, key=len, reverse=True)


def usable(window: WindowRef) -> bool:
    """Whether a window is something a person could be looking at."""
    title = (window.title or "").strip()
    if not title or title.lower() in IGNORED_TITLES:
        return False
    rect = window.rect or {}
    width = float(rect.get("w") or 0)
    height = float(rect.get("h") or 0)
    return width >= 160 and height >= 120


def _word_present(term: str, text: str) -> bool:
    """Whole-word, case-insensitive, spaces allowed inside the term."""
    pattern = r"(?<![a-z0-9])" + re.escape(term).replace(r"\ ", r"\s+") + r"(?![a-z0-9])"
    return re.search(pattern, text, flags=re.IGNORECASE) is not None


def candidates(answer: str, windows: Iterable[WindowRef]) -> list[tuple[int, str, WindowRef]]:
    """Every (term length, term, window) where the answer names that window."""
    text = answer or ""
    if not text.strip():
        return []
    found: list[tuple[int, str, WindowRef]] = []
    for window in windows:
        if not usable(window):
            continue
        for term in names_for(window):
            if _word_present(term, text):
                found.append((len(term), term, window))
                break
    return found


def sentence_for(window: WindowRef) -> str:
    """What the character says while it points."""
    title = (window.title or "").strip()
    if len(title) > 60:
        title = title[:57].rstrip() + "…"
    return f'This is the "{title}" window you and I are talking about.'


def resolve(answer: str, windows: Sequence[WindowRef]) -> tuple[Reference | None, dict[str, Any]]:
    """The reference, plus a record of why — including the honest "cannot tell".

    The record is what the log and the report read, so a non-point is as
    auditable as a point.
    """
    found = candidates(answer, windows)
    if not found:
        return None, {"reason": "no window named", "candidates": []}
    best = max(length for length, _, _ in found)
    winners = {(w.hwnd, w.title) for length, _, w in found if length == best}
    if len(winners) > 1:
        titles = sorted({w.title for length, _, w in found if length == best})
        return None, {"reason": "more than one window matches", "candidates": titles[:5]}
    length, term, window = next(entry for entry in found if entry[0] == best)
    return Reference(window=window, term=term, sentence=sentence_for(window)), {
        "reason": "named",
        "term": term,
        "candidates": [window.title],
    }


def first_sentence(text: str) -> str:
    """The opening claim of an answer, which is where a subject is introduced."""
    parts = _SENTENCE_SPLIT.split((text or "").strip())
    return parts[0] if parts else ""


__all__ = [
    "IGNORED_TITLES",
    "MIN_TERM",
    "Reference",
    "WindowRef",
    "candidates",
    "first_sentence",
    "names_for",
    "resolve",
    "sentence_for",
    "usable",
]
