"""Computer-control tools exposed to the agent via ToolGateway (§14).

These are the only agent-facing computer entry points. Every action honours the
honest capability check: if real control (pyautogui/pygetwindow) is unavailable and
the caller did not explicitly pass ``allow_dry_run``, the action returns
``{ok: False, error: 'computer_control_unavailable', reason}`` — it never silently
pretends a dry-run fallback is real success. Explicit ``allow_dry_run=True`` is the
offline audit/test mode.

``computer_capability`` reports the truthful availability state so the autonomy
layer can decline up front rather than act blind.
"""

from __future__ import annotations

from typing import Any

from core.turn_origin import pointer_refusal, pointer_refusal_result

from .controller import ComputerActionController, detect_computer_capability
from .recorder import ImageGrabSource

# action -> (controller method, required keys); optional keys are passed through
# when present. ``expect`` names the window a keystroke is allowed to land in.
_ACTIONS = {
    "move_mouse": ("move_mouse", ["x", "y"]),
    "click": ("click", ["x", "y"]),
    "double_click": ("double_click", ["x", "y"]),
    "right_click": ("right_click", ["x", "y"]),
    "scroll": ("scroll", ["amount"]),
    "type": ("type_text", ["text"]),
    "press_key": ("press_key", ["key"]),
    "hotkey": ("hotkey", ["keys"]),
    "open_application": ("open_application", ["name"]),
    "close_application": ("close_application", ["name"]),
    "focus_window": ("focus_window", ["name"]),
    "find_on_screen": ("find_on_screen", ["target"]),
    # UIA element grounding first (exact, free), vision fallback second.
    "click_target": ("click_target", ["target"]),
}

_OPTIONAL_ARGS = {
    "scroll": ["x", "y"],
    "type": ["interval", "expect", "expect_pid"],
    "press_key": ["expect", "expect_pid"],
    "hotkey": ["expect", "expect_pid"],
    "open_application": ["path"],
}

# The model knows these words from every other desktop tool; accept them once,
# at the boundary, instead of teaching it this tool's private spelling.
_ACTION_ALIASES = {
    "move_mouse": {"x": ("x", "left", "x_pos"), "y": ("y", "top", "y_pos")},
    "click": {"x": ("x", "left", "x_pos"), "y": ("y", "top", "y_pos")},
    "double_click": {"x": ("x", "left", "x_pos"), "y": ("y", "top", "y_pos")},
    "right_click": {"x": ("x", "left", "x_pos"), "y": ("y", "top", "y_pos")},
    "scroll": {"amount": ("amount", "delta", "clicks", "lines")},
    "type": {"text": ("text", "content", "string", "message")},
    "press_key": {"key": ("key", "key_name", "shortcut", "hotkey")},
    "hotkey": {"keys": ("keys", "key", "shortcut", "chord", "combination", "hotkey")},
    "open_application": {
        "name": ("name", "application", "app", "program", "target"),
        "path": ("path", "file_path", "file"),
    },
    "close_application": {
        "name": ("name", "application", "app", "program", "window", "title", "target"),
    },
    "focus_window": {
        "name": ("name", "application", "app", "program", "window", "title", "target"),
    },
    "find_on_screen": {"target": ("target", "text", "query", "needle")},
    "click_target": {"target": ("target", "text", "query", "needle", "element", "label")},
}


def _normalise_args(action: str, supplied: dict[str, Any]) -> dict[str, Any]:
    """Map the obvious target aliases onto the action's canonical keys."""
    out = dict(supplied)
    for key, aliases in _ACTION_ALIASES.get(action, {}).items():
        if out.get(key) is not None:
            continue
        for alias in aliases:
            if out.get(alias) is not None:
                out[key] = out[alias]
                break
    return out


# A keystroke goes to the window this process opened or focused, not to whatever
# happens to be in front. The controller is rebuilt per call, so remember the
# target here and pass it as ``expect`` to the next keyboard action; the
# controller still refuses if the live foreground does not match it.
_LAST_EXPECTED_WINDOW: dict[str, Any] = {}


