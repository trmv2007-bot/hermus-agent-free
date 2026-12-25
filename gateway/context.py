"""Shared gateway runtime state and helpers.

Extracted from the gateway monolith so the per-concern router modules can
import agent-registry state without circular imports. ``gateway.gateway``
re-exports everything here for backward compatibility.
"""

from __future__ import annotations

import hmac
import os
import re

from fastapi import Request

from core.agent import RoverAgent
from core.config import config
from core.turn_origin import LOOPBACK_HOSTS, REQUEST_POINTER_REFUSAL, is_loopback

AGENTS: dict[str, RoverAgent] = {}


def get_agent_for_user(
    platform: str,
    user_id: str,
    model: str = None,
    mode: str = "agent",
    api_key: str = None,
    base_url: str = None,
) -> RoverAgent:
    # Keep web sessions unpinned so the canonical ModelGateway can honor
    # the dashboard selection and dynamic runtime catalog. Use the currently
    # resolved deployment in the cache key so a model change gets a new agent.
    cache_model = model
    if not cache_model:
        try:
            from core.models import get_model_gateway

            selected_provider, selected_model = get_model_gateway().resolve_model("default")
            cache_model = f"{selected_provider}/{selected_model}" if selected_provider and selected_model else "auto"
        except Exception:
            cache_model = "auto"

    key = f"{platform}:{user_id}:{mode}:{cache_model}:{base_url or ''}"
    if key not in AGENTS:
        AGENTS[key] = RoverAgent(
            model=model,
            session_id=f"{platform}_{user_id}_{os.urandom(4).hex()}",
            mode=mode,
            api_key=api_key,
            base_url=base_url,
        )
    # The presence layer is user-aware for local continuity notes. Keep the
    # identity global to this self-hosted instance, but associate active turns
    # with the session owner so the dashboard can explain who is being served.
    AGENTS[key].user_id = str(user_id or "anonymous")
    AGENTS[key].platform = str(platform or "api")
    return AGENTS[key]


def _agent_factory(platform: str, user_id: str, model: str = None, mode: str = "agent"):
    return get_agent_for_user(platform, user_id, model=model, mode=mode)


def _token_matches(provided: str | None, expected: str) -> bool:
    """Constant-time token comparison to avoid timing side channels."""
    return hmac.compare_digest(str(provided or ""), str(expected))


#: In-process peers: Starlette's TestClient ("testclient") and a scope that names no
#: socket peer at all (a direct call, not a request that arrived on a wire). Neither
#: is a network hop, so they count as this machine — never a real socket peer.
_NON_NETWORK_PEERS = frozenset({"testclient", "unknown"})

#: Refusal when no token is configured and the caller is not this machine.
REMOTE_NO_TOKEN_REFUSAL = (
    "Forbidden - this gateway has no token configured, so it only answers requests from this machine. "
    "Set ROVER_GATEWAY_TOKEN to allow other devices."
)

#: Browser transports that cannot attach a request header keep accepting ?token=:
#: EventSource GET streams (WS upgrades are handled by ``ws_token_ok``). The
#: Electron-loaded presence page and its assets are the one navigation exception,
#: because their URLs are rendered before any script can add a header.
_QUERY_TOKEN_SSE = (
    re.compile(r"^/stream/run/[^/]+$"),
    re.compile(r"^/jobs/[^/]+/events$"),
)


def _scope_peer(conn) -> str:
    """The TCP peer from an ASGI scope, or "unknown" for an in-process call."""
    scope = getattr(conn, "scope", None)
    client = scope.get("client") if isinstance(scope, dict) else None
    if isinstance(client, (tuple, list)) and client:
        return str(client[0] or "unknown")
    return "unknown"


def _first_forwarded(conn) -> str:
    """The first X-Forwarded-For hop, when the caller sent one."""
    headers = getattr(conn, "headers", None)
    try:
        raw = headers.get("x-forwarded-for") if headers is not None else ""
    except (AttributeError, TypeError):
        raw = ""
    return str(raw or "").split(",")[0].strip()


def _is_local_connection(conn) -> bool:
    """True for a loopback/in-process peer; a forwarded remote hop makes it remote."""
    peer = _scope_peer(conn)
    forwarded = _first_forwarded(conn)
    if forwarded and forwarded not in _NON_NETWORK_PEERS and not _is_loopback(forwarded):
        return False
    return peer in _NON_NETWORK_PEERS or _is_loopback(peer)


def _allows_query_token(request: Request) -> bool:
    """The only HTTP routes that accept ?token= (what a browser cannot put in a header)."""
    if request.method.upper() not in ("GET", "HEAD"):
        return False
    path = request.url.path.rstrip("/") or "/"
    if path == "/api/presence/stream" or path == "/presence/overlay" or path.startswith("/presence/overlay/"):
        return True
    return any(pattern.match(path) for pattern in _QUERY_TOKEN_SSE)


