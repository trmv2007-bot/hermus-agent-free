"""Persistent PC monitor: ROVER keeps an eye on the desktop and the machine.

"Monitor my PC" is not a one-shot screen scan. It starts a background loop that

* samples the screen every ~1.5 s and only asks a vision model about frames
  that actually changed (debounced, capped calls per minute, backing off to
  telemetry-only when no vision model / quota is available). A local Ollama
  vision model is preferred; when none is installed the configured/pinned
  vision model from the model catalog is used, with the window, process and
  system-health context in the prompt so the description knows what it sees,
* samples system health (CPU, memory, disk) every few seconds and raises
  rate-limited alerts over the thresholds,
* keeps the floating overlay on screen while it is watching and posts short
  observations/alerts to the Room feed (pc_monitor events), plus suggestions
  that never act on their own.

The active flag is persisted so a gateway restart resumes watching.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .frame_sampler import _image_diff

DEFAULT_SAMPLE_INTERVAL_S = 1.5
DEFAULT_CHANGE_THRESHOLD = 0.02
DEFAULT_VISION_MIN_INTERVAL_S = 8.0
DEFAULT_VISION_MAX_PER_MINUTE = 6
DEFAULT_TELEMETRY_INTERVAL_S = 5.0
DEFAULT_ALERT_COOLDOWN_S = 120.0
DEFAULT_VISION_BACKOFF_S = 60.0
#: Longer pause after a rate-limited vision call (free cloud tiers hit this).
RATE_LIMIT_BACKOFF_S = 300.0
_RATE_LIMIT_RE = re.compile(r"rate.?limit|429|too many requests|quota", re.I)

DEFAULT_THRESHOLDS = {
    "cpu_percent": 90.0,
    "memory_percent": 92.0,
    "disk_percent": 95.0,
}

_METRIC_LABELS = {
    "cpu_percent": ("CPU", "cpu", "Close a heavy app or two to bring CPU below {limit:.0f} percent."),
    "memory_percent": ("Memory", "memory", "Close unused apps or browser tabs to free memory."),
    "disk_percent": ("Disk", "disk", "Free some disk space on C: - it is nearly full."),
}

VISION_PROMPT = (
    "You are ROVER, quietly watching the user's desktop. In one short sentence say what is "
    "on screen and what the person seems to be doing. Mention any dialog, error, notification "
    "or anything that needs attention. Plain text only, no markdown, no lists."
)

_ATTENTION_RE = re.compile(r"\b(dialog|popup|pop-up|error|failed|failure|warning|alert|prompt|update|permission|denied|crash|exception)\b", re.I)
_WS = re.compile(r"\s+")


def _default_persist_path() -> Path:
    try:
        from core.config import config

        return Path(config.data_dir) / "pc_monitor.json"
    except Exception:
        return Path(__file__).resolve().parents[2] / "data" / "pc_monitor.json"


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat()


def _clean_text(value: Any, limit: int = 400) -> str:
    return _WS.sub(" ", str(value or "")).strip()[:limit]


class _ScreenGrab:
    """Lazy screen capture via the recorder's ImageGrab source."""

    def __init__(self) -> None:
        self._source: Any = None

    def capture(self) -> Any:
        try:
            if self._source is None:
                from .recorder import ImageGrabSource

                self._source = ImageGrabSource()
            return self._source.capture()
        except Exception:
            return None


