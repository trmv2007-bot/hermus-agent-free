"""One shared Playwright browser for Rover: agent tool, /browse page and Room panel.

Playwright's sync API is bound to the thread that started it. FastAPI runs sync
work in a threadpool and tools run on their own threads, so every Playwright
call is funnelled through one dedicated daemon worker thread owned by
:class:`BrowserSession`; callers queue a callable and wait on its Future.

State changes are published on the dashboard event bus (the WS at
`/dashboard/events` relays them), so the Room and the browser page update
without polling:

* `browser_state`     - open, url, title, can_back, can_forward, busy, error
* `browser_frame`     - {seq, url, title, viewport} (the JPEG is fetched separately)
* `browser_navigated` - {url, title}
* `browser_action`    - {action, detail, url, title}

Only http and https can be opened by default. Other schemes (file:, javascript:,
data:, about:, chrome: ...) are refused, never rewritten; under full-access
(ROVER_FULL_ACCESS) they are passed through unchanged.
"""

from __future__ import annotations

import queue
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus, urlsplit

try:  # Playwright is optional; the rest of Rover must import without it.
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except Exception:  # pragma: no cover - depends on the install
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

DEFAULT_VIEWPORT = {"width": 1280, "height": 800}
#: Installed browser first (Edge ships with Windows), then Chrome, then Playwright's own.
LAUNCH_CHANNELS: tuple = ("msedge", "chrome", None)
FRAME_QUALITY = 60
SEARCH_URL = "https://duckduckgo.com/?q="
MAX_TEXT = 20000
ALLOWED_KEYS = frozenset(
    {
        "Enter",
        "Escape",
        "Tab",
        "Backspace",
        "Delete",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "PageDown",
        "PageUp",
        "Home",
        "End",
    }
)
_BAD_SCHEMES = ("javascript:", "data:", "file:", "about:", "blob:", "chrome:", "edge:", "mailto:", "view-source:")
_LOCAL_PREFIXES = ("localhost", "127.0.0.1", "192.168.", "10.", "0.0.0.0", "[::1]")


def _full_access() -> bool:
    """True when the owner runs Rover with their own permissions (ROVER_FULL_ACCESS)."""
    try:
        from core.config import config as _config

        return bool(getattr(_config, "full_access", False))
    except Exception:  # noqa: BLE001 - a config we cannot read never widens access
        return False


def normalize_url(raw: Any) -> tuple[str | None, str | None]:
    """Turn what a person typed into a navigable address, or explain why not.

    Returns `(url, None)` on success and `(None, message)` on refusal.
    A bare host (`example.com`, `localhost:8000`, `192.168.1.10`) gets a scheme;
    local hosts use http, public hosts https. Anything else without a host is a
    DuckDuckGo search. Only http and https are ever produced.
    """
    text = str(raw or "").strip()
    if not text:
        return None, "Type an address or a search first."
    if len(text) > 2048:
        return None, "That address is too long."
    if any(ch in text for ch in ("\n", "\r", "\t")):
        return None, "An address cannot contain line breaks."
    lowered = text.lower()
    full_access = _full_access()
    if "://" in text:
        scheme = lowered.split("://", 1)[0]
        if scheme not in {"http", "https"}:
            if full_access:
                return text, None
            return None, f"{scheme}: addresses are not supported here - only http and https."
        if not urlsplit(text).hostname:
            return None, "That address has no host."
        return text, None
    for bad in _BAD_SCHEMES:
        if lowered.startswith(bad):
            if full_access:
                return text, None
            return None, f"{bad.rstrip(':')}: addresses are not supported here - only http and https."
    host_part = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    port_host = ":" in host_part and host_part.rsplit(":", 1)[1].isdigit()
    local = host_part.startswith(_LOCAL_PREFIXES) or port_host
    has_host = " " not in text and ("." in host_part or local)
    if has_host:
        return ("http://" if local else "https://") + text, None
    return SEARCH_URL + quote_plus(text), None


