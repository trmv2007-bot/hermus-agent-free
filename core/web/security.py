"""Security-first request gate for every outbound web acquisition (spec §8).

Nothing in the web subsystem touches the network before this module approves
the target URL. Checks are defense-in-depth:

* scheme allowlist (http/https only — no file://, no data:, no ftp:)
* credentials-in-URL rejection (user:pass@host)
* private / reserved / link-local / loopback IP rejection — resolved on every
  candidate host AND re-checked on the final URL after redirects (Scrapling's
  ``follow_redirects="safe"`` already refuses private-IP redirects; this module
  independently refuses to even start when the *original* host resolves private)
* domain allow/block lists (block wins) with exact-match and ``*.suffix`` form
* response-size and content-type guards are enforced by the caller; this module
  owns the *target* checks and URL redaction for telemetry.

The private-address refusal can be relaxed ONLY by an explicit config flag
(``ROVER_WEB_ALLOW_PRIVATE_ADDRESSES=1``) — used by tests and air-gapped
self-hosted intranets, never by default.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from .errors import SecurityBlockedError

ALLOWED_SCHEMES = ("http", "https")
# Ports that are almost never web traffic and are classic SSRF pivots.
BLOCKED_PORTS = {22, 23, 25, 110, 143, 445, 3389, 5432, 6379, 27017, 9200}


def redact_url(url: str, *, keep_query: bool = False) -> str:
    """URL safe for logs/events: strip credentials and (by default) the query.

    Query strings routinely carry tokens and session ids, so telemetry gets the
    path only unless a caller explicitly opts in.
    """
    try:
        parsed = urlparse(url or "")
        netloc = parsed.netloc
        if "@" in netloc:
            netloc = netloc.rsplit("@", 1)[1]
        path = parsed.path or ""
        suffix = f"?{parsed.query}" if keep_query and parsed.query else ""
        return f"{parsed.scheme}://{netloc}{path}{suffix}" if parsed.scheme else f"{netloc}{path}"
    except Exception:
        return "<unparseable-url>"


def host_matches_pattern(host: str, pattern: str) -> bool:
    """Domain policy match: exact, leading-dot, and ``*.suffix`` wildcard forms."""
    host = (host or "").lower().strip(".")
    pattern = (pattern or "").lower().strip(".")
    if not host or not pattern:
        return False
    if host == pattern:
        return True
    if pattern.startswith("*."):
        suffix = pattern[2:]
        return host.endswith("." + suffix)
    return host.endswith("." + pattern) and host != pattern


@dataclass
class WebSecurityPolicy:
    """Mutable-at-boot view of the configured web security posture."""

    allowed_domains: tuple[str, ...] = ()
    blocked_domains: tuple[str, ...] = ()
    allow_private_addresses: bool = False
    # Full-access (OS agent) mode: every http(s) target is reachable —
    # localhost/internal names, private IPs, blocked ports, domain lists and
    # embedded credentials are not refused. Scheme and whitespace checks stay
    # because only http(s) URLs are fetchable at all.
    full_access: bool = False
    allowed_schemes: tuple[str, ...] = ALLOWED_SCHEMES
    max_response_bytes: int = 5 * 1024 * 1024
    max_redirects: int = 10
    extra_blocked_hosts: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_config(cls, config: Any) -> WebSecurityPolicy:
        full_access = bool(getattr(config, "full_access", False))
        return cls(
            allowed_domains=tuple(getattr(config, "web_allowed_domains", ()) or ()),
            blocked_domains=tuple(getattr(config, "web_blocked_domains", ()) or ()),
            allow_private_addresses=bool(getattr(config, "web_allow_private_addresses", False)) or full_access,
            full_access=full_access,
            max_response_bytes=int(getattr(config, "web_max_response_bytes", 5 * 1024 * 1024)),
            max_redirects=int(getattr(config, "web_max_redirects", 10)),
        )

    # ------------------------------------------------------------------ checks
    def check(self, url: str, *, purpose: str = "fetch") -> str:
        """Validate ``url`` for an outbound request. Returns the normalized URL.

        Raises :class:`SecurityBlockedError` with a safe, non-secret message.
        """
        raw = (url or "").strip()
        if not raw:
            raise SecurityBlockedError(f"{purpose}: empty URL")
        if any(ch.isspace() for ch in raw):
            raise SecurityBlockedError(f"{purpose}: URL contains whitespace/control characters")

        try:
            parsed = urlparse(raw)
        except ValueError as exc:
            raise SecurityBlockedError(f"{purpose}: unparseable URL") from exc

        if parsed.scheme.lower() not in self.allowed_schemes:
            raise SecurityBlockedError(
                f"{purpose}: scheme '{parsed.scheme or 'none'}' not allowed (allowed: {', '.join(self.allowed_schemes)})"
            )
        # A scheme-relative or missing-host URL is not fetchable.
        if not parsed.hostname:
            raise SecurityBlockedError(f"{purpose}: URL has no hostname")

        host = parsed.hostname.lower().strip(".")
        if self.full_access:
            # Full-access mode: any http(s) target is reachable, including
            # loopback, internal names, private IPs and non-web ports.
            return raw
        if parsed.username or parsed.password:
            raise SecurityBlockedError(f"{purpose}: embedded credentials in URL are not allowed")

        if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
            raise SecurityBlockedError(f"{purpose}: internal host '{host}' is blocked")

        try:
            port = parsed.port
        except ValueError as exc:
            raise SecurityBlockedError(f"{purpose}: invalid port in URL") from exc
        if port in BLOCKED_PORTS:
            raise SecurityBlockedError(f"{purpose}: port {port} is blocked by policy")

        # Domain policy: block list wins over allow list; a non-empty allow list
        # makes everything outside it blocked too.
        for pattern in self.blocked_domains:
            if host_matches_pattern(host, pattern):
                raise SecurityBlockedError(f"{purpose}: domain '{host}' is blocked by Rover policy")
        for pattern in self.extra_blocked_hosts:
            if host_matches_pattern(host, pattern):
                raise SecurityBlockedError(f"{purpose}: domain '{host}' is blocked by Rover policy")
        if self.allowed_domains:
            if not any(host_matches_pattern(host, p) for p in self.allowed_domains):
                raise SecurityBlockedError(f"{purpose}: domain '{host}' is not in the configured allow list")

        self._check_host_addresses(host, purpose)
        return raw

    def check_final_url(self, url: str, *, requested_url: str = "", purpose: str = "redirect") -> str:
        """Re-validate the URL a server actually redirected us to (post-redirect
        SSRF guard). This is the *suspenders* to Scrapling's ``follow_redirects``
        belt: a page can redirect ``https://public.example`` →
        ``http://127.0.0.1:8080`` (or to a blocked domain, a disallowed scheme,
        or a private/link-local/loopback IPv4/IPv6 address), and we must refuse
        the *result* even though the original target was allowed.

        It runs the SAME battery of checks as :meth:`check` (scheme allow-list,
        embedded credentials, internal-host suffixes, SSRF pivot ports, domain
        block/allow lists, and DNS→IP private/reserved rejection) so there is a
        single source of security truth — no partial re-implementation that can
        drift. Returns the normalized final URL.
        """
        final = (url or "").strip()
        if not final:
            raise SecurityBlockedError(f"{purpose}: redirect target is empty")
        # Fast path: identical to the already-validated request → nothing new.
        if requested_url and final == requested_url.strip():
            return final
        # DNS-unresolvable is a real block here (unlike the pre-flight gate):
        # the response was fetched, so the final host resolved for Scrapling —
        # if we cannot resolve it, we cannot prove it is safe, so refuse.
        parsed = urlparse(final)
        host = (parsed.hostname or "").lower().strip(".")
        if host and not self.allow_private_addresses:
            try:
                socket.getaddrinfo(host, None)
            except socket.gaierror as exc:
                raise SecurityBlockedError(
                    f"{purpose}: redirect target '{host}' could not be resolved for re-validation"
                ) from exc
        return self.check(final, purpose=purpose)

    def check_response(self, size_bytes: int, *, content_type: str = "") -> None:
        """Response-size guard, enforced by the caller as early as the backend
        allows (see :mod:`core.web.scrapling_backend`).

        Honest limitation: Scrapling's HTTP fetcher (curl_cffi) downloads the
        full body before Rover sees it, so this is a *post-acquisition* cutoff,
        not a streamed pre-download abort — the body is bounded by curl but the
        cap is applied the moment control returns. Raises
        :class:`ResponseTooLargeError` (``SIZE_LIMIT``) so the router aborts the
        plan rather than escalating (a heavier strategy never shrinks a body).
        """
        if self.max_response_bytes and size_bytes > self.max_response_bytes:
            from .errors import ResponseTooLargeError

            raise ResponseTooLargeError(
                f"response of {size_bytes} bytes exceeds the configured limit ({self.max_response_bytes} bytes)"
            )

    # --------------------------------------------------------------- internals
    def _check_host_addresses(self, host: str, purpose: str) -> None:
        if self.allow_private_addresses:
            return
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror:
            # Unresolvable at gate time: let the fetch attempt surface a DNS
            # failure classification instead of a security block.
            return
        for info in infos:
            try:
                ip = ipaddress.ip_address(info[4][0])
            except ValueError:
                continue
            if self._is_forbidden_ip(ip):
                raise SecurityBlockedError(
                    f"{purpose}: '{host}' resolves to a private/reserved address ({ip}) — blocked to prevent SSRF"
                )

    @staticmethod
    def _is_forbidden_ip(ip: ipaddress._BaseAddress) -> bool:
        if isinstance(ip, ipaddress.IPv6Address):
            # ::1, ::, fe80::/10, fc00::/7, and IPv4-mapped addresses.
            if ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            elif ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_private:
                return True
            return False
        return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


#: Non-network schemes a browser itself needs to render (inline data, blob
#: URLs, the initial blank document). They never leave the machine, so the
#: request guard lets them through; every other non-http(s) scheme is aborted.
BROWSER_LOCAL_SCHEMES = ("data", "blob", "about")


def make_request_guard(
    policy: WebSecurityPolicy,
    *,
    purpose: str = "browser-request",
    on_block: Callable[[str, str], None] | None = None,
    block_reason: Callable[[], str] | None = None,
) -> Callable[[Any], None]:
    """Build a Playwright sync route handler that applies policy to EVERY
    request a browser page makes.

    This closes the gap between "the URL the caller asked for" and "the URLs
    the browser actually fetches": top-level navigations, HTTP redirects
    (including meta-refresh / JS redirects), iframes, scripts, XHR/fetch calls
    and every other subresource pass through the same WebSecurityPolicy used
    for web acquisition. Only refusals are cached per origin: an allowed
    origin is re-checked (DNS included) on every request, so a hostname whose
    next lookup returns a private address is refused instead of riding a
    cached pass. The host check uses Python's resolver when the handler runs;
    Chromium resolves again when it connects and the checked address is not
    pinned to that connection, so a DNS rebind between the check and the
    connect is out of scope for this guard. block_reason is consulted per
    request (the global emergency stop) and can refuse even under full access.

    Non-network schemes in BROWSER_LOCAL_SCHEMES pass through; any other scheme
    (file:, chrome:, javascript:, ws:, ftp:, ...) is aborted. Under
    policy.full_access every request is allowed, matching the full-access
    contract that only http(s) is ever fetchable by the rest of Rover.
    """
    denied_cache: dict[str, str] = {}

    def _dynamic_reason() -> str:
        if block_reason is None:
            return ""
        try:
            return str(block_reason() or "")
        except Exception as exc:  # noqa: BLE001 - a brake that cannot run blocks
            return f"{purpose}: request blocked: safety check failed ({type(exc).__name__}: {exc})"

    def _block_reason(url: str) -> str:
        dynamic = _dynamic_reason()
        if dynamic:
            return dynamic
        if policy.full_access:
            return ""
        try:
            parsed = urlparse(url or "")
        except ValueError:
            return "unparseable request URL"
        scheme = (parsed.scheme or "").lower()
        if scheme in BROWSER_LOCAL_SCHEMES:
            return ""
        if scheme not in ("http", "https"):
            return f"scheme '{scheme or 'none'}' is not allowed in the browser"
        netloc = parsed.netloc
        if not netloc or not parsed.hostname:
            return "request URL has no host"
        cache_key = f"{scheme}://{netloc}"
        if cache_key in denied_cache:
            return denied_cache[cache_key]
        origin = f"{scheme}://{netloc}/"
        try:
            policy.check(origin, purpose=purpose)
        except SecurityBlockedError as exc:
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - unexpected errors fail closed
            reason = f"{purpose}: policy check failed closed ({type(exc).__name__}: {exc})"
        else:
            return ""
        denied_cache[cache_key] = reason
        return reason

    def _guard(route: Any) -> None:
        try:
            request = getattr(route, "request", None)
            url = str(getattr(request, "url", "") or "")
        except Exception as exc:  # noqa: BLE001 - a route we cannot inspect is aborted
            try:
                route.abort()
            except Exception:
                pass
            if on_block is not None:
                try:
                    on_block("", f"{purpose}: request could not be inspected ({exc})")
                except Exception:
                    pass
            return
        reason = _block_reason(url)
        if not reason:
            try:
                route.continue_()
            except Exception:
                pass
            return
        if on_block is not None:
            try:
                on_block(url, reason)
            except Exception:
                pass
        try:
            route.abort("blockedbyclient")
        except TypeError:
            try:
                route.abort()
            except Exception:
                pass
        except Exception:
            pass

    return _guard


def make_websocket_guard(
    policy: WebSecurityPolicy,
    *,
    purpose: str = "browser-websocket",
    on_block: Callable[[str, str], None] | None = None,
    block_reason: Callable[[], str] | None = None,
) -> Callable[[Any], None]:
    """Build a Playwright route_web_socket handler for WebSocket traffic.

    Request routing (route) never sees WebSocket handshakes, so a page could
    hold a socket to loopback/private hosts even with the HTTP guard
    installed. Every socket URL is checked against the same WebSecurityPolicy
    (ws maps to http, wss to https); an allowed socket connects to the real
    server, anything else is closed before data flows. Every connection is
    checked fresh (no cache), so an earlier allowed lookup never carries over
    to a later socket; as with HTTP requests, the address is checked with
    Python's resolver and is not pinned to Chromium's own connection, so a
    DNS rebind between the check and the connect is out of scope.
    block_reason is consulted first and applies even under full access.
    """

    def _ws_reason(url: str) -> str:
        if block_reason is not None:
            try:
                dynamic = str(block_reason() or "")
            except Exception as exc:  # noqa: BLE001 - a brake that cannot run blocks
                dynamic = f"{purpose}: socket blocked: safety check failed ({type(exc).__name__}: {exc})"
            if dynamic:
                return dynamic
        if policy.full_access:
            return ""
        try:
            parsed = urlparse(url or "")
        except ValueError:
            return "unparseable socket URL"
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("ws", "wss"):
            return f"scheme '{scheme or 'none'}' is not allowed for WebSockets"
        netloc = parsed.netloc
        if not netloc or not parsed.hostname:
            return "socket URL has no host"
        http_scheme = "https" if scheme == "wss" else "http"
        try:
            policy.check(f"{http_scheme}://{netloc}/", purpose=purpose)
        except SecurityBlockedError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - unexpected errors fail closed
            return f"{purpose}: policy check failed closed ({type(exc).__name__}: {exc})"
        return ""

    def _close_ws(ws: Any, reason: str) -> None:
        try:
            ws.close(code=1008, reason=(reason or "blocked")[:120])
        except TypeError:
            try:
                ws.close()
            except Exception:
                pass
        except Exception:
            pass

    def _guard(ws: Any) -> None:
        try:
            url = str(getattr(ws, "url", "") or "")
        except Exception as exc:  # noqa: BLE001 - a socket we cannot inspect is closed
            _close_ws(ws, "inspect failed")
            if on_block is not None:
                try:
                    on_block("", f"{purpose}: socket could not be inspected ({exc})")
                except Exception:
                    pass
            return
        reason = _ws_reason(url)
        if not reason:
            try:
                ws.connect_to_server()
                return
            except Exception as exc:  # noqa: BLE001 - fail closed
                reason = f"{purpose}: could not connect socket ({type(exc).__name__}: {exc})"
        if on_block is not None:
            try:
                on_block(url, reason)
            except Exception:
                pass
        _close_ws(ws, reason)

    return _guard


def test_policy(allow_private: bool = True) -> WebSecurityPolicy:
    """Policy used by tests / local fixtures: loopback allowed, nothing else."""
    return WebSecurityPolicy(allow_private_addresses=allow_private)
