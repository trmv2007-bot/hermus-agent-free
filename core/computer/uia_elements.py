"""Windows UI Automation element tables (Freefall ``elements.py`` pattern).

Freefall's client reads the target app's accessibility tree into a numbered
table (id, role, name, rect) and pushes it to the planner; acting on an
element re-reads it right before acting and refuses with ``stale_target``
when role/name/frame changed since the table was built.

Rover's Windows version, via the optional ``uiautomation`` package:

* :func:`build_table` walks the target window's UIA tree (foreground by
  default) into numbered elements with rects — no screenshot, no vision
  model needed.
* :func:`find_by_name` matches a described target ("the Save button",
  "File menu") to an element id by name + role hints.
* :func:`recheck` re-reads the element immediately before acting; a moved,
  renamed or vanished element is ``stale`` and the caller must not act on
  the old coordinates.
* Password/secure fields are listed by role only — their text is never read.

Everything here is best-effort: without the package, without a window, or
off Windows, every function returns an empty/None result and the vision
grounder stays the fallback. Nothing here sends input.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

MAX_ELEMENTS = 150
MAX_TEXT = 200
_SECURE_TYPES = {"EditControl", "password"}
_ROLE_WORDS = {
    "button": "ButtonControl",
    "menu": "MenuItemControl",
    "tab": "TabItemControl",
    "link": "HyperlinkControl",
    "checkbox": "CheckBoxControl",
    "radio": "RadioButtonControl",
    "field": "EditControl",
    "input": "EditControl",
    "textbox": "EditControl",
    "text field": "EditControl",
    "document": "DocumentControl",
    "editor": "DocumentControl",
    "pane": "PaneControl",
    "window": "WindowControl",
    "list": "ListControl",
    "item": "ListItemControl",
    "slider": "SliderControl",
    "combobox": "ComboBoxControl",
    "dropdown": "ComboBoxControl",
}
_STOPWORDS = {"the", "a", "an", "in", "on", "of", "to", "my", "this", "that"}


@dataclass(frozen=True)
class ElementRecord:
    n: int
    role: str  # UIA ControlTypeName, e.g. "ButtonControl"
    name: str
    x: int
    y: int
    w: int
    h: int
    enabled: bool = True
    offscreen: bool = False
    is_password: bool = False

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2

    @property
    def center(self) -> tuple[int, int]:
        return (self.cx, self.cy)

    def describe(self) -> str:
        role = self.role[:-7].lower() if self.role.endswith("Control") else self.role.lower()
        bits = [role]
        if self.name:
            bits.append(f'"{self.name[:80]}"')
        if not self.enabled:
            bits.append("(disabled)")
        return " ".join(bits) + f" @{self.cx},{self.cy}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "role": self.role,
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "w": self.w,
            "h": self.h,
            "cx": self.cx,
            "cy": self.cy,
            "enabled": self.enabled,
            "offscreen": self.offscreen,
            "is_password": self.is_password,
        }


@dataclass
class ElementTable:
    """One snapshot of a window's UIA tree. ``t`` is the monotonic build time."""

    window_title: str = ""
    hwnd: int | None = None
    elements: dict[int, ElementRecord] = field(default_factory=dict)
    t: float = field(default_factory=time.monotonic)

    def __len__(self) -> int:
        return len(self.elements)

    def get(self, n: int) -> ElementRecord | None:
        return self.elements.get(n)

    def by_name(self, name: str) -> list[ElementRecord]:
        want = _norm_name(name)
        if not want:
            return []
        out = [el for el in self.elements.values() if _norm_name(el.name) == want]
        if not out:
            out = [el for el in self.elements.values() if want in _norm_name(el.name)]
        return out

    def lines(self, limit: int = MAX_ELEMENTS) -> list[str]:
        return [f"#{el.n} {el.describe()}" for el in list(self.elements.values())[:limit]]

    def state_text(self, limit: int = 40) -> str:
        parts = []
        for el in list(self.elements.values())[:limit]:
            if el.name:
                parts.append(el.describe())
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_title": self.window_title,
            "hwnd": self.hwnd,
            "count": len(self.elements),
            "elements": [el.to_dict() for el in self.elements.values()],
        }


def _norm_name(value: str) -> str:
    text = re.sub(r"[^a-z0-9 ]+", " ", (value or "").lower())
    words = [w for w in text.split() if w and w not in _STOPWORDS]
    return " ".join(words)


