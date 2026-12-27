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
import time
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

# PC interaction tracking: the overlay is revealed only while ROVER is actively
# doing something on the person's PC. A nested begin/end pair ("a computer task
# is running") holds it open with no deadline; one-shot reveals ("pointing at a
# control", "talking about a window", "took the pointer") hold it until a short
# deadline. Plain chat never touches either.
_interaction_lock = threading.Lock()
_interaction_depth = 0
_interaction_deadline = 0.0  # time.monotonic() seconds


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


def _monitor_active() -> bool:
    try:
        from core.computer.monitor import get_pc_monitor

        return bool(get_pc_monitor().status().get("active"))
    except Exception:
        return False


def interaction_held() -> bool:
    """True while a nested PC interaction (a running computer task) is open."""
    with _interaction_lock:
        return _interaction_depth > 0


def interaction_active() -> bool:
    """True while ROVER is interacting with the PC (task or fresh one-shot reveal)."""
    with _interaction_lock:
        return _interaction_depth > 0 or time.monotonic() < _interaction_deadline


def _interaction_remaining_s() -> float:
    with _interaction_lock:
        if _interaction_depth > 0:
            return 0.0
        return max(0.0, _interaction_deadline - time.monotonic())


def overlay_should_stay() -> bool:
    """True while the overlay is doing a job and must not auto-hide.

    Two things keep the character on screen: the PC monitor watching the
    desktop, and an active PC interaction (a computer task, pointing, the
    cursor takeover, or a bubble just spoken about a window). Plain chat and
    idle time keep it hidden.
    """
    return _monitor_active() or interaction_active()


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


def reset_interactions() -> None:
    """Forget every interaction hold (tests and a clean demo run)."""
    global _interaction_depth, _interaction_deadline
    with _interaction_lock:
        _interaction_depth = 0
        _interaction_deadline = 0.0
    _clear_hide_timer()


def _reveal_overlay(reason: str = "") -> None:
    """Bring the overlay up now for a real PC interaction (never for plain chat)."""
    ensure_overlay()
    try:
        from presence_app.bridge import get_presence_bridge

        get_presence_bridge().set_state("acting", rationale=(reason or "working on your PC")[:80], reveal=True)
    except Exception:
        pass


def begin_interaction(reason: str = "working on your PC") -> None:
    """Open a PC interaction. While any is open the overlay stays visible."""
    global _interaction_depth
    with _interaction_lock:
        _interaction_depth += 1
    _clear_hide_timer()
    _reveal_overlay(reason)


def end_interaction(reason: str = "") -> None:
    """Close a PC interaction; once the last one ends, the overlay may hide."""
    global _interaction_depth
    with _interaction_lock:
        _interaction_depth = max(0, _interaction_depth - 1)
        remaining = _interaction_depth
    if remaining == 0:
        hide_overlay_if_idle()


def reveal_interaction(reason: str = "", ttl_s: float = 4.0) -> None:
    """Show the overlay for a short one-shot PC interaction and hide it afterwards."""
    global _interaction_deadline
    try:
        ttl = max(0.2, float(ttl_s))
    except (TypeError, ValueError):
        ttl = 4.0
    now = time.monotonic()
    with _interaction_lock:
        _interaction_deadline = max(_interaction_deadline, now + ttl)
        held = _interaction_depth > 0
        remaining = max(0.0, _interaction_deadline - now)
    _reveal_overlay(reason)
    if not held:
        _schedule_hide(remaining + AUTO_HIDE_GRACE_S)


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
    if os.getenv("PYTEST_CURRENT_TEST"):
        # Never leave a real timer thread behind in a test process; a test that
        # wants to observe scheduling monkeypatches this function instead.
        return
    _clear_hide_timer()
    timer = threading.Timer(max(0.2, float(delay_s)), hide_overlay_if_idle)
    timer.daemon = True
    with _timer_lock:
        _hide_timer = timer
    timer.start()


def _say_remaining_s(say: Any) -> float:
    """Seconds until a bubble expires; 0 when it carries no usable deadline."""
    if not isinstance(say, dict):
        return 0.0
    try:
        expires = float(say.get("expires_at") or 0)
    except (TypeError, ValueError):
        expires = 0.0
    if expires > 0:
        return max(0.0, expires - time.time())
    try:
        ttl_ms = float(say.get("ttl_ms") or 0)
    except (TypeError, ValueError):
        ttl_ms = 0.0
    return ttl_ms / 1000.0 if ttl_ms > 0 else 0.0


