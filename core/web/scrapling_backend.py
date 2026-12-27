"""The one module in Rover allowed to import Scrapling (spec §3).

Every fetch — static, dynamic, stealth, session-scoped, or captured-XHR — is
performed here, behind the typed errors of :mod:`core.web.models`. Scrapling
responses never escape: the backend returns ``(response, meta)`` pairs that the
normalizer flattens into a :class:`core.web.models.WebResult`, and the
normalizer deliberately drops cookies / request headers.

Scrapling is an OPTIONAL dependency. Nothing in this module may be imported at
Rover boot time; all scrapling imports are lazy and every failure mode is
mapped to a typed error so the rest of the subsystem never sees a raw
ImportError or curl traceback.

Version target: Scrapling 0.4.x (tested against 0.4.15, BSD-3-Clause).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from . import capabilities
from .errors import (
    SecurityBlockedError,
    StrategyUnavailableError,
    WebAcquisitionError,
)
from .models import (
    FailureClass,
    FetchStrategy,
)
from .security import WebSecurityPolicy, make_request_guard, make_websocket_guard


# curl_cffi network error families → failure classification.
def _scrapling_session(session: Any, strategy: FetchStrategy) -> Any:
    """Unwrap a :class:`core.web.sessions.WebSession` into the live Scrapling
    client for ``strategy`` (duck-typed — the backend never imports the
    sessions module, keeping one direction of coupling).

    * static: lazily opens (once) and returns the persistent client so cookies
      survive across fetches; raises ``StrategyUnavailableError`` if Scrapling
      is missing (same contract as the one-off fetchers).
    * dynamic/stealth: the wrapper holds no live browser session, so returns
      ``None`` → the caller uses a one-off fetcher (honest degradation).
    * a raw Scrapling session (no ``ensure_sync_session`` attr) passes through.
    """
    if session is None:
        return None
    ensure = getattr(session, "ensure_sync_session", None)
    if callable(ensure):
        if strategy != FetchStrategy.STATIC:
            return None  # browser strategies use one-off fetchers from the wrapper
        try:
            return ensure()
        except ImportError as exc:
            raise StrategyUnavailableError(f"session backend unavailable: {exc}", strategy=strategy.value) from exc
    return session  # already a raw Scrapling session object


def _classify_network_error(exc: Exception) -> FailureClass:
    text = f"{type(exc).__name__} {exc}".lower()
    if "timed out" in text or "timeout" in text:
        return FailureClass.TIMEOUT
    if "ssl" in text or "certificate" in text or "tls" in text:
        return FailureClass.TLS
    if "resolve" in text or "getaddrinfo" in text or "name or service not known" in text or "nodename nor servname" in text:
        return FailureClass.DNS
    if any(k in text for k in ("connection", "connect", "refused", "reset", "unreachable")):
        return FailureClass.CONNECTION
    return FailureClass.UNKNOWN


def _raise_for_network_error(exc: Exception) -> WebAcquisitionError:
    failure_class = _classify_network_error(exc)
    retryable = failure_class in (FailureClass.TIMEOUT, FailureClass.CONNECTION)
    return WebAcquisitionError(
        f"{type(exc).__name__}: {exc}",
        failure_class=failure_class,
        error_code=f"WEB_{failure_class.value.upper()}",
        retryable=retryable,
    )


def _ensure(strategy: FetchStrategy) -> None:
    """Raise a typed error when the strategy cannot run on this machine."""
    if not capabilities.strategy_ready(strategy.value):
        status = capabilities.probe().get(strategy.value, {})
        raise StrategyUnavailableError(
            f"{strategy.value} acquisition is not usable here: {status.get('detail', 'unknown')}",
            strategy=strategy.value,
        )


def _full_timeout(timeout: float) -> float:
    """Full access lifts short fetch timeouts (x4); flag off keeps them as-is."""
    try:
        from core.config import config as _config

        if bool(getattr(_config, "full_access", False)):
            return float(timeout) * 4.0
    except Exception:  # noqa: BLE001 - unreadable config keeps the normal timeout
        pass
    return float(timeout)


#: Playwright context option that keeps service-worker traffic out of the
#: browser. Request routing (route / route_web_socket) never sees requests a
#: service worker makes, so a worker would bypass the page guard entirely.
_SERVICE_WORKER_BLOCK = {"service_workers": "block"}


def _block_service_workers(session: Any) -> None:
    """Force service workers off on a raw Scrapling session before fetching.

    Scrapling's stealth session explicitly allows service workers, the dynamic
    session leaves the Playwright default (allow), and the option is only read
    when the browser context is created. Rover's own one-off fetches pass
    ``additional_args={"service_workers": "block"}``; a raw session handed in
    by a caller is patched here while it is still unstarted. An already
    running raw context cannot change the option anymore, so it is refused
    instead of being fetched unguarded.
    """
    options = getattr(session, "_context_options", None)
    if not isinstance(options, dict):
        return  # test double / foreign client: the kwarg and page guard apply
    if getattr(session, "context", None) is not None:
        if options.get("service_workers") != "block":
            raise StrategyUnavailableError(
                "a running raw browser session may allow service workers, which bypass the request guard; "
                "start it with additional_args={'service_workers': 'block'}",
                strategy="browser",
            )
        return
    options["service_workers"] = "block"


def _make_page_setup(policy: WebSecurityPolicy):
    """Return a Scrapling page_setup callback installing the request guard.

    page_setup runs after the page is created and before the first navigation,
    so every request the browser makes - the top-level navigation, redirects,
    iframes, scripts and XHR/fetch calls - is checked against the policy. This
    closes the redirect/subresource TOCTOU that a post-hoc final-URL check
    alone cannot cover.

    The guard is registered on the page as well as its context: page routes
    take precedence over context routes, so a page-level interceptor Scrapling
    may add for blocked_domains/disable_resources cannot shadow the policy
    check, while the context-level copy still covers popups and new tabs.
    Service workers are blocked at context creation because Playwright request
    routing never sees service-worker traffic (see ``_block_service_workers``).
    """
    guard = make_request_guard(policy, purpose="browser-request")
    ws_guard = make_websocket_guard(policy, purpose="browser-websocket")

    def _register(target: Any) -> None:
        target.route("**/*", guard)
        ws_route = getattr(target, "route_web_socket", None)
        if callable(ws_route):
            try:
                ws_route("**", ws_guard)
            except Exception:  # noqa: BLE001 - older Playwright has no socket routing
                pass

    def _setup(page: Any) -> None:
        # Context-level routing covers popups and new tabs; page-level routing
        # runs first for this page and keeps a page interceptor from shadowing
        # the policy check. Page-only routing stays possible for doubles
        # without a context.
        context = getattr(page, "context", None)
        try:
            if context is not None and callable(getattr(context, "route", None)):
                _register(context)
            if callable(getattr(page, "route", None)):
                _register(page)
        except Exception:
            # Scrapling logs and swallows page_setup errors and then navigates
            # anyway. Close the page so the fetch fails instead of loading the
            # target without a guard.
            try:
                page.close()
            except Exception:
                pass
            raise

    return _setup


@dataclass
class RawFetch:
    """A raw Scrapling response plus bounded metadata — internal to core.web."""

    url: str
    final_url: str = ""
    status: int | None = None
    reason: str = ""
    content_type: str = ""
    size_bytes: int = 0
    duration_ms: int = 0
    history: tuple[str, ...] = ()
    captured_xhr: list[dict[str, Any]] = field(default_factory=list)
    response: Any = None  # scrapling Response — never serialized, never returned


class ScraplingBackend:
    """Thin, honest adapter over Scrapling's fetchers/sessions.

    Concurrency safety: Scrapling's module-level one-off fetchers spin their own
    per-call sessions; named sessions use dedicated Scrapling session objects
    owned by :class:`core.web.sessions.WebSessionManager` and guarded by a lock.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ probe
    def status(self, strategy: FetchStrategy) -> dict[str, Any]:
        return dict(
            capabilities.probe().get(strategy.value, {"status": capabilities.NOT_INSTALLED, "detail": "unknown strategy"})
        )

    # ----------------------------------------------------------------- static
    def fetch_static(
        self,
        url: str,
        *,
        policy: WebSecurityPolicy,
        timeout: float = 20.0,
        headers: dict[str, str] | None = None,
        session: Any | None = None,
        stealthy_headers: bool = True,
    ) -> RawFetch:
        """Fast HTTP fetch via Scrapling Fetcher (browser TLS fingerprint)."""
        _ensure(FetchStrategy.STATIC)
        timeout = _full_timeout(timeout)
        started = time.monotonic()
        try:
            kwargs: dict[str, Any] = {
                "timeout": timeout,
                "stealthy_headers": stealthy_headers,
                # Belt: Scrapling itself refuses redirect chains that leave for
                # private/internal addresses. Suspenders: _to_raw re-validates
                # every redirect hop AND the final URL afterwards.
                "follow_redirects": "safe",
                "max_redirects": max(1, policy.max_redirects),
            }
            if headers:
                kwargs["headers"] = dict(headers)
            live_session = _scrapling_session(session, FetchStrategy.STATIC)
            if live_session is not None:
                response = live_session.get(url, **kwargs)
            else:
                from scrapling.fetchers import Fetcher  # lazy: optional dependency

                response = Fetcher.get(url, **kwargs)
        except (StrategyUnavailableError, SecurityBlockedError):
            raise
        except (ImportError, ModuleNotFoundError) as exc:
            # A transitive optional-dep failure (e.g. scrapling's static engine
            # importing playwright/patchright/browserforge) must degrade to a
            # typed 'strategy unavailable', not be misreported as a network error.
            raise StrategyUnavailableError(
                f"static acquisition dependency missing: {exc}", strategy=FetchStrategy.STATIC.value
            ) from exc
        except Exception as exc:  # curl_cffi network failures
            raise _raise_for_network_error(exc) from exc
        return self._to_raw(url, response, started, policy=policy)

    # ---------------------------------------------------------------- dynamic
    def fetch_dynamic(
        self,
        url: str,
        *,
        policy: WebSecurityPolicy,
        timeout: float = 45.0,
        wait_selector: str | None = None,
        network_idle: bool = True,
        capture_xhr: str | None = None,
        session: Any | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> RawFetch:
        """JS-rendered fetch via Scrapling DynamicFetcher (Playwright Chromium)."""
        _ensure(FetchStrategy.DYNAMIC)
        timeout = _full_timeout(timeout)
        started = time.monotonic()
        try:
            kwargs: dict[str, Any] = {
                # Scrapling's browser fetchers take milliseconds (Playwright);
                # Rover's budget is in seconds.
                "timeout": timeout * 1000.0,
                "network_idle": network_idle,
                "headless": True,
                "retries": 1,
                "page_setup": _make_page_setup(policy),
                "additional_args": dict(_SERVICE_WORKER_BLOCK),
            }
            if wait_selector:
                kwargs["wait_selector"] = wait_selector
            if capture_xhr:
                kwargs["capture_xhr"] = capture_xhr
            if extra_headers:
                kwargs["extra_headers"] = dict(extra_headers)
            live_session = _scrapling_session(session, FetchStrategy.DYNAMIC)
            if live_session is not None:
                _block_service_workers(live_session)
                response = live_session.fetch(url, **kwargs)
            else:
                from scrapling.fetchers import DynamicFetcher  # lazy: optional dependency

                response = DynamicFetcher.fetch(url, **kwargs)
        except (StrategyUnavailableError, SecurityBlockedError):
            raise
        except (ImportError, ModuleNotFoundError) as exc:
            raise StrategyUnavailableError(
                f"dynamic acquisition dependency missing: {exc}", strategy=FetchStrategy.DYNAMIC.value
            ) from exc
        except Exception as exc:
            raise _raise_for_network_error(exc) from exc
        raw = self._to_raw(url, response, started, policy=policy)
        raw.captured_xhr = _bundle_captured_xhr(getattr(response, "captured_xhr", None) or [], policy=policy)
        return raw

    # ---------------------------------------------------------------- stealth
    def fetch_stealth(
        self,
        url: str,
        *,
        policy: WebSecurityPolicy,
        timeout: float = 60.0,
        solve_cloudflare: bool = False,
        session: Any | None = None,
    ) -> RawFetch:
        """Hardened anti-bot fetch via Scrapling StealthyFetcher.

        Reaching this path requires the router to have decided stealth is
        *permitted and necessary* (spec §5) — the backend never escalates on
        its own.
        """
        _ensure(FetchStrategy.STEALTH)
        timeout = _full_timeout(timeout)
        started = time.monotonic()
        try:
            kwargs: dict[str, Any] = {
                # Scrapling's browser fetchers take milliseconds (Playwright);
                # Rover's budget is in seconds.
                "timeout": timeout * 1000.0,
                "headless": True,
                "retries": 1,
                "solve_cloudflare": bool(solve_cloudflare),
                "page_setup": _make_page_setup(policy),
                "additional_args": dict(_SERVICE_WORKER_BLOCK),
            }
            live_session = _scrapling_session(session, FetchStrategy.STEALTH)
            if live_session is not None:
                _block_service_workers(live_session)
                response = live_session.fetch(url, **kwargs)
            else:
                from scrapling.fetchers import StealthyFetcher  # lazy: optional dependency

                response = StealthyFetcher.fetch(url, **kwargs)
        except (StrategyUnavailableError, SecurityBlockedError):
            raise
        except (ImportError, ModuleNotFoundError) as exc:
            raise StrategyUnavailableError(
                f"stealth acquisition dependency missing: {exc}", strategy=FetchStrategy.STEALTH.value
            ) from exc
        except Exception as exc:
            raise _raise_for_network_error(exc) from exc
        return self._to_raw(url, response, started, policy=policy)

    # ---------------------------------------------------------------- parsing
    def parse_html(self, html: str, url: str = "") -> Any:
        """Wrap raw HTML in a Scrapling Selector (parser only — no network).

        Used by extraction so selector/adaptive power is available even when a
        page arrived through another route (cache, job pipeline, tests).
        """
        try:
            from scrapling.parser import Selector  # lazy: optional dependency
        except Exception as exc:  # pragma: no cover - covered by capability checks
            raise StrategyUnavailableError(f"scrapling parser unavailable: {exc}", strategy="parser") from exc
        return Selector(content=html, url=url or "about:blank")

    # ---------------------------------------------------------------- helpers
    def _to_raw(self, url: str, response: Any, started: float, *, policy: WebSecurityPolicy | None = None) -> RawFetch:
        headers = getattr(response, "headers", None) or {}
        content_type = ""
        try:
            content_type = str(headers.get("content-type") or headers.get("Content-Type") or "")
        except Exception:
            pass
        body = getattr(response, "body", b"") or b""
        size_bytes = len(body)
        final_url = getattr(response, "url", "") or url
        history = tuple(getattr(h, "url", "") or "" for h in (getattr(response, "history", None) or []))
        if policy is not None:
            # (1) Final-URL SSRF re-validation — the suspenders to Scrapling's
            # follow_redirects="safe" belt. A page can redirect a public host to
            # a private/loopback/blocked/disallowed target; refuse the *result*.
            self._revalidate_final_url(url, final_url, history, policy)
            # (2) Size cutoff — as early as the backend permits (curl_cffi has
            # already buffered the body; we reject before Rover retains/parses
            # it, so an oversized page never enters normalization/caching/memory).
            policy.check_response(size_bytes, content_type=content_type)
        return RawFetch(
            url=url,
            final_url=final_url,
            status=int(getattr(response, "status", 0) or 0),
            reason=str(getattr(response, "reason", "") or ""),
            content_type=content_type,
            size_bytes=size_bytes,
            duration_ms=int((time.monotonic() - started) * 1000),
            history=history,
            response=response,
        )

    @staticmethod
    def _revalidate_final_url(requested: str, final_url: str, history: tuple[str, ...], policy: WebSecurityPolicy) -> None:
        """Re-run the full security battery on the final URL and every hop.

        Any redirect hop that lands on a forbidden target aborts the fetch with
        a typed :class:`SecurityBlockedError` — never a leaked exception, and
        never a silently-accepted internal address.
        """
        for hop in (*history, final_url):
            if not hop:
                continue
            policy.check_final_url(hop, requested_url=requested, purpose="redirect")


def _bundle_captured_xhr(xhrs: list[Any], *, policy: WebSecurityPolicy | None = None) -> list[dict[str, Any]]:
    """Flatten Scrapling captured XHR responses into bounded plain dicts.

    When a policy is given, XHR URLs are re-validated and blocked targets are
    dropped so a captured subresource response can never smuggle data from a
    forbidden host.

    Only JSON-ish bodies are kept (spec §14: structured API data); each body is
    size-capped and still treated as untrusted data downstream.
    """
    out: list[dict[str, Any]] = []
    for xhr in xhrs:
        try:
            url = str(getattr(xhr, "url", "") or "")
            if policy is not None:
                try:
                    policy.check_final_url(url, purpose="captured-xhr")
                except Exception:
                    continue
            body = getattr(xhr, "body", b"") or b""
            if len(body) > 256 * 1024:
                continue
            import json

            try:
                data = json.loads(body.decode("utf-8", errors="replace"))
            except Exception:
                continue  # non-JSON XHR (images, blobs) is not worth keeping
            out.append(
                {
                    "url": url,
                    "status": int(getattr(xhr, "status", 0) or 0),
                    "json": data,
                }
            )
        except Exception:
            continue
    return out


backend = ScraplingBackend()