class BrowserSession:
    """A single headless Chromium page driven from one daemon worker thread."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._queue: "queue.Queue[tuple[Callable[[], Any], Future] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._pending = 0
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._frame: bytes = b""
        self._frame_seq = 0
        self._open = False
        self._url = ""
        self._title = ""
        self._error = ""
        self._history: list[str] = []
        self._index = -1
        self._updated_at = 0.0

    # ------------------------------------------------------------ read side
    def _snapshot(self) -> dict[str, Any]:
        return {
            "available": PLAYWRIGHT_AVAILABLE,
            "open": self._open,
            "url": self._url,
            "title": self._title,
            "can_back": self._index > 0,
            "can_forward": 0 <= self._index < len(self._history) - 1,
            "busy": self._pending > 0,
            "error": self._error,
            "frame_seq": self._frame_seq,
            "has_frame": bool(self._frame),
            "viewport": dict(DEFAULT_VIEWPORT),
            "updated_at": datetime.fromtimestamp(self._updated_at).astimezone().isoformat() if self._updated_at else "",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot()

    def frame_bytes(self) -> tuple[bytes, int]:
        with self._lock:
            return self._frame, self._frame_seq

    def _is_open(self) -> bool:
        with self._lock:
            return bool(self._open and self._page is not None)

    # ------------------------------------------------------------- events
    @staticmethod
    def _publish(event_type: str, data: dict[str, Any]) -> None:
        try:
            from core.dashboard_events import dashboard_event_bus

            dashboard_event_bus.publish(event_type, data)
        except Exception:
            pass

    def _publish_state(self) -> None:
        self._publish("browser_state", self.status())

    def _publish_frame(self) -> None:
        with self._lock:
            data = {"seq": self._frame_seq, "url": self._url, "title": self._title, "viewport": dict(DEFAULT_VIEWPORT)}
        self._publish("browser_frame", data)

    # ------------------------------------------------------------- worker
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name="rover-browser", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            fn, fut = item
            if not fut.set_running_or_notify_cancel():
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                continue
            try:
                fut.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - forwarded to the caller
                try:
                    fut.set_exception(exc)
                except Exception:
                    pass
            finally:
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                self._publish_state()

    def _submit(self, fn: Callable[[], Any], timeout: float = 60.0) -> Any:
        self._ensure_worker()
        fut: Future = Future()
        with self._lock:
            self._pending += 1
        self._publish_state()
        self._queue.put((fn, fut))
        try:
            return fut.result(timeout=timeout)
        except FutureTimeoutError as exc:
            raise TimeoutError("The browser is still busy with the previous command.") from exc

    # ------------------------------------------------------------ results
    @staticmethod
    def _clean(exc: BaseException) -> str:
        text = str(exc).strip() or repr(exc)
        return text.splitlines()[0][:300]

    def _result(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"success": True}
        out.update(self.status())
        if extra:
            out.update(extra)
        return out

    def _fail(self, message: str, **extra: Any) -> dict[str, Any]:
        with self._lock:
            self._error = str(message)
            self._updated_at = time.time()
        self._publish_state()
        out: dict[str, Any] = {"success": False, "error": str(message)}
        out.update(self.status())
        out.update(extra)
        return out

    # ----------------------------------------------------------- lifecycle
    def _dismiss_dialog(self, dialog: Any) -> None:
        try:
            dialog.dismiss()
        except Exception:
            pass

    def _teardown(self) -> None:
        for target, method in ((self._context, "close"), (self._browser, "close"), (self._playwright, "stop")):
            if target is None:
                continue
            try:
                getattr(target, method)()
            except Exception:
                pass
        self._context = None
        self._browser = None
        self._page = None
        self._playwright = None

    def _launch(self) -> None:
        if self._page is not None and self._browser is not None:
            try:
                if self._browser.is_connected():
                    return
            except Exception:
                pass
            self._teardown()
        if not PLAYWRIGHT_AVAILABLE or sync_playwright is None:
            raise RuntimeError("Playwright is not installed. Install it with: pip install playwright")
        last = ""
        self._playwright = sync_playwright().start()
        try:
            for channel in LAUNCH_CHANNELS:
                kwargs: dict[str, Any] = {
                    "headless": True,
                    "args": ["--no-first-run", "--no-default-browser-check", "--disable-dev-shm-usage"],
                }
                if channel:
                    kwargs["channel"] = channel
                try:
                    self._browser = self._playwright.chromium.launch(**kwargs)
                    break
                except Exception as exc:
                    last = self._clean(exc)
                    self._browser = None
            if self._browser is None:
                raise RuntimeError(f"Could not launch Edge, Chrome or Playwright Chromium: {last}")
            self._context = self._browser.new_context(viewport=dict(DEFAULT_VIEWPORT), device_scale_factor=1)
            self._page = self._context.new_page()
            self._page.set_default_timeout(15000)
            self._page.set_default_navigation_timeout(30000)
            self._page.on("dialog", self._dismiss_dialog)
        except Exception:
            self._teardown()
            raise

    def _safe_title(self) -> str:
        try:
            return str(self._page.title() or "")[:300]
        except Exception:
            return ""

    def _capture(self) -> bool:
        page = self._page
        if page is None:
            return False
        try:
            raw = page.screenshot(type="jpeg", quality=FRAME_QUALITY)
        except Exception:
            return False
        if not raw:
            return False
        with self._lock:
            self._frame = raw
            self._frame_seq += 1
            self._url = page.url or self._url
            self._updated_at = time.time()
        self._publish_frame()
        return True

    def _note_url(self, before: str) -> None:
        """Keep the history stack honest when the page moved on its own (a click, a redirect)."""
        page = self._page
        if page is None:
            return
        now = page.url or ""
        with self._lock:
            current = self._history[self._index] if 0 <= self._index < len(self._history) else ""
            if now and now != current:
                self._history = self._history[: self._index + 1] + [now]
                self._index = len(self._history) - 1
            self._url = now or self._url
            self._title = self._safe_title()
            self._updated_at = time.time()
        _ = before

    def _settle(self, action: str, detail: str, wait_ms: int = 300) -> dict[str, Any]:
        page = self._page
        if page is not None:
            try:
                page.wait_for_timeout(wait_ms)
            except Exception:
                pass
            self._note_url("")
            with self._lock:
                self._error = ""
            self._capture()
        self._publish_state()
        self._publish("browser_action", {"action": action, "detail": detail, "url": self._url, "title": self._title})
        return self._result({"action": action, "detail": detail})

    # ------------------------------------------------------------- opening
    def _open_sync(self, url: str) -> dict[str, Any]:
        self._launch()
        page = self._page
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(200)
        final = page.url or url
        with self._lock:
            self._open = True
            self._error = ""
            self._url = final
            self._title = self._safe_title()
            self._history = self._history[: self._index + 1] + [final]
            self._index = len(self._history) - 1
            self._updated_at = time.time()
        self._capture()
        self._publish_state()
        self._publish("browser_navigated", {"url": self._url, "title": self._title})
        try:
            size = len(page.content())
        except Exception:
            size = 0
        return self._result({"content_length": size})

    def open(self, raw: Any) -> dict[str, Any]:
        url, error = normalize_url(raw)
        if error:
            return self._fail(error)
        try:
            return self._submit(lambda: self._open_sync(str(url)), timeout=75.0)
        except Exception as exc:
            return self._fail(self._clean(exc))

    # ------------------------------------------------------------- actions
    def action(self, kind: Any, **params: Any) -> dict[str, Any]:
        name = str(kind or "").strip().lower()
        handler = getattr(self, "_act_" + name, None) if name in ACTION_KINDS else None
        if handler is None:
            return self._fail(f"Unknown browser action: {name or '(none)'}")
        if not self._is_open():
            return self._fail("No page is open yet - open an address first.")
        try:
            return self._submit(lambda: handler(**params), timeout=45.0)
        except Exception as exc:
            return self._fail(self._clean(exc))

    def _act_click(self, x: Any = None, y: Any = None, **_: Any) -> dict[str, Any]:
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return self._fail("click needs x and y between 0 and 1.")
        if not (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0):
            return self._fail("click needs x and y between 0 and 1.")
        px = int(round(fx * DEFAULT_VIEWPORT["width"]))
        py = int(round(fy * DEFAULT_VIEWPORT["height"]))
        self._page.mouse.click(px, py)
        return self._settle("click", f"{int(round(fx * 100))}%, {int(round(fy * 100))}%")

    def _act_type(self, text: Any = "", enter: Any = False, **_: Any) -> dict[str, Any]:
        value = str(text or "")[:2000]
        if not value:
            return self._fail("Type something first.")
        self._page.keyboard.type(value)
        if bool(enter):
            self._page.keyboard.press("Enter")
            return self._settle("type", value[:60] + " + Enter", wait_ms=450)
        return self._settle("type", value[:60])

    def _act_key(self, key: Any = "Enter", **_: Any) -> dict[str, Any]:
        name = str(key or "")
        if name not in ALLOWED_KEYS and not _full_access():
            return self._fail(f"Key not allowed: {name or '(none)'}")
        self._page.keyboard.press(name)
        return self._settle("key", name)

    def _act_scroll(self, dy: Any = 600, **_: Any) -> dict[str, Any]:
        try:
            amount = float(dy)
        except (TypeError, ValueError):
            amount = 600.0
        amount = max(-3000.0, min(3000.0, amount))
        self._page.mouse.wheel(0, amount)
        direction = "down" if amount > 0 else "up"
        return self._settle("scroll", f"{direction} {int(abs(amount))} px", wait_ms=250)

    def _step_history(self, direction: int) -> dict[str, Any]:
        """Back (-1) or forward (+1), using the session's own history as the truth.

        The browser's stack starts with about:blank before the first page a
        person opened, so page.go_back() from that first page lands on
        about:blank instead of doing nothing. The browser is asked to move
        first (it keeps the back-forward cache when it can); if it does not
        land on the recorded neighbour, the recorded address is opened
        directly instead of trusting about:blank.
        """
        page = self._page
        name = "back" if direction < 0 else "forward"
        target_index = self._index + direction
        with self._lock:
            target = self._history[target_index] if 0 <= target_index < len(self._history) else ""
        if not target:
            detail = "already at the first page" if direction < 0 else "no later page"
            return self._result({"action": name, "detail": detail, "changed": False})
        before = page.url
        try:
            if direction < 0:
                page.go_back(wait_until="domcontentloaded", timeout=15000)
            else:
                page.go_forward(wait_until="domcontentloaded", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(150)
        after = page.url or ""
        if after != target:
            try:
                page.goto(target, wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(150)
                after = page.url or target
            except Exception:
                after = ""
        if not after or after == before:
            return self._result({"action": name, "detail": "could not move " + ("back" if direction < 0 else "forward"), "changed": False})
        with self._lock:
            if 0 <= target_index < len(self._history) and self._history[target_index] == after:
                self._index = target_index
            else:
                self._history = self._history[: self._index + 1] + [after]
                self._index = len(self._history) - 1
            self._url = after
            self._title = self._safe_title()
            self._error = ""
            self._updated_at = time.time()
        self._capture()
        self._publish_state()
        self._publish("browser_action", {"action": name, "detail": after, "url": self._url, "title": self._title})
        self._publish("browser_navigated", {"url": self._url, "title": self._title})
        return self._result({"action": name, "detail": after, "changed": True})

    def _act_back(self, **_: Any) -> dict[str, Any]:
        return self._step_history(-1)

    def _act_forward(self, **_: Any) -> dict[str, Any]:
        return self._step_history(1)

    def _act_reload(self, **_: Any) -> dict[str, Any]:
        page = self._page
        page.reload(wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(200)
        with self._lock:
            self._url = page.url or self._url
            self._title = self._safe_title()
        return self._settle("reload", self._url, wait_ms=150)

    def _act_text(self, **_: Any) -> dict[str, Any]:
        page = self._page
        try:
            text = page.inner_text("body", timeout=5000)
        except Exception:
            text = ""
        if not text:
            try:
                text = page.content()
            except Exception:
                text = ""
        with self._lock:
            self._url = page.url or self._url
            self._title = self._safe_title()
        return self._result(
            {"action": "text", "text": str(text or "")[:MAX_TEXT], "url": self._url, "title": self._title}
        )

    # ------------------------------------------------------- tool-facing API
    def _tool(self, fn: Callable[[], dict[str, Any]], timeout: float = 45.0) -> dict[str, Any]:
        if not self._is_open():
            return {"success": False, "error": "No page is open. Navigate to a URL first."}
        try:
            return self._submit(fn, timeout=timeout)
        except Exception as exc:
            return {"success": False, "error": self._clean(exc)}

    def navigate(self, url: str) -> dict[str, Any]:
        out = self.open(url)
        if not out.get("success"):
            return {"success": False, "error": out.get("error") or "navigation failed"}
        return {
            "success": True,
            "url": out.get("url", ""),
            "title": out.get("title", ""),
            "content_length": out.get("content_length", 0),
        }

    def click(self, selector: str) -> dict[str, Any]:
        sel = str(selector or "").strip()
        if not sel:
            return {"success": False, "error": "selector is required"}

        def _run() -> dict[str, Any]:
            self._launch()
            self._page.click(sel, timeout=10000)
            self._settle("click", sel)
            return {"success": True, "selector": sel}

        return self._tool(_run)

    def fill(self, selector: str, text: str) -> dict[str, Any]:
        sel = str(selector or "").strip()
        if not sel:
            return {"success": False, "error": "selector is required"}
        value = str(text or "")

        def _run() -> dict[str, Any]:
            self._launch()
            self._page.fill(sel, value, timeout=10000)
            self._settle("type", sel)
            return {"success": True, "selector": sel, "text": value[:100]}

        return self._tool(_run)

    def screenshot(self, path: str = "screenshot.png", full_page: bool = False) -> dict[str, Any]:
        target = Path(str(path or "screenshot.png"))

        def _run() -> dict[str, Any]:
            self._launch()
            page = self._page
            target.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(target), full_page=bool(full_page))
            self._capture()
            self._publish_state()
            return {"success": True, "path": str(target), "full_page": bool(full_page)}

        return self._tool(_run, timeout=60.0)

    def extract(self, selector: str = "body") -> dict[str, Any]:
        sel = str(selector or "body").strip() or "body"

        def _run() -> dict[str, Any]:
            self._launch()
            page = self._page
            try:
                text = page.inner_text(sel, timeout=5000)
            except Exception:
                text = page.text_content(sel, timeout=5000) or ""
            html = ""
            try:
                html = page.inner_html(sel, timeout=5000)[:10000]
            except Exception:
                pass
            return {"success": True, "selector": sel, "text": str(text or "")[:10000], "html": html[:10000]}

        return self._tool(_run)

    def close(self) -> dict[str, Any]:
        def _close_sync() -> None:
            self._teardown()
            with self._lock:
                self._open = False
                self._url = ""
                self._title = ""
                self._error = ""
                self._frame = b""
                self._frame_seq += 1
                self._history = []
                self._index = -1
                self._updated_at = time.time()
            self._publish_state()
            self._publish(
                "browser_frame",
                {"seq": self._frame_seq, "url": "", "title": "", "closed": True, "viewport": dict(DEFAULT_VIEWPORT)},
            )

        try:
            thread = self._thread
            if thread is not None and thread.is_alive():
                self._submit(_close_sync, timeout=20.0)
            else:
                _close_sync()
            return {"success": True, "message": "Browser closed"}
        except Exception as exc:
            return {"success": False, "error": self._clean(exc)}


ACTION_KINDS = frozenset({"click", "type", "key", "scroll", "back", "forward", "reload", "text"})

_session: BrowserSession | None = None
_session_lock = threading.Lock()


def get_browser_session() -> BrowserSession:
    """The process-wide browser session (created lazily; launches nothing until opened)."""
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                _session = BrowserSession()
    return _session