def _clean(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    text = "".join(ch for ch in v if ch.isprintable()).strip()
    text = " ".join(text.split())
    return text[:MAX_TEXT] or None


def _auto():
    try:
        import uiautomation as auto  # type: ignore

        auto.SetGlobalSearchTimeout(2)
        return auto
    except Exception:  # noqa: BLE001 - UIA is optional; vision grounder is the fallback
        return None


def available() -> bool:
    return _auto() is not None


def _root_for(hwnd: int | None, auto) -> Any | None:
    if hwnd:
        try:
            return auto.ControlFromHandle(int(hwnd))
        except Exception:  # noqa: BLE001
            return None
    try:
        return auto.GetForegroundControl()
    except Exception:  # noqa: BLE001
        return None


def build_table(hwnd: int | None = None, *, max_elements: int = MAX_ELEMENTS, max_depth: int = 12) -> ElementTable:
    """Read the target window's UIA tree into a numbered table (no input sent)."""
    table = ElementTable()
    auto = _auto()
    if auto is None:
        return table
    root = _root_for(hwnd, auto)
    if root is None:
        return table
    try:
        table.window_title = _clean(root.Name) or ""
    except Exception:  # noqa: BLE001
        table.window_title = ""
    try:
        table.hwnd = int(getattr(root, "NativeWindowHandle", 0) or 0) or hwnd
    except Exception:  # noqa: BLE001
        table.hwnd = hwnd

    counter = [0]

    def visit(ctrl: Any, depth: int) -> None:
        if depth > max_depth or counter[0] >= max_elements:
            return
        name = ""
        role = ""
        try:
            name = _clean(ctrl.Name) or ""
            role = str(ctrl.ControlTypeName or "")
        except Exception:  # noqa: BLE001
            pass
        is_password = False
        try:
            is_password = bool(getattr(ctrl, "IsPassword", False))
        except Exception:  # noqa: BLE001
            pass
        enabled = True
        offscreen = False
        try:
            enabled = bool(ctrl.IsEnabled)
        except Exception:  # noqa: BLE001
            pass
        try:
            offscreen = bool(ctrl.IsOffscreen)
        except Exception:  # noqa: BLE001
            pass
        rect = None
        try:
            rect = ctrl.BoundingRectangle
        except Exception:  # noqa: BLE001
            rect = None
        if rect is not None and (name or role in ("ButtonControl", "EditControl", "DocumentControl")):
            w, h = int(rect.right) - int(rect.left), int(rect.bottom) - int(rect.top)
            if w > 0 and h > 0 and not offscreen:
                counter[0] += 1
                table.elements[counter[0]] = ElementRecord(
                    n=counter[0],
                    role=role,
                    name="" if is_password else name,
                    x=int(rect.left),
                    y=int(rect.top),
                    w=w,
                    h=h,
                    enabled=enabled,
                    offscreen=offscreen,
                    is_password=is_password,
                )
        try:
            children = ctrl.GetChildren() or []
        except Exception:  # noqa: BLE001
            children = []
        for child in children:
            visit(child, depth + 1)

    try:
        visit(root, 0)
    except Exception:  # noqa: BLE001 - a half-read table is still better than none
        pass
    return table


#: Minimum score a candidate must reach to be offered at all. An exact
#: name match scores 4 and a role match adds 2; a role-mismatched partial
#: name match ("View" in "View site information" when a menu was asked for)
#: scores 1 and is dropped instead of misclicked.
_MIN_CANDIDATE_SCORE = 2


def scored_candidates(table: ElementTable, description: str) -> list[tuple[int, ElementRecord]]:
    """Like :func:`find_candidates` but keeps the score (for cross-window ranking)."""
    if not description:
        return []
    text = description.lower()
    want_role = None
    for word, role in sorted(_ROLE_WORDS.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(word)}\b", text):
            want_role = role
            break
    name_part = text
    for word in _ROLE_WORDS:
        name_part = re.sub(rf"\b{re.escape(word)}\b", " ", name_part)
    name_part = " ".join(w for w in name_part.split() if w not in _STOPWORDS)
    scored: list[tuple[int, ElementRecord]] = []
    want_norm = _norm_name(name_part)
    for el in table.elements.values():
        if el.offscreen or not el.enabled:
            continue
        score = 0
        el_norm = _norm_name(el.name)
        exact = bool(want_norm) and el_norm == want_norm
        role_exact = bool(want_role) and el.role == want_role
        role_family = (
            bool(want_role)
            and not role_exact
            and el.role
            and want_role.lower().replace("control", "") in el.role.lower()
        )
        if exact:
            score += 4
        elif want_norm and el_norm and want_norm in el_norm:
            # A partial name match is weak when the caller named a role and
            # this element is a different one ("View site information" is a
            # button, not a menu). Strong when the role agrees or none was
            # asked for.
            if want_role and not (role_exact or role_family):
                score += 1
            else:
                score += 3
        elif want_norm and el_norm and el_norm in want_norm:
            score += 2
        if role_exact:
            score += 2
        elif role_family:
            score += 1
        if score >= _MIN_CANDIDATE_SCORE:
            scored.append((score, el))
    scored.sort(key=lambda pair: -pair[0])
    return scored


def find_candidates(table: ElementTable, description: str) -> list[ElementRecord]:
    """Elements matching a described target, best first (name, then role hint)."""
    return [el for _, el in scored_candidates(table, description)]


def recheck(table: ElementTable, n: int, *, tolerance_px: int = 4) -> dict[str, Any]:
    """Re-read element ``n`` right before acting. ``stale`` refuses the action.

    Freefall rule: never act on coordinates from a table that no longer
    matches the live element (moved, renamed, disabled, or gone).
    """
    record = table.get(n)
    if record is None:
        return {"ok": False, "stale": True, "reason": f"no element #{n} in the table"}
    fresh = build_table_from_handle(table.window_title, table.hwnd)
    live = fresh.get(n) if fresh is not None else None
    if live is None:
        return {"ok": False, "stale": True, "reason": f"element #{n} ({record.describe()}) is gone"}
    moved = abs(live.cx - record.cx) > tolerance_px or abs(live.cy - record.cy) > tolerance_px
    renamed = _norm_name(live.name) != _norm_name(record.name)
    role_changed = live.role != record.role
    if moved or renamed or role_changed or not live.enabled:
        why = []
        if moved:
            why.append(f"moved from {record.cx},{record.cy} to {live.cx},{live.cy}")
        if renamed:
            why.append(f"renamed {record.name!r} -> {live.name!r}")
        if role_changed:
            why.append(f"role changed {record.role} -> {live.role}")
        if not live.enabled:
            why.append("now disabled")
        return {"ok": False, "stale": True, "reason": "; ".join(why), "live": live.to_dict()}
    return {"ok": True, "stale": False, "live": record.to_dict(), "element": record}


def build_table_from_handle(
    window_title: str = "", hwnd: int | None = None
) -> ElementTable | None:
    """Rebuild the table for one window (recheck helper).

    Prefers the hwnd captured when the table was built: window titles change
    (tabs, "*" modified marks) but the handle does not.
    """
    try:
        if hwnd:
            return build_table(hwnd=int(hwnd))
        if not window_title:
            return None
        import win32gui

        found_hwnd = win32gui.FindWindow(None, window_title)
        if not found_hwnd:
            # Title may have gained a "*"/tab suffix; fall back to enumeration.
            found = []

            def _cb(h, _):
                try:
                    if window_title.lower() in win32gui.GetWindowText(h).lower():
                        found.append(h)
                except Exception:  # noqa: BLE001
                    pass

            win32gui.EnumWindows(_cb, None)
            found_hwnd = found[0] if found else 0
        if not found_hwnd:
            return None
        return build_table(hwnd=int(found_hwnd))
    except Exception:  # noqa: BLE001
        return None


def visible_window_handles(limit: int = 60) -> list[int]:
    """Top-level visible window handles, foreground first."""
    try:
        import ctypes

        import win32gui

        fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        out: list[int] = []
        if fg:
            out.append(fg)

        def _cb(h, _):
            try:
                if win32gui.IsWindowVisible(h) and int(h) not in out:
                    out.append(int(h))
            except Exception:  # noqa: BLE001
                pass

        win32gui.EnumWindows(_cb, None)
        return out[:limit]
    except Exception:  # noqa: BLE001
        return []


def search_windows(description: str, *, max_windows: int = 8) -> tuple[ElementTable, ElementRecord] | None:
    """Search visible windows (foreground first) for a described element.

    Freefall searches only its target app; Rover's controller may not know
    the target window yet, so we walk the visible windows and pick the
    highest-scoring candidate across them (foreground wins ties). Returning
    the first window with any hit was wrong: a foreground browser's
    "View site information" button beat Notepad's actual "View" menu item
    because the browser window was visited first. Offscreen elements are
    skipped; a hidden window's elements are offscreen.
    """
    title_hint = ""
    m = re.search(r"\bin\s+(?:the\s+)?(.+?)(?:\s+window|\s*$)", description or "", re.I)
    if m:
        title_hint = _clean(m.group(1)) or ""
    best: tuple[int, ElementTable, ElementRecord] | None = None
    for hwnd in visible_window_handles()[:max_windows]:
        table = build_table(hwnd)
        if not len(table):
            continue
        # If the user named a window, only accept a match in that window.
        if title_hint and title_hint.lower() not in (table.window_title or "").lower():
            continue
        ranked = scored_candidates(table, description)
        if not ranked:
            continue
        score, element = ranked[0]
        if best is None or score > best[0]:
            best = (score, table, element)
        if score >= 6:
            # Exact name + exact role hint: nothing can beat it, and keeping
            # foreground-first order resolves any tie in favour of the app
            # the person is looking at.
            break
    if best is None:
        return None
    return best[1], best[2]


def recheck_table(table: ElementTable, fresh: ElementTable | None, n: int, *, tolerance_px: int = 4) -> dict[str, Any]:
    """Compare a snapshot against a fresh rebuild of the SAME window (by hwnd).

    Works even when the element is not in the foreground window — the rebuild
    targets the captured handle, not whatever currently has focus.
    """
    record = table.get(n)
    if record is None:
        return {"ok": False, "stale": True, "reason": f"no element #{n} in the table"}
    if fresh is None:
        return {"ok": False, "stale": True, "reason": "target window is gone"}
    live = fresh.get(n)
    if live is None:
        # Numbering can shift when the tree changes; fall back to the name.
        by_name = fresh.by_name(record.name) if record.name else []
        live = by_name[0] if by_name else None
    if live is None:
        return {"ok": False, "stale": True, "reason": f"element #{n} ({record.describe()}) is gone"}
    moved = abs(live.cx - record.cx) > tolerance_px or abs(live.cy - record.cy) > tolerance_px
    renamed = _norm_name(live.name) != _norm_name(record.name)
    role_changed = live.role != record.role
    if moved or renamed or role_changed or not live.enabled:
        why = []
        if moved:
            why.append(f"moved from {record.cx},{record.cy} to {live.cx},{live.cy}")
        if renamed:
            why.append(f"renamed {record.name!r} -> {live.name!r}")
        if role_changed:
            why.append(f"role changed {record.role} -> {live.role}")
        if not live.enabled:
            why.append("now disabled")
        return {"ok": False, "stale": True, "reason": "; ".join(why), "live": live.to_dict()}
    return {"ok": True, "stale": False, "live": live.to_dict(), "element": live}


def invoke_element(table: ElementTable, n: int) -> dict[str, Any]:
    """Invoke element ``n`` via its UIA Invoke pattern (no pointer involved).

    The element is re-resolved from the live tree by stored hwnd + index,
    then its Invoke pattern is called. Buttons and menu items respond;
    anything without the pattern reports honestly instead of faking a click.
    """
    auto = _auto()
    if auto is None:
        return {"ok": False, "error": "UIA (uiautomation package) is not available"}
    root = _root_for(table.hwnd, auto)
    if root is None:
        return {"ok": False, "error": "target window is gone"}
    # Re-walk to the n-th named element in table order.
    target = [None]
    counter = [0]

    def visit(ctrl, depth=0):
        if target[0] is not None or depth > 12:
            return
        try:
            has_name = bool(_clean(ctrl.Name))
            role = str(ctrl.ControlTypeName or "")
        except Exception:  # noqa: BLE001
            has_name, role = False, ""
        if has_name or role in ("ButtonControl", "EditControl", "DocumentControl"):
            try:
                r = ctrl.BoundingRectangle
                w, h = int(r.right) - int(r.left), int(r.bottom) - int(r.top)
                off = bool(ctrl.IsOffscreen)
            except Exception:  # noqa: BLE001
                w, h, off = 0, 0, True
            if w > 0 and h > 0 and not off:
                counter[0] += 1
                if counter[0] == n:
                    target[0] = ctrl
                    return
        try:
            children = ctrl.GetChildren() or []
        except Exception:  # noqa: BLE001
            children = []
        for child in children:
            visit(child, depth + 1)

    try:
        visit(root)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"element walk failed: {exc}"}
    ctrl = target[0]
    if ctrl is None:
        return {"ok": False, "stale": True, "error": f"element #{n} no longer exists"}
    try:
        pattern = ctrl.GetInvokePattern()
    except Exception as exc:  # noqa: BLE001
        pattern = None
        invoke_err = str(exc)
    else:
        invoke_err = ""
    if pattern is None:
        return {"ok": False, "error": f"element #{n} has no Invoke pattern ({invoke_err})"}
    try:
        pattern.Invoke()
        return {"ok": True, "invoked": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Invoke failed: {exc}"}