def _tool_def(name: str, desc: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": params}}


def register_computer_tools(registry) -> None:
    def computer_capability() -> dict[str, Any]:
        return detect_computer_capability()

    def computer_action(action: str, args: dict[str, Any] | None = None, allow_dry_run: bool = False) -> dict[str, Any]:
        if action not in _ACTIONS:
            return {
                "ok": False,
                "error": "unknown_computer_action",
                "reason": f"unknown action '{action}' (choose {sorted(_ACTIONS)})",
            }
        # Whoever asked may not be the person at this PC. The origin of the turn
        # decides, before the controller is built or the pointer is touched.
        refusal = pointer_refusal("computer_action", {"action": action})
        if refusal is not None:
            return pointer_refusal_result(action)
        method_name, schema = _ACTIONS[action]
        if args is not None and not isinstance(args, dict):
            return {
                "ok": False,
                "error": "invalid_args",
                "reason": f"action '{action}' expects args to be an object, received {type(args).__name__}",
            }
        supplied = _normalise_args(action, args or {})
        if action in ("type", "press_key", "hotkey") and supplied.get("expect") is None:
            remembered = str(_LAST_EXPECTED_WINDOW.get("name") or "").strip()
            if remembered:
                supplied["expect"] = remembered
                if supplied.get("expect_pid") is None and _LAST_EXPECTED_WINDOW.get("pid"):
                    supplied["expect_pid"] = _LAST_EXPECTED_WINDOW["pid"]
        missing = [key for key in schema if supplied.get(key) is None]
        if missing:
            received = sorted(str(key) for key in supplied)
            return {
                "ok": False,
                "error": "missing_args",
                "reason": f"action '{action}' requires {schema}; missing {missing}; received {received}",
                "action": action,
                "required": list(schema),
                "missing": missing,
                "received": received,
            }
        kwargs = {key: supplied.get(key) for key in schema}
        for key in _OPTIONAL_ARGS.get(action, []):
            if supplied.get(key) is not None:
                kwargs[key] = supplied[key]
        ctl = ComputerActionController()
        # click_target's vision fallback needs a frame; UIA hits never capture.
        if getattr(ctl, "frame_provider", None) is None:
            ctl.frame_provider = ImageGrabSource().capture
        cap = ctl.backend_capability()
        if not cap["available"] and not bool(allow_dry_run):
            return {"ok": False, "error": "computer_control_unavailable", "reason": cap["reason"], "capability": cap}
        method = getattr(ctl, method_name)
        if method_name == "hotkey":
            result = method(*tuple(kwargs.pop("keys")), **kwargs)
        else:
            result = method(**kwargs)
        result = dict(result or {})
        result["allow_dry_run"] = bool(allow_dry_run)
        if action in ("open_application", "focus_window") and result.get("ok"):
            target = getattr(ctl, "expected_window", None) or {}
            if target.get("name"):
                _LAST_EXPECTED_WINDOW.clear()
                _LAST_EXPECTED_WINDOW.update({"name": str(target["name"]), "pid": target.get("pid")})
        elif action == "close_application" and result.get("ok"):
            _LAST_EXPECTED_WINDOW.clear()
        return result

    registry.register(
        "computer_capability",
        computer_capability,
        _tool_def(
            "computer_capability",
            "Report whether real computer control is available (pyautogui + display) vs "
            "dry-run only, with an exact reason. Returns {available, dry_run_only, reason, backends}.",
            {"type": "object", "properties": {}},
        ),
        source="core.computer",
    )

    registry.register(
        "computer_action",
        computer_action,
        _tool_def(
            "computer_action",
            "Operate the person's live, visible desktop (their real windows and apps): "
            "open_application (for example notepad; open_application('chrome') launches the "
            "person's normal browser, NOT Rover's built-in hidden browser_* page), "
            "close_application, focus_window, type, press_key, hotkey, click, move_mouse, "
            "find_on_screen or click_target (locate a named control via the accessibility "
            "tree first, then click it; vision is only the fallback). "
            "This is the tool that changes what is visible on screen. Returns "
            "computer_control_unavailable with a reason when real control is unavailable "
            "(pass allow_dry_run=True only for offline audit/testing).",
            {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": sorted(_ACTIONS)},
                    "args": {"type": "object"},
                    "allow_dry_run": {"type": "boolean", "default": False},
                },
                "required": ["action"],
            },
        ),
        source="core.computer",
    )
