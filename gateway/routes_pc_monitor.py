"""PC monitor control API: status, start, stop.

Monitoring is read-only observation (screen diff + local vision + system
health), so the routes only need the usual control-plane gate on the router and
the local-peer guard every /computer write route carries.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from gateway.context import require_local_pointer

router = APIRouter()


@router.get("/computer/monitor/status", dependencies=[Depends(require_local_pointer)])
async def pc_monitor_status():
    """Current monitor state: active flag, last observation, telemetry, alerts."""
    from core.computer.monitor import get_pc_monitor

    return {"ok": True, **get_pc_monitor().status()}


@router.post("/computer/monitor/start", dependencies=[Depends(require_local_pointer)])
async def pc_monitor_start():
    """Start watching the PC (screen + system health). Idempotent."""
    from core.computer.monitor import handle_monitor_intent

    result = handle_monitor_intent("monitor my PC") or {"ok": False, "message": "monitor unavailable"}
    result = dict(result)
    result.pop("intent", None)
    return result


@router.post("/computer/monitor/stop", dependencies=[Depends(require_local_pointer)])
async def pc_monitor_stop():
    """Stop watching the PC and let the overlay go back to sleep."""
    from core.computer.monitor import handle_monitor_intent

    result = handle_monitor_intent("stop monitoring") or {"ok": False, "message": "monitor unavailable"}
    result = dict(result)
    result.pop("intent", None)
    return result
