"""Live browser routes: the one shared Playwright session, driven by /browse and the Room.

Mounted by ``gateway.gateway`` behind the same auth gate as every other
control-plane router, so with a token configured each call sends
``X-Rover-Token`` (the page and the Room fetch, never a bare <img>).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

router = APIRouter(prefix="/browser", tags=["browser"])


def _session():
    from core.browser_session import get_browser_session

    return get_browser_session()


@router.get("/status")
async def browser_status():
    """Current page state (no Playwright call; just the session's snapshot)."""
    return await asyncio.to_thread(lambda: _session().status())


@router.get("/frame")
async def browser_frame():
    """The latest viewport frame as JPEG. 204 when no page is open yet."""
    data, seq = await asyncio.to_thread(lambda: _session().frame_bytes())
    if not data:
        return Response(status_code=204)
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0", "X-Browser-Seq": str(seq)},
    )


@router.post("/open")
async def browser_open(payload: dict | None = None):
    payload = payload if isinstance(payload, dict) else {}
    raw = str(payload.get("url") or "").strip()
    if not raw:
        return JSONResponse({"success": False, "error": "Type an address or a search first."}, status_code=400)
    from core.browser_session import normalize_url

    _, error = normalize_url(raw)
    if error:
        return JSONResponse({"success": False, "error": error}, status_code=400)
    from core.emergency_stop import emergency_stop_block_reason

    stop = emergency_stop_block_reason()
    if stop:
        return JSONResponse(
            {"success": False, "error": stop, "error_code": "EMERGENCY_STOP", "emergency_stop": True}, status_code=423
        )
    result: Any = await asyncio.to_thread(_session().open, raw)
    if not result.get("success"):
        if result.get("emergency_stop"):
            result.setdefault("error_code", "EMERGENCY_STOP")
            return JSONResponse(result, status_code=423)
        if result.get("blocked"):
            return JSONResponse(result, status_code=403)
        return JSONResponse(result, status_code=502)
    return result


@router.post("/action")
async def browser_action(payload: dict | None = None):
    payload = payload if isinstance(payload, dict) else {}
    kind = str(payload.get("action") or payload.get("kind") or "").strip().lower()
    from core.browser_session import ACTION_KINDS

    if kind not in ACTION_KINDS:
        return JSONResponse({"success": False, "error": f"Unknown browser action: {kind or '(none)'}"}, status_code=400)
    from core.emergency_stop import emergency_stop_block_reason

    stop = emergency_stop_block_reason()
    if stop:
        return JSONResponse(
            {"success": False, "error": stop, "error_code": "EMERGENCY_STOP", "emergency_stop": True}, status_code=423
        )
    params = {k: v for k, v in payload.items() if k not in {"action", "kind"}}
    result: Any = await asyncio.to_thread(lambda: _session().action(kind, **params))
    if not result.get("success"):
        if result.get("emergency_stop"):
            result.setdefault("error_code", "EMERGENCY_STOP")
            return JSONResponse(result, status_code=423)
        status = 409 if "No page is open" in str(result.get("error") or "") else 502
        return JSONResponse(result, status_code=status)
    return result


@router.post("/close")
async def browser_close():
    return await asyncio.to_thread(lambda: _session().close())