def _process_name(pid: Any) -> str:
    """Best-effort process name for a window pid (empty on any failure)."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return ""
    try:
        import psutil

        return _clean_text(psutil.Process(pid_int).name(), 60)
    except Exception:
        return ""


def _cloud_vision_target() -> str:
    """The configured vision model ref: pinned preference first, else best catalog row."""
    try:
        from core.models import get_model_gateway

        try:
            provider, model = get_model_gateway().resolve_model("vision", required=["vision"])
            if model:
                name = str(model)
                return name if "/" in name or not provider else f"{provider}/{name}"
        except Exception:
            pass
    except Exception:
        pass
    try:
        from tools.vision import cloud_vision_models

        rows = cloud_vision_models()
        if rows:
            return str(rows[0]["ref"])
    except Exception:
        pass
    return ""


class _ScreenVision:
    """Screen-vision seam: local Ollama vision model first, else the configured vision model.

    The probe is cached (CHECK_TTL_S): it can be slow, so only the monitor
    thread calls :meth:`available`; status requests never wait on it.
    """

    CHECK_TTL_S = 120.0

    def __init__(self, model: str | None = None, ttl_s: float = CHECK_TTL_S, allow_cloud: bool = True) -> None:
        self._model_name = model
        self._ttl_s = max(0.0, float(ttl_s))
        self._allow_cloud = bool(allow_cloud)
        self._model: Any = None
        self._checked_at: float | None = None
        self._available = False
        self._mode = "telemetry-only"
        self._target = ""

    @property
    def mode(self) -> str:
        return self._mode if self._available else "telemetry-only"

    @property
    def target(self) -> str:
        return self._target

    def available(self) -> bool:
        # Once a working model is chosen it is kept: re-resolving hits the
        # model catalog (seconds) every TTL, and the monitor thread should not
        # stall on that. A cloud call that fails is retried after the monitor
        # backoff; the seam itself never drops a reachable target.
        if self._available and self._model is not None and self._target:
            return True
        now = time.monotonic()
        if self._checked_at is None or now - self._checked_at > self._ttl_s:
            self._checked_at = now
            self._model = None
            self._available = False
            self._mode = "telemetry-only"
            self._target = ""
            try:
                from .video_analyzer import OllamaVisionModel
                from tools.vision import local_vision_models

                if self._model_name is not None:
                    ref = str(self._model_name)
                    is_cloud = "/" in ref and not ref.startswith("ollama/")
                    self._model = OllamaVisionModel(ref, provider=None if is_cloud else "ollama")
                    self._available = True
                    self._mode = "cloud-vision" if is_cloud else "local-vision"
                    self._target = ref
                else:
                    local = local_vision_models()
                    if local:
                        self._model = OllamaVisionModel(local[0], provider="ollama")
                        self._available = True
                        self._mode = "local-vision"
                        self._target = local[0]
                    elif self._allow_cloud:
                        target = _cloud_vision_target()
                        if target:
                            self._model = OllamaVisionModel(target, provider=None)
                            self._available = True
                            self._mode = "cloud-vision"
                            self._target = target
            except Exception:
                self._available = False
                self._model = None
                self._mode = "telemetry-only"
                self._target = ""
        return self._available

    def describe(self, frame: Any, prompt: str) -> dict[str, Any]:
        if not self.available() or self._model is None:
            return {"available": False, "text": "", "error": "no vision model available"}
        try:
            response = self._model(frame, prompt) or {}
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "text": "", "error": f"{type(exc).__name__}: {exc}"[:160]}
        if not response.get("success"):
            return {"available": False, "text": "", "error": str(response.get("error") or "vision call failed")[:160]}
        text = _clean_text(response.get("description") or response.get("text") or "")
        return {"available": True, "text": text, "mode": self.mode, "target": self._target}


#: Backwards-compatible name for callers that imported the earlier seam.
_LocalVision = _ScreenVision


def default_telemetry() -> dict[str, Any]:
    """One system-health sample: CPU, memory, disk (psutil when installed)."""
    try:
        from .resources import get_resource_monitor

        raw = get_resource_monitor().sample() or {}
    except Exception:
        return {}
    out: dict[str, Any] = {}
    cpu = raw.get("system_cpu_percent")
    if isinstance(cpu, (int, float)):
        out["cpu_percent"] = round(float(cpu), 1)
    memory = raw.get("system_memory") or {}
    if isinstance(memory, dict) and isinstance(memory.get("used_percent"), (int, float)):
        out["memory_percent"] = round(float(memory["used_percent"]), 1)
        if isinstance(memory.get("available"), (int, float)):
            out["memory_available_bytes"] = int(memory["available"])
    disk = raw.get("disk") or {}
    if isinstance(disk, dict) and isinstance(disk.get("used_percent"), (int, float)):
        out["disk_percent"] = round(float(disk["used_percent"]), 1)
        if isinstance(disk.get("free_bytes"), (int, float)):
            out["disk_free_bytes"] = int(disk["free_bytes"])
    out["ts"] = _iso_now()
    return out


def default_foreground() -> dict[str, Any]:
    try:
        from .window_manager import default_window_manager

        result = default_window_manager().foreground() or {}
        return {
            "ok": bool(result.get("ok", True)),
            "title": _clean_text(result.get("title") or "", 120),
            "hwnd": result.get("hwnd"),
            "pid": result.get("pid"),
            "dry_run": bool(result.get("dry_run")),
        }
    except Exception:
        return {"ok": False, "title": "", "hwnd": None, "pid": None, "dry_run": True}


class PcMonitor:
    """Background watcher thread with injectable seams (easy to test)."""

    def __init__(
        self,
        *,
        sampler: Callable[[], Any] | Any | None = None,
        vision: Callable[[Any, str], dict[str, Any]] | Any | None = None,
        telemetry: Callable[[], dict[str, Any]] | None = None,
        window: Callable[[], dict[str, Any]] | None = None,
        publish: Callable[[str, dict[str, Any]], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        persist_path: str | Path | None = None,
        sample_interval: float = DEFAULT_SAMPLE_INTERVAL_S,
        change_threshold: float = DEFAULT_CHANGE_THRESHOLD,
        vision_min_interval: float = DEFAULT_VISION_MIN_INTERVAL_S,
        vision_max_per_minute: int = DEFAULT_VISION_MAX_PER_MINUTE,
        telemetry_interval: float = DEFAULT_TELEMETRY_INTERVAL_S,
        alert_cooldown: float = DEFAULT_ALERT_COOLDOWN_S,
        vision_backoff: float = DEFAULT_VISION_BACKOFF_S,
        thresholds: dict[str, float] | None = None,
        allow_cloud_vision: bool = True,
    ) -> None:
        self._sampler = sampler if sampler is not None else _ScreenGrab()
        self._vision = vision if vision is not None else _ScreenVision(allow_cloud=bool(allow_cloud_vision))
        self._telemetry = telemetry if telemetry is not None else default_telemetry
        self._window = window if window is not None else default_foreground
        self._publish_fn = publish
        self._clock = clock
        self._persist_path = Path(persist_path) if persist_path is not None else None
        self._sample_interval = max(0.05, float(sample_interval))
        self._change_threshold = max(0.0, min(1.0, float(change_threshold)))
        self._vision_min_interval = max(0.0, float(vision_min_interval))
        self._vision_max_per_minute = max(0, int(vision_max_per_minute))
        self._telemetry_interval = max(0.05, float(telemetry_interval))
        self._alert_cooldown = max(0.0, float(alert_cooldown))
        self._vision_backoff = max(0.0, float(vision_backoff))
        self._thresholds = dict(DEFAULT_THRESHOLDS)
        if thresholds:
            self._thresholds.update({k: float(v) for k, v in thresholds.items() if isinstance(v, (int, float))})

        self._lock = threading.RLock()
        self._active = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._starting = False
        self._skip_first_diff = False
        self._started_at: str | None = None
        self._started_mono: float | None = None
        self._saved_started_at: str | None = None

        self._prev_frame: Any = None
        self._last_diff = 0.0
        self._last_observation: dict[str, Any] | None = None
        self._observations: deque[dict[str, Any]] = deque(maxlen=8)

        self._last_vision_at = float("-inf")
        self._vision_times: deque[float] = deque(maxlen=64)
        self._vision_backoff_until = float("-inf")
        self._vision_disabled_reason = ""
        self._vision_mode = "disabled" if self._vision is None else "unknown"

        self._last_telemetry_at = float("-inf")
        self._last_telemetry: dict[str, Any] = {}
        self._last_alert_at: dict[str, float] = {}
        self._alerts: deque[dict[str, Any]] = deque(maxlen=10)
        self._suggestions: deque[dict[str, Any]] = deque(maxlen=6)

        self._samples = 0
        self._frames_changed = 0
        self._vision_calls = 0
        self._vision_failures = 0
        self._last_window: dict[str, Any] = {}
        self._last_error = ""

    # ------------------------------------------------------------------ helpers
    def _now_iso(self) -> str:
        return _iso_now()

    def _publish(self, event_type: str, data: dict[str, Any]) -> None:
        try:
            if self._publish_fn is not None:
                self._publish_fn(event_type, data)
                return
            from core.dashboard_events import dashboard_event_bus

            dashboard_event_bus.publish(event_type, data)
        except Exception:
            pass

    def _path(self) -> Path:
        return self._persist_path if self._persist_path is not None else _default_persist_path()

    def _save_state(self) -> None:
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "active": bool(self._active),
                "started_at": self._started_at,
                "updated_at": self._now_iso(),
                "alert_cooldowns": self._alert_cooldowns_left(),
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
        except Exception:
            pass

    def saved_state(self) -> dict[str, Any]:
        try:
            path = self._path()
            if not path.exists():
                return {}
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _alert_cooldowns_left(self) -> dict[str, float]:
        """Seconds of alert cooldown still running per metric (persisted)."""
        if self._alert_cooldown <= 0:
            return {}
        now = self._clock()
        left: dict[str, float] = {}
        for key, last in self._last_alert_at.items():
            remaining = self._alert_cooldown - (now - float(last))
            if remaining > 0:
                left[str(key)] = round(remaining, 3)
        return left

    def _note_error(self, message: str) -> None:
        self._last_error = _clean_text(message, 200)

    def _grab(self) -> Any:
        try:
            capture = getattr(self._sampler, "capture", None)
            if callable(capture):
                return capture()
            if callable(self._sampler):
                return self._sampler()
        except Exception as exc:  # noqa: BLE001
            self._note_error(f"screen capture failed: {exc}")
        return None

    def _foreground(self) -> dict[str, Any]:
        try:
            result = self._window() or {}
            if isinstance(result, dict):
                return result
        except Exception:
            pass
        return {}

    def _add_suggestion(self, text: str, *, reason: str = "") -> None:
        clean = _clean_text(text, 160)
        if not clean:
            return
        with self._lock:
            if any(item.get("text") == clean for item in self._suggestions):
                return
            entry = {"ts": self._now_iso(), "text": clean, "reason": _clean_text(reason, 40)}
            self._suggestions.append(entry)
        self._publish("pc_monitor", {"event": "suggestion", "active": True, **entry})

    # ------------------------------------------------------------------ control
    def start(self, *, resumed: bool = False) -> dict[str, Any]:
        """Start watching (idempotent). Returns the monitor status."""
        with self._lock:
            if self._starting or (self._active and self._thread is not None and self._thread.is_alive()):
                return {**self._status_locked(), "already": True}
            self._starting = True
            stop = threading.Event()
            self._stop = stop
            self._active = True
            self._started_at = self._now_iso()
            self._started_mono = self._clock()
            self._prev_frame = None
            self._skip_first_diff = bool(resumed)
            self._last_diff = 0.0
            if resumed:
                saved_cooldowns = self.saved_state().get("alert_cooldowns")
                if isinstance(saved_cooldowns, dict):
                    mono_now = self._clock()
                    for key, remaining in saved_cooldowns.items():
                        try:
                            left = float(remaining)
                        except (TypeError, ValueError):
                            continue
                        if left > 0:
                            self._last_alert_at[str(key)] = mono_now - max(0.0, self._alert_cooldown - left)
            self._last_telemetry_at = float("-inf")
            self._last_vision_at = float("-inf")
            self._vision_times.clear()
            self._vision_backoff_until = float("-inf")
            thread = threading.Thread(target=self._run, args=(stop,), name="rover-pc-monitor", daemon=True)
            try:
                thread.start()
            except Exception as exc:  # noqa: BLE001
                self._active = False
                self._thread = None
                self._starting = False
                self._note_error(f"monitor thread failed to start: {exc}")
                return {**self._status_locked(), "error": "monitor thread failed to start"}
            self._thread = thread
            self._starting = False
        self._save_state()
        self._publish(
            "pc_monitor",
            {
                "event": "started",
                "active": True,
                "resumed": bool(resumed),
                "started_at": self._started_at,
                "ts": self._now_iso(),
            },
        )
        if resumed:
            self._show_resumed()
        else:
            self._announce_started()
        return self.status()

    def stop(self, *, remember: bool = True) -> dict[str, Any]:
        """Stop watching. remember=False leaves the saved active flag for resume."""
        with self._lock:
            was_active = self._active
            self._active = False
            thread = self._thread
            self._thread = None
            stop = self._stop
        stop.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            self._prev_frame = None
        if remember:
            self._save_state()
            self._publish(
                "pc_monitor",
                {"event": "stopped", "active": False, "already": not was_active, "ts": self._now_iso()},
            )
            if was_active:
                self._announce_stopped()
        return {**self.status(), "was_active": bool(was_active)}

    def shutdown(self) -> None:
        """Gateway teardown: stop the thread but keep the saved active flag."""
        self.stop(remember=False)

    def _show_resumed(self) -> None:
        """Bring the overlay back after a gateway restart without speaking again."""
        try:
            from core import presence_notify

            presence_notify.ensure_overlay()
            from presence_app.bridge import get_presence_bridge

            get_presence_bridge().set_state("acting", rationale="watching your PC", reveal=True)
        except Exception:
            pass

    def _announce_started(self) -> None:
        try:
            from core import presence_notify

            presence_notify.ensure_overlay()
            from presence_app.bridge import get_presence_bridge

            bridge = get_presence_bridge()
            bridge.set_state("acting", rationale="watching your PC", reveal=True)
            bridge.say(
                "Watching your PC - screen and system health. I will flag anything that needs you.",
                ttl_ms=5000,
                source="monitor",
                title="Monitoring",
                speak=False,
            )
        except Exception:
            pass

    def _announce_stopped(self) -> None:
        try:
            from core import presence_notify

            presence_notify.hide_overlay_if_idle(force=True)
        except Exception:
            pass

    # ------------------------------------------------------------------ ticking
    def _check_alerts(self, sample: dict[str, Any], now: float) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
        for metric, limit in self._thresholds.items():
            value = sample.get(metric)
            if not isinstance(value, (int, float)) or value < limit:
                continue
            last = self._last_alert_at.get(metric, float("-inf"))
            if now - last < self._alert_cooldown:
                continue
            self._last_alert_at[metric] = now
            label, reason, advice = _METRIC_LABELS.get(metric, (metric, metric, "Check what is using it."))
            message = f"{label} is at {float(value):.0f} percent - {advice}"
            entry = {
                "ts": self._now_iso(),
                "metric": metric,
                "value": round(float(value), 1),
                "threshold": float(limit),
                "message": message,
            }
            self._alerts.append(entry)
            alerts.append(entry)
            self._publish("pc_monitor", {"event": "alert", "kind": "alert", "active": True, **entry})
            self._add_suggestion(advice, reason=reason)
            self._bubble("Heads up", message)
        if alerts:
            self._save_state()
        return alerts

    def _bubble(self, title: str, text: str) -> None:
        """Quiet bubble (no speech) for monitor alerts/observations."""
        try:
            from presence_app.bridge import get_presence_bridge

            if not self._active:
                return
            get_presence_bridge().say(text, ttl_ms=6500, source="monitor", title=title, speak=False)
        except Exception:
            pass

    def _vision_gate(self, now: float) -> str:
        if self._vision is None:
            return "disabled"
        if self._vision_backoff_until > now:
            return "backoff"
        if now - self._last_vision_at < self._vision_min_interval:
            return "interval"
        while self._vision_times and now - self._vision_times[0] > 60.0:
            self._vision_times.popleft()
        if len(self._vision_times) >= self._vision_max_per_minute:
            return "rate"
        return ""

    def _vision_available(self) -> bool:
        """Ask the vision seam (may be slow); only the monitor thread calls this."""
        if self._vision is None:
            self._vision_mode = "disabled"
            return False
        if not hasattr(self._vision, "available"):
            self._vision_mode = "vision"
            return True
        try:
            ok = bool(self._vision.available())
        except Exception:
            ok = False
        if ok:
            seam_mode = str(getattr(self._vision, "mode", "") or "")
            self._vision_mode = seam_mode if seam_mode in ("local-vision", "cloud-vision") else "vision"
        else:
            self._vision_mode = "telemetry-only"
        return ok

    @staticmethod
    def _awareness_dict() -> dict[str, Any]:
        """Cached desktop awareness (focus, idle, power, call). Never a blocking read."""
        try:
            from core.awareness.service import get_awareness

            snap = get_awareness().cached_snapshot()
        except Exception:
            return {}
        if not isinstance(snap, dict) or not snap:
            return {}
        out: dict[str, Any] = {}
        focused = snap.get("focused") or {}
        if isinstance(focused, dict) and focused.get("ok"):
            value = focused.get("value") or {}
            if isinstance(value, dict) and not value.get("excluded"):
                out["process"] = _clean_text(value.get("process") or "", 60)
                out["title"] = _clean_text(value.get("title") or "", 120)
        idle = snap.get("idle") or {}
        if isinstance(idle, dict) and idle.get("ok"):
            seconds = (idle.get("value") or {}).get("seconds")
            if isinstance(seconds, (int, float)):
                out["idle_s"] = round(float(seconds), 1)
        power = snap.get("power") or {}
        if isinstance(power, dict) and power.get("ok"):
            value = power.get("value") or {}
            if isinstance(value.get("on_ac"), bool):
                out["on_ac"] = value["on_ac"]
            if isinstance(value.get("percent"), int):
                out["battery_percent"] = value["percent"]
        if snap.get("in_call"):
            out["in_call"] = True
        return out

    def _vision_prompt(self, window: dict[str, Any], awareness: dict[str, Any]) -> str:
        """The vision prompt plus the measured context around the frame."""
        lines: list[str] = []
        title = _clean_text(window.get("title") or "", 120) if isinstance(window, dict) else ""
        process = _clean_text(window.get("process") or "", 60) if isinstance(window, dict) else ""
        if not process and isinstance(window, dict):
            process = _process_name(window.get("pid"))
        if title or process:
            lines.append("Foreground window: " + " - ".join(part for part in (process, title) if part))
        sample = self._last_telemetry or {}
        bits: list[str] = []
        if isinstance(sample.get("cpu_percent"), (int, float)):
            bits.append(f"CPU {float(sample['cpu_percent']):.0f}%")
        if isinstance(sample.get("memory_percent"), (int, float)):
            bits.append(f"memory {float(sample['memory_percent']):.0f}%")
        if isinstance(sample.get("disk_percent"), (int, float)):
            bits.append(f"disk {float(sample['disk_percent']):.0f}%")
        if bits:
            lines.append("System health: " + ", ".join(bits))
        if awareness:
            person: list[str] = []
            idle_s = awareness.get("idle_s")
            if isinstance(idle_s, (int, float)):
                person.append(f"idle {int(idle_s)}s")
            on_ac = awareness.get("on_ac")
            if isinstance(on_ac, bool):
                if on_ac:
                    person.append("on AC")
                elif isinstance(awareness.get("battery_percent"), int):
                    person.append(f"on battery {awareness['battery_percent']}%")
            if awareness.get("in_call"):
                person.append("in a call")
            if person:
                lines.append("Person: " + ", ".join(person))
        previous = self._last_observation or {}
        if isinstance(previous, dict) and previous.get("text"):
            lines.append("Previous observation: " + _clean_text(previous["text"], 200))
        if not lines:
            return VISION_PROMPT
        return VISION_PROMPT + "\n\nContext measured just now (do not repeat it word for word):\n" + "\n".join(
            f"- {line}" for line in lines
        )

    def _maybe_observe(self, frame: Any, now: float, diff: float) -> dict[str, Any] | None:
        gate = self._vision_gate(now)
        if gate:
            if gate == "disabled":
                self._vision_disabled_reason = "vision disabled"
            return None
        if not self._vision_available():
            self._vision_disabled_reason = "no local or cloud vision model - telemetry only"
            self._vision_backoff_until = now + self._vision_backoff
            return None
        self._last_vision_at = now
        self._vision_times.append(now)
        self._vision_calls += 1
        window = self._foreground()
        if window:
            self._last_window = window
        prompt = self._vision_prompt(window, self._awareness_dict())
        try:
            describe = getattr(self._vision, "describe", None)
            if callable(describe):
                result = describe(frame, prompt)
            else:
                result = self._vision(frame, prompt)
        except Exception as exc:  # noqa: BLE001
            result = {"available": False, "text": "", "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(result, dict):
            result = {"available": bool(result), "text": str(result or "")}
        if result.get("available") is False or result.get("error"):
            self._vision_failures += 1
            self._vision_mode = "telemetry-only"
            reason = _clean_text(result.get("error") or "vision unavailable", 120)
            # A rate-limited cloud endpoint needs a longer pause than a plain
            # miss, or the monitor spends its minute budget on 429s.
            backoff = self._vision_backoff
            if _RATE_LIMIT_RE.search(reason):
                backoff = max(backoff, RATE_LIMIT_BACKOFF_S)
            self._vision_backoff_until = now + backoff
            self._vision_disabled_reason = reason
            self._note_error(self._vision_disabled_reason)
            return None
        text = _clean_text(result.get("text") or result.get("description") or "")
        if not text:
            return None
        process = _clean_text(window.get("process") or "", 60) if window else ""
        if not process and window:
            process = _process_name(window.get("pid"))
        mode = self._vision_mode if self._vision_mode in ("local-vision", "cloud-vision") else str(result.get("mode") or "")
        entry = {
            "ts": self._now_iso(),
            "text": text,
            "diff": round(float(diff), 4),
            "window": _clean_text(window.get("title") or "", 120) if window else "",
            "process": process,
            "vision_mode": mode or "vision",
        }
        self._last_observation = entry
        self._observations.append(entry)
        self._vision_disabled_reason = ""
        self._vision_mode = mode or "vision"
        self._publish("pc_monitor", {"event": "observation", "active": True, **entry})
        if _ATTENTION_RE.search(text):
            self._add_suggestion("Something on your screen may need attention - ask me to check it.", reason="screen")
        return dict(entry)

    def tick(self, now: float | None = None) -> dict[str, Any]:
        """One monitor pass: telemetry sample + frame diff + gated vision call."""
        now = self._clock() if now is None else float(now)
        result: dict[str, Any] = {"telemetry": False, "observation": None, "changed": False, "alerts": [], "vision_gate": ""}

        if self._telemetry is not None and now - self._last_telemetry_at >= self._telemetry_interval:
            self._last_telemetry_at = now
            try:
                sample = dict(self._telemetry() or {})
            except Exception as exc:  # noqa: BLE001
                sample = {}
                self._note_error(f"telemetry failed: {exc}")
            if sample:
                self._last_telemetry = sample
                result["telemetry"] = True
                alerts = self._check_alerts(sample, now)
                result["alerts"] = alerts

        frame = self._grab()
        if frame is not None:
            self._samples += 1
            prev = self._prev_frame
            skip_first = False
            if prev is None and self._skip_first_diff:
                self._skip_first_diff = False
                skip_first = True
            try:
                diff = 0.0 if skip_first else (1.0 if prev is None else float(_image_diff(prev, frame)))
            except Exception:
                diff = 1.0
            self._last_diff = round(diff, 4)
            self._prev_frame = frame
            if diff >= self._change_threshold:
                self._frames_changed += 1
                result["changed"] = True
                result["vision_gate"] = self._vision_gate(now)
                observation = self._maybe_observe(frame, now, diff)
                if observation is not None:
                    result["observation"] = observation
                    result["vision_gate"] = ""
            else:
                result["vision_gate"] = self._vision_gate(now)

        with self._lock:
            result["active"] = self._active
        return result

    def _run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the watcher keeps watching
                self._note_error(f"monitor tick failed: {exc}")
            stop.wait(self._sample_interval)

    # ------------------------------------------------------------------ status
    def _status_locked(self) -> dict[str, Any]:
        uptime = 0.0
        if self._active and self._started_mono is not None:
            uptime = max(0.0, self._clock() - self._started_mono)
        vision_mode = self._vision_mode
        return {
            "active": bool(self._active),
            "started_at": self._started_at,
            "uptime_s": round(uptime, 1),
            "samples": self._samples,
            "frames_changed": self._frames_changed,
            "last_frame_diff": self._last_diff,
            "vision_calls": self._vision_calls,
            "vision_failures": self._vision_failures,
            "vision_mode": vision_mode,
            "vision_note": self._vision_disabled_reason,
            "vision_target": str(getattr(self._vision, "target", "") or ""),
            "awareness": self._awareness_dict(),
            "telemetry": dict(self._last_telemetry),
            "last_observation": dict(self._last_observation) if self._last_observation else None,
            "observations": list(self._observations),
            "window": dict(self._last_window),
            "alerts": list(self._alerts),
            "suggestions": [dict(item) for item in self._suggestions],
            "thresholds": dict(self._thresholds),
            "last_error": self._last_error,
            "persist_path": str(self._path()),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()


_monitor_lock = threading.Lock()
_monitor: PcMonitor | None = None


def get_pc_monitor() -> PcMonitor:
    global _monitor
    with _monitor_lock:
        if _monitor is None:
            _monitor = PcMonitor()
        return _monitor


def set_pc_monitor(monitor: PcMonitor | None) -> PcMonitor | None:
    """Swap the process singleton (tests); returns the previous one."""
    global _monitor
    with _monitor_lock:
        previous = _monitor
        _monitor = monitor
        return previous


def resume_monitor_if_active() -> dict[str, Any]:
    """Resume watching after a gateway restart when the saved flag is active."""
    monitor = get_pc_monitor()
    if monitor.status().get("active"):
        return {"resumed": False, "active": True}
    saved = monitor.saved_state()
    if saved.get("active"):
        status = monitor.start(resumed=True)
        return {"resumed": True, "active": bool(status.get("active"))}
    return {"resumed": False, "active": False}


# ----------------------------------------------------------------- intent parsing
_MONITOR_VERB = r"(?:monitor(?:ing)?|watch(?:ing)?|keep(?:ing)?\s+an?\s+eye\s+on|keep(?:ing)?\s+watching|observ(?:e|ing))"
_MONITOR_TARGET = r"(?:pc|computer|desktop|screen|display|laptop|system|device|machine)"
_STOP_RE = re.compile(
    r"\b(?:stop|quit|end|turn\s+off|switch\s+off|disable|pause|cancel|don'?t|do\s+not|no\s+longer)\b[^.?!]{0,48}\b"
    + _MONITOR_VERB
    + r"\b",
    re.I,
)
_STOP_SHORT_RE = re.compile(r"^\s*(?:please\s+)?(?:stop|quit|end|disable)\s+(?:it|that|this|monitoring|watching)\b", re.I)
_STATUS_QUESTION_RE = re.compile(
    r"\b(?:are|is|am|do|does|did|have|has)\s+(?:you|rover|it|we)\b[^.?!]{0,40}\b" + _MONITOR_VERB + r"\b",
    re.I,
)
_STATUS_WH_RE = re.compile(
    r"\b(?:why|what|when|how|where)\b[^.?!]{0,24}\b(?:you|rover|monitoring|watching)\b[^.?!]{0,30}\b"
    + _MONITOR_VERB
    + r"\b",
    re.I,
)
_STATUS_WORD_RE = re.compile(
    r"\b(?:monitor(?:ing)?|watch(?:ing)?)\s+(?:status|state)\b"
    r"|\b(?:monitor|watching)\s+(?:on|off)\s*\?"
    r"|\bstatus\s+of\s+(?:the\s+)?(?:pc\s+)?monitor",
    re.I,
)
_REQUEST_RE = re.compile(
    r"\b(?:can|could|would|will)\s+you\b[^.?!]{0,24}\b" + _MONITOR_VERB + r"\b",
    re.I,
)
_START_RE = re.compile(
    r"\b" + _MONITOR_VERB + r"\b[^.?!]{0,40}\b" + _MONITOR_TARGET + r"\b",
    re.I,
)
_START_SHORT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:start|begin|turn\s+on|enable|keep)?\s*(?:monitoring|watching)\b",
    re.I,
)
_IMPERATIVE_RE = re.compile(r"^\s*(?:please\s+|rover[,\s]+|hey\s+rover[,\s]+)?(?:monitor|watch)\b", re.I)


def parse_monitor_intent(text: Any) -> str | None:
    """Classify 'monitor my PC' style commands: start / stop / status / None.

    Stop is checked first ("don't monitor my pc" must not start it), then
    status questions ("are you monitoring my pc?"), then start requests.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    clean = _WS.sub(" ", raw).lower()
    if len(clean) > 160:
        return None
    if _STOP_RE.search(clean) or _STOP_SHORT_RE.search(clean):
        return "stop"
    if _STATUS_QUESTION_RE.search(clean) or _STATUS_WH_RE.search(clean):
        # "can you monitor my pc?" is a request, not a status question.
        if not _REQUEST_RE.search(clean) and not _IMPERATIVE_RE.search(clean):
            return "status"
    if _STATUS_WORD_RE.search(clean):
        # "monitoring status", "status of the monitor", "monitor on?" - explicit.
        return "status"
    if _REQUEST_RE.search(clean) or _IMPERATIVE_RE.search(clean) or _START_RE.search(clean) or _START_SHORT_RE.search(clean):
        return "start"
    return None


