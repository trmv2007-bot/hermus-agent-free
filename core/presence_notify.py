"""One voice for ROVER's floating presence.

The overlay is a small on-screen companion. Two rules shape this module:

* It only comes up when ROVER is actually doing something on the PC (watching
  the desktop) or when a background job finishes and the person asked to be
  told. Plain text chat never reveals it; the presence mirror sets state with
  reveal=False so the overlay stays hidden during ordinary conversation.
* It never reads raw answer text aloud. A spoken notice is a short summary
  (at most two sentences, a couple of hundred characters) with a few-word
  title above it in the bubble.
"""

from __future__ import annotations

import os
import re
import threading
from typing import Any

WAKE_TITLE_CHARS = 48
MAX_SPEECH_CHARS = 200
MAX_SPEECH_SENTENCES = 2
DONE_TTL_MS = 9000
AUTO_HIDE_GRACE_S = 1.5

#: Job kinds that are interactive or already have their own delivery path, so
#: the background "done" notice would be noise (or a duplicate spoken answer).
_NOTICE_SKIP_KINDS = frozenset(
    {
        "runtime.turn",
        "agent.chat",
        "voice.reply",
        "channel.reply",
        "pc.monitor",
    }
)

_KIND_TITLES = {
    "mission.start": "Mission finished",
    "agent.autonomous": "Task finished",
    "agent.general": "Task finished",
    "agent.computer": "Computer task finished",
    "swe.develop": "Code task finished",
    "research.deep": "Research finished",
    "subagent.delegate": "Sub-agent finished",
    "memory.sweep": "Memory cleanup finished",
    "web.crawl": "Crawl finished",
}

_CODE_FENCE = re.compile(r"```.*?(```|$)", re.S)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"(https?://|www\.)\S+", re.I)
_MD_LINE = re.compile(r"^\s{0,3}(#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)+", re.M)
_EMPHASIS = re.compile(r"[*_~]{1,3}")
_SPACE = re.compile(r"\s+")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")

_timer_lock = threading.Lock()
_hide_timer: threading.Timer | None = None


