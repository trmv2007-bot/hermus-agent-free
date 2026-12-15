"""Shared gateway runtime state and helpers.

Extracted from the gateway monolith so the per-concern router modules can
import agent-registry state without circular imports. ``gateway.gateway``
re-exports everything here for backward compatibility.
"""

from __future__ import annotations

import hmac
import os

from fastapi import Request

from core.agent import RoverAgent
from core.config import config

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


def _check_gateway_auth(request: Request, x_rover_token: str | None = None) -> None:
    """Optional gateway token auth via ROVER_GATEWAY_TOKEN / config.gateway_api_token.

    Used as a FastAPI dependency on the control-plane HTTP routers. When no token is
    configured the gateway stays open (local default); when ``ROVER_GATEWAY_TOKEN``
    or ``config.gateway_api_token`` is set, every gated HTTP route requires it. A
    missing or wrong token raises ``HTTPException`` so the request is rejected before
    any handler runs. (Note: a dependency that merely *returns* a ``Response`` does
    not short-circuit in FastAPI — it must raise.)

    Must only be applied to routers whose routes are all HTTP. WebSocket routes must
    live on a separate, ungated router (or self-authenticate) because a WS route
    cannot inject ``request: Request``.
    """
    from fastapi import HTTPException

    expected = config.gateway_api_token or os.getenv("ROVER_GATEWAY_TOKEN")
    if not expected:
        return None  # open (local default)
    provided = x_rover_token or request.headers.get("X-Rover-Token") or request.query_params.get("token")
    if not _token_matches(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized - set X-Rover-Token header")
    return None


#: Addresses that mean "this machine". A dual-stack listener reports an IPv4
#: loopback peer as ``::ffff:127.0.0.1``; ``localhost`` is what an in-process
#: ASGI test client answers when it is asked for a peer.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "0:0:0:0:0:0:0:1", "localhost"})

#: The refusal a pointer route gives a caller that is not this machine. One
#: sentence: what was refused, where the request came from, and what to do.
POINTER_REFUSAL = (
    "Moving or clicking the mouse is local-only, and this request came from {peer} rather than from this machine, "
    "so it is refused — run it on the PC itself (for example `rover presence cursor click`) and let other devices use chat."
)


def _is_loopback(host: str | None) -> bool:
    name = str(host or "").strip().strip("[]").lower()
    if name.startswith("::ffff:"):
        name = name[7:]
    return name in _LOOPBACK_HOSTS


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
    if not _is_loopback(peer) or (forwarded and not _is_loopback(forwarded)):
        raise HTTPException(status_code=403, detail=POINTER_REFUSAL.format(peer=forwarded or peer))
    _check_gateway_auth(request)


def pointer_security() -> dict[str, str]:
    """What pointer control answers for, in the words the room shows once.

    An install with no token is open on purpose (local default), so it has to be
    visible instead of silent: the room says it, and the mouse stays local either
    way.
    """
    token_set = bool(config.gateway_api_token or os.getenv("ROVER_GATEWAY_TOKEN"))
    if token_set:
        note = "pointer local-only; a gateway token is required"
    else:
        note = "pointer local-only; no gateway token, so your network can chat here but never touch the mouse"
    return {"pointer": "local-only", "gateway_token": "set" if token_set else "unset", "note": note}


def ws_token_ok(websocket) -> bool:
    """Authenticate a WebSocket upgrade against the optional gateway token.

    WS routes cannot use the ``_check_gateway_auth`` FastAPI dependency (a
    WebSocket handler cannot inject ``Request``), so every WS endpoint calls
    this instead. Single-sourcing it here means the policy — open when no
    token is configured, constant-time match otherwise, token accepted from
    ``?token=`` or ``X-Rover-Token`` — has exactly one owner.

    Returns ``True`` when no token is configured (local default) or the client
    presented a matching one.
    """
    expected = config.gateway_api_token or os.getenv("ROVER_GATEWAY_TOKEN")
    if not expected:
        return True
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
