"""How fast Rover speaks: one small persisted preference (words per minute).

Piper's ``length_scale`` is the inverse of speed: a scale of 165/rate keeps
"normal" at Piper's own default and slows or hurries the voice from there.
Only one knob exists, so a bad payload can never leave speech broken: numbers
outside 80-320 are clamped and anything that is not a number is refused.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

DEFAULT_RATE = 165
MIN_RATE = 80
MAX_RATE = 320
PREFS_FILENAME = "voice_prefs.json"


class VoicePrefsError(ValueError):
    """The payload is not a valid speaking-speed update."""


def clamp_rate(value: Any) -> int:
    """Clamp a numeric rate to the range every backend accepts."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise VoicePrefsError("rate must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise VoicePrefsError("rate must be a number") from exc
    if not math.isfinite(number):
        raise VoicePrefsError("rate must be a finite number")
    return int(max(MIN_RATE, min(MAX_RATE, round(number))))


def _default_rate() -> int:
    raw = (os.environ.get("ROVER_VOICE_RATE") or "").strip()
    if not raw:
        return DEFAULT_RATE
    try:
        return clamp_rate(raw)
    except VoicePrefsError:
        return DEFAULT_RATE


def prefs_path() -> Path:
    from core.config import config

    return config.data_dir / PREFS_FILENAME


def voice_prefs() -> dict[str, int]:
    """The saved speaking speed, or the Pydantic-free default."""
    rate = _default_rate()
    try:
        raw = json.loads(prefs_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict) and "rate" in raw:
        try:
            rate = clamp_rate(raw.get("rate"))
        except VoicePrefsError:
            pass
    return {"rate": rate}


def voice_rate() -> int:
    return int(voice_prefs()["rate"])


def parse_voice_prefs(payload: Any, base: dict[str, int] | None = None) -> dict[str, int]:
    """Validate an update; unknown keys are ignored, missing rate keeps the base."""
    if not isinstance(payload, dict):
        raise VoicePrefsError("prefs must be an object")
    merged = dict(base or voice_prefs())
    if "rate" in payload:
        merged["rate"] = clamp_rate(payload["rate"])
    return merged


def set_voice_prefs(payload: Any) -> dict[str, int]:
    """Validate, remember and persist. Raises VoicePrefsError on a bad payload."""
    merged = parse_voice_prefs(payload)
    path = prefs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(merged, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return merged


def length_scale_for(rate: int) -> float:
    """Piper speaks longer for a larger length_scale; 165 wpm is 1.0."""
    safe = clamp_rate(rate)
    return round(DEFAULT_RATE / float(safe), 4)


__all__ = [
    "DEFAULT_RATE",
    "MAX_RATE",
    "MIN_RATE",
    "VoicePrefsError",
    "clamp_rate",
    "length_scale_for",
    "parse_voice_prefs",
    "prefs_path",
    "set_voice_prefs",
    "voice_prefs",
    "voice_rate",
]