def _clip(value: Any, limit: int) -> str:
    text = _SPACE.sub(" ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def strip_markdown(text: Any) -> str:
    """Flatten the formatting an LLM answer carries into plain prose."""
    raw = str(text or "")
    if not raw.strip():
        return ""
    raw = _CODE_FENCE.sub(" ", raw)
    raw = _INLINE_CODE.sub(lambda m: m.group(1), raw)
    raw = _MD_LINK.sub(lambda m: m.group(1), raw)
    raw = _URL.sub(" ", raw)
    raw = _MD_LINE.sub(" ", raw)
    raw = _EMPHASIS.sub("", raw)
    raw = raw.replace("|", " ").replace("•", " ")
    return _SPACE.sub(" ", raw).strip()


def summarize_speech(text: Any, *, max_chars: int = MAX_SPEECH_CHARS, max_sentences: int = MAX_SPEECH_SENTENCES) -> str:
    """A short spoken/written summary: plain prose, at most two sentences.

    Used both for the bubble text and for what the overlay reads aloud. It
    never copies a long answer verbatim: the first sentence is kept whole when
    it fits, later sentences are added only while they fit the budget.
    """
    limit = max(24, int(max_chars))
    clean = strip_markdown(text)
    if not clean:
        return ""
    sentences = [part.strip() for part in _SENTENCE_BREAK.split(clean) if part.strip()]
    if not sentences:
        return ""
    out = ""
    for sentence in sentences[: max(1, int(max_sentences))]:
        candidate = f"{out} {sentence}".strip() if out else sentence
        if len(candidate) <= limit:
            out = candidate
            continue
        if not out:
            cut = sentence[: max(1, limit - 3)].rsplit(" ", 1)[0].rstrip(",;:-")
            if not cut:
                cut = sentence[: max(1, limit - 3)]
            return cut + "..."
        break
    return out


def overlay_should_stay() -> bool:
    """True while the overlay is doing a job and must not auto-hide.

    The PC monitor is the long-lived watcher; while it is active the character
    stays on screen so the person can see that ROVER is watching their PC.
    """
    try:
        from core.computer.monitor import get_pc_monitor

        if get_pc_monitor().status().get("active"):
            return True
    except Exception:
        pass
    return False


def ensure_overlay(base_url: str | None = None) -> dict[str, Any]:
    """Start the floating character when its runtime is installed and allowed.

    Never installs anything and never runs inside tests (a test must not spawn
    a desktop Electron process). Mirrors core.presence_pointer._ensure_visible.
    """
    if os.getenv("PYTEST_CURRENT_TEST"):
        return {"ok": False, "skipped": "test"}
    try:
        from core.presence_pointer import autostart_enabled

        if not autostart_enabled():
            return {"ok": False, "skipped": "autostart off"}
        from presence_app.shell import ensure_shell

        return ensure_shell(base_url)
    except Exception as exc:  # noqa: BLE001 - cosmetic helper, never raises
        return {"ok": False, "error": str(exc)[:160]}


def _clear_hide_timer() -> None:
    global _hide_timer
    with _timer_lock:
        if _hide_timer is not None:
            try:
                _hide_timer.cancel()
            except Exception:
                pass
            _hide_timer = None


def _schedule_hide(delay_s: float) -> None:
    global _hide_timer
    _clear_hide_timer()
    timer = threading.Timer(max(0.2, float(delay_s)), hide_overlay_if_idle)
    timer.daemon = True
    with _timer_lock:
        _hide_timer = timer
    timer.start()


def hide_overlay_if_idle(*, force: bool = False) -> dict[str, Any] | None:
    """Sleep the character once its bubble is gone and no watcher needs it.

    Skipped while the PC monitor is active, while a job turn is open, or while
    a bubble is still showing (unless force=True, used when monitoring stops).
    """
    try:
        from presence_app.bridge import get_presence_bridge

        bridge = get_presence_bridge()
        snap = bridge.snapshot()
        if not force:
            if snap.get("say"):
                return snap
            if snap.get("turn_active"):
                return snap
            if overlay_should_stay():
                return snap
        else:
            if overlay_should_stay() or snap.get("turn_active"):
                return snap
        return bridge.hide()
    except Exception:
        return None


def notify_done(
    title: str,
    text: str,
    *,
    speak: bool = True,
    speak_text: str | None = None,
    ttl_ms: int | None = None,
    source: str = "task",
    reveal: bool = True,
    publish: bool = True,
) -> dict[str, Any] | None:
    """Tell the person a background job finished: bubble title + short summary.

    The overlay wakes (or is launched when allowed), shows a few-word headline
    and a one-or-two-sentence summary, and - when speak=True - the renderer
    reads that summary aloud. Returns the bridge snapshot, or None when there
    was nothing worth saying.
    """
    clean_title = _clip(title, WAKE_TITLE_CHARS)
    summary = summarize_speech(text)
    spoken = summarize_speech(speak_text) if speak_text else summary
    if not summary and not spoken:
        return None
    if not clean_title:
        clean_title = "Done"
    ttl = int(ttl_ms or DONE_TTL_MS)
    # Give a longer summary a little longer on screen, like a subtitle.
    ttl = max(ttl, min(20000, ttl + max(0, len(summary) - 60) * 90))

    should_stay = overlay_should_stay()
    if reveal and not should_stay:
        ensure_overlay()
    try:
        from presence_app.bridge import PresencePayloadError, get_presence_bridge

        bridge = get_presence_bridge()
        if reveal:
            try:
                bridge.set_state("speaking", ttl_ms=ttl, rationale=clean_title, reveal=True)
            except Exception:
                pass
        try:
            snapshot = bridge.say(spoken or summary, ttl_ms=ttl, source=source, title=clean_title, speak=bool(speak))
        except PresencePayloadError:
            snapshot = bridge.say(spoken or summary, ttl_ms=ttl, source=source)
    except Exception:
        return None

    if publish:
        try:
            from core.dashboard_events import dashboard_event_bus

            dashboard_event_bus.publish(
                "rover_notice",
                {
                    "title": clean_title,
                    "text": summary,
                    "spoken": spoken if speak else "",
                    "speak": bool(speak),
                    "source": str(source or "task")[:32],
                },
            )
        except Exception:
            pass

    if reveal and not should_stay and not overlay_should_stay():
        _schedule_hide(ttl / 1000.0 + AUTO_HIDE_GRACE_S)
    return snapshot


def _extract_job_text(job: Any, status: str) -> str:
    result = getattr(job, "result", None)
    if isinstance(result, dict):
        for key in ("response", "answer", "summary", "message", "text", "result"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for key in ("computer_task", "chat", "speech"):
            nested = result.get(key)
            if isinstance(nested, dict):
                for inner in ("result", "response", "answer", "detail", "error"):
                    value = nested.get(inner)
                    if isinstance(value, str) and value.strip():
                        return value
    error = str(getattr(job, "error", "") or (result.get("error") if isinstance(result, dict) else "") or "")
    if error.strip():
        return error
    if status == "failed":
        return "The background job failed. Open Room to see the details."
    return "Finished."


def _job_title(job: Any, status: str) -> str:
    kind = str(getattr(job, "kind", "") or "job")
    payload = getattr(job, "payload", None)
    payload = payload if isinstance(payload, dict) else {}
    goal = ""
    for key in ("objective", "task", "goal", "title", "question", "query", "prompt", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            goal = value.strip()
            break
    label = _KIND_TITLES.get(kind, "Task finished" if status != "failed" else "Task failed")
    if status == "failed" and not label.lower().startswith(("fail", "error")):
        label = label.replace("finished", "failed")
    goal_part = _clip(goal, 30)
    if not goal_part:
        return label
    return _clip(f"{label}: {goal_part}", WAKE_TITLE_CHARS)


def notify_job_done(job: Any) -> dict[str, Any] | None:
    """Completion notice for a background job from the gateway queue.

    Interactive chat turns and cancelled jobs stay silent; everything else
    gets a short bubble + spoken summary so a person who went back to their
    PC hears that ROVER is done. Never raises.
    """
    try:
        status = str(getattr(job, "status", "") or "")
        kind = str(getattr(job, "kind", "") or "")
        if kind in _NOTICE_SKIP_KINDS or status == "cancelled":
            return None
        if status not in ("done", "failed"):
            return None
        result = getattr(job, "result", None)
        if isinstance(result, dict) and str(result.get("provider") or "") == "pc_monitor":
            # Monitor start/stop answers already show in the overlay and Room;
            # never announce them again as a finished task.
            return None
        text = _extract_job_text(job, status)
        if not text.strip():
            return None
        return notify_done(_job_title(job, status), text, speak=True, source="job")
    except Exception:
        return None


__all__ = [
    "AUTO_HIDE_GRACE_S",
    "DONE_TTL_MS",
    "MAX_SPEECH_CHARS",
    "MAX_SPEECH_SENTENCES",
    "ensure_overlay",
    "hide_overlay_if_idle",
    "notify_done",
    "notify_job_done",
    "overlay_should_stay",
    "strip_markdown",
    "summarize_speech",
]