def _check_gateway_auth(request: Request) -> None:
    """Gateway auth for every gated HTTP route: token when set, this machine when not.

    When ``ROVER_GATEWAY_TOKEN`` / ``config.gateway_api_token`` is configured the
    caller must present it in the ``X-Rover-Token`` header (constant-time match).
    ``?token=`` is accepted only on the few transports that cannot set a header:
    EventSource streams (``/stream/run/...``, ``/jobs/.../events``,
    ``/api/presence/stream``) and the Electron-loaded presence page with its
    assets; every other HTTP route ignores a query token, so it cannot leak as a
    general-purpose credential in URLs and logs. When no token is configured the
    route answers only this machine (loopback or in-process peer), so an install
    that was deliberately exposed without a token is not an open control plane; any
    other peer gets 403 before a handler runs.

    Used as a FastAPI dependency on the control-plane HTTP routers; raises
    ``HTTPException`` (a dependency that merely *returns* a ``Response`` does not
    short-circuit in FastAPI — it must raise). Must only be applied to routers whose
    routes are all HTTP. WebSocket routes must live on a separate, ungated router
    and use :func:`ws_token_ok`, because a WS route cannot inject ``request: Request``.
    """
    from fastapi import HTTPException

    expected = config.gateway_api_token or os.getenv("ROVER_GATEWAY_TOKEN")
    if not expected:
        if not _is_local_connection(request):
            raise HTTPException(status_code=403, detail=REMOTE_NO_TOKEN_REFUSAL)
        return None
    provided = request.headers.get("X-Rover-Token")
    if not provided and _allows_query_token(request):
        provided = request.query_params.get("token")
    if not _token_matches(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized - set X-Rover-Token header")
    return None


#: What "this machine" means, and the sentence a pointer route refuses with, are
#: owned by :mod:`core.turn_origin` — the same notion the turn-level pointer guard
#: reads, so a route and a turn can never disagree about where a request came from.
_LOOPBACK_HOSTS = LOOPBACK_HOSTS
POINTER_REFUSAL = REQUEST_POINTER_REFUSAL
_is_loopback = is_loopback


def pointer_peer(request: Request) -> str:
    """The address this request arrived from — the peer the kernel accepted.

    A header is written by whoever sent it. The peer address is not, so the
    pointer guard judges by this and never by ``X-Forwarded-For`` alone.
    """
    client = request.scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        return str(client[0] or "unknown")
    return "unknown"


def require_local_pointer(request: Request) -> None:
    """Dependency for every route that presses, moves or drags the real pointer.

    Two rules, in this order:

    1. **The peer must be this machine.** A click is a different class of action
       from a chat message: a device that can reach the port may talk to the
       room, never operate the mouse. Refused before any handler runs, so no
       pointer call can be entered.
    2. **The token, when one is configured.** Reuses :func:`_check_gateway_auth`,
       so the token policy keeps exactly one owner: unset means an open local
       install, set means a pointer request must carry it.

    Forwarded addresses only ever tighten the rule: when a request that looks
    loopback carries ``X-Forwarded-For`` naming another host, a proxy is in
    front of the listener and the real caller is that host.
    """
    from fastapi import HTTPException

    peer = pointer_peer(request)
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    full_access = False
    try:
        from core.config import config as _config

        full_access = bool(getattr(_config, "full_access", False))
    except Exception:  # noqa: BLE001 - a config we cannot read never widens access
        full_access = False
    if not full_access and (not _is_loopback(peer) or (forwarded and not _is_loopback(forwarded))):
        raise HTTPException(status_code=403, detail=POINTER_REFUSAL.format(peer=forwarded or peer))
    _check_gateway_auth(request)


def pointer_security() -> dict[str, str]:
    """What pointer control answers for, in the words the room shows once.

    An install with no token is local-only on purpose, so it has to be visible
    instead of silent: the room says it, and the mouse stays local either way.
    """
    token_set = bool(config.gateway_api_token or os.getenv("ROVER_GATEWAY_TOKEN"))
    if token_set:
        note = "pointer local-only; a gateway token is required"
    else:
        note = (
            "pointer local-only; no gateway token, so the gateway only answers this machine "
            "and nothing on the network can touch the mouse"
        )
    return {"pointer": "local-only", "gateway_token": "set" if token_set else "unset", "note": note}


def ws_token_ok(websocket) -> bool:
    """Authenticate a WebSocket upgrade against the optional gateway token.

    WS routes cannot use the ``_check_gateway_auth`` FastAPI dependency (a
    WebSocket handler cannot inject ``Request``), so every WS endpoint calls
    this instead. Single-sourcing it here means the policy has exactly one owner:

    * token configured — constant-time match; the token may come from ``?token=``
      or ``X-Rover-Token`` because a browser cannot set a header on a WebSocket
      handshake;
    * no token configured — only this machine (loopback or in-process peer) may
      connect; any other peer is refused and the route closes with 1008.
    """
    expected = config.gateway_api_token or os.getenv("ROVER_GATEWAY_TOKEN")
    if not expected:
        return _is_local_connection(websocket)
    provided = websocket.query_params.get("token") or websocket.headers.get("X-Rover-Token")
    return _token_matches(provided, expected)


def _agent_chat(agent, text: str, *, on_event=None, stream: bool = False, steer_source=None) -> dict:
    """Call ``agent.chat`` with only the keyword arguments it actually accepts.

    Agents are pluggable here — custom API profiles, older builds, test fakes —
    so the gateway must not assume the streaming/event kwargs exist.
    ``steer_source`` (drained mid-run instructions from the run bus) is passed
    through when the agent supports it.
    """
    import inspect

    kwargs: dict[str, object] = {}
    try:
        params = inspect.signature(agent.chat).parameters
    except (TypeError, ValueError):
        params = {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        params = {name: None for name in ("on_event", "stream", "should_cancel", "steer_source")}
    if on_event is not None and "on_event" in params:
        kwargs["on_event"] = on_event
    if stream and "stream" in params:
        kwargs["stream"] = True
    if on_event is not None and "should_cancel" in params:
        kwargs["should_cancel"] = lambda: False
    if steer_source is not None and "steer_source" in params:
        kwargs["steer_source"] = steer_source
    try:
        return agent.chat(text, **kwargs) if kwargs else agent.chat(text)
    except TypeError:
        return agent.chat(text)