def handle_monitor_intent(text: Any) -> dict[str, Any] | None:
    """Act on a monitor command. Returns the reply, or None when not a command."""
    intent = parse_monitor_intent(text)
    if not intent:
        return None
    monitor = get_pc_monitor()
    if intent == "start":
        status = monitor.start()
        already = bool(status.get("already"))
        if already:
            message = "I am already watching your PC - screen and system health."
        else:
            message = (
                "Monitoring your PC now. I am watching the screen and system health, "
                "and I will flag anything that needs you. Say stop monitoring to end it."
            )
        return {"intent": "start", "ok": True, "active": bool(status.get("active")), "message": message, "status": status}
    if intent == "stop":
        status = monitor.stop()
        message = (
            "Stopped monitoring your PC."
            if status.get("was_active")
            else "Monitoring was not running."
        )
        return {"intent": "stop", "ok": True, "active": False, "message": message, "status": status}
    status = monitor.status()
    if status.get("active"):
        observation = (status.get("last_observation") or {}).get("text") or ""
        uptime = int(float(status.get("uptime_s") or 0))
        message = f"Yes - I am watching your PC. Active for {uptime} seconds"
        if observation:
            message += f". Last thing I saw: {observation}"
        else:
            message += "."
    else:
        message = "No - I am not monitoring your PC right now. Say monitor my PC to start."
    return {"intent": "status", "ok": True, "active": bool(status.get("active")), "message": message, "status": status}


__all__ = [
    "DEFAULT_ALERT_COOLDOWN_S",
    "DEFAULT_CHANGE_THRESHOLD",
    "DEFAULT_SAMPLE_INTERVAL_S",
    "DEFAULT_TELEMETRY_INTERVAL_S",
    "DEFAULT_THRESHOLDS",
    "DEFAULT_VISION_BACKOFF_S",
    "RATE_LIMIT_BACKOFF_S",
    "DEFAULT_VISION_MAX_PER_MINUTE",
    "DEFAULT_VISION_MIN_INTERVAL_S",
    "PcMonitor",
    "_ScreenVision",
    "default_foreground",
    "default_telemetry",
    "get_pc_monitor",
    "handle_monitor_intent",
    "parse_monitor_intent",
    "resume_monitor_if_active",
    "set_pc_monitor",
]