def hide_overlay_if_idle(*, force: bool = False) -> dict[str, Any] | None:
    """Sleep the character once its bubble is gone and no watcher needs it.

    Skipped while the PC monitor is active, while a computer task or other PC
    interaction is running, while a job turn is open, or while a bubble is
    still showing (unless force=True, used when monitoring stops). When a live
    bubble or a short one-shot reveal is the only thing holding it, the hide is
    re-scheduled for when that ends instead of being dropped.
    """
    try:
        from presence_app.bridge import get_presence_bridge

        bridge = get_presence_bridge()
        snap = bridge.snapshot()
        if not force:
            if snap.get("say"):
                remaining = _say_remaining_s(snap.get("say"))
                _schedule_hide((remaining if remaining > 0 else 0.2) + AUTO_HIDE_GRACE_S)
                return snap
            if snap.get("turn_active"):
                return snap
            if overlay_should_stay():
                if not interaction_held():
                    remaining = _interaction_remaining_s()
                    if remaining > 0:
                        _schedule_hide(remaining + AUTO_HIDE_GRACE_S)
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
    return _extract_result_text(
        getattr(job, "result", None),
        status,
        str(getattr(job, "error", "") or ""),
    )


def _computer_task_text(computer: dict) -> str:
    """One readable line for a finished ComputerAgent result (never "SUCCESS")."""
    for inner in ("summary", "message", "response", "answer", "detail", "text", "error"):
        value = computer.get(inner)
        if isinstance(value, str) and value.strip():
            return value
    failure = computer.get("failure")
    if isinstance(failure, dict):
        for inner in ("reason", "message", "detail", "error", "diagnosis"):
            value = failure.get(inner)
            if isinstance(value, str) and value.strip():
                return value
    value = computer.get("result")
    if isinstance(value, str) and value.strip() and value.strip().upper() not in ("SUCCESS", "FAILURE"):
        return value
    if computer.get("success") is False:
        return "I couldn't finish the computer task. Open Room to see the details."
    task_text = computer.get("task")
    if isinstance(task_text, str) and task_text.strip():
        return "Finished: " + _clip(task_text, 80)
    return ""


def _extract_result_text(result: Any, status: str = "done", error: str = "") -> str:
    if isinstance(result, dict):
        for key in ("response", "answer", "summary", "message", "text", "result"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                if key == "result" and value.strip().upper() in ("SUCCESS", "FAILURE"):
                    # The computer agent's outcome word, not a sentence to show.
                    continue
                return value
        nested = result.get("computer_task")
        if isinstance(nested, dict):
            text = _computer_task_text(nested)
            if text:
                return text
        if isinstance(result.get("failure"), dict) or ("success" in result and isinstance(result.get("task"), str)):
            text = _computer_task_text(result)
            if text:
                return text
        for key in ("chat", "speech"):
            nested = result.get(key)
            if isinstance(nested, dict):
                for inner in ("result", "response", "answer", "detail", "error"):
                    value = nested.get(inner)
                    if isinstance(value, str) and value.strip():
                        return value
    error = str(error or (result.get("error") if isinstance(result, dict) else "") or "")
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


def notify_computer_result(result: Any, *, task: str = "") -> dict[str, Any] | None:
    """Done popup for a computer task started outside the job queue.

    The dashboard's /computer/run, /computer/resume and an approved-request retry
    start ComputerAgent in a bare thread, so no queue job exists to announce
    them. Dry runs stay silent. Never raises.
    """
    try:
        if not isinstance(result, dict):
            return None
        ok = result.get("success") is not False
        status = "done" if ok else "failed"
        task_text = str(task or result.get("task") or "").strip()
        label = "Computer task finished" if ok else "Computer task failed"
        title = _clip(f"{label}: {_clip(task_text, 30)}", WAKE_TITLE_CHARS) if task_text else label
        text = _extract_result_text(result, status, str(result.get("error") or ""))
        if not text.strip():
            return None
        return notify_done(title, text, speak=True, source="job")
    except Exception:
        return None


__all__ = [
    "AUTO_HIDE_GRACE_S",
    "DONE_TTL_MS",
    "MAX_SPEECH_CHARS",
    "MAX_SPEECH_SENTENCES",
    "begin_interaction",
    "end_interaction",
    "ensure_overlay",
    "hide_overlay_if_idle",
    "interaction_active",
    "interaction_held",
    "notify_computer_result",
    "notify_done",
    "notify_job_done",
    "overlay_should_stay",
    "reset_interactions",
    "reveal_interaction",
    "strip_markdown",
    "summarize_speech",
]
