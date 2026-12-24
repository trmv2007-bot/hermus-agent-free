"""The "Rover learned" surface: lessons, skills and proposals in one read-only view.

``GET /api/v1/learned`` aggregates the stores that already own the data:
lessons from ``data/memory.db`` (read-only sqlite), generated skills from the
skill-forge registry, and Personal Space proposals from
``data/personal_space.json``. It is built by ``core.learned_report`` and never
writes, never creates a store, and never calls a model.

Approve/reject for pending proposals already exists on the Personal Space
router (``POST /personal-space/proposals/{id}/approve`` and ``.../dismiss``);
this router only returns those paths beside each proposal instead of adding a
second approval workflow. Lessons have no approval concept in their data model.

Mounted under the same gateway gate as every other control-plane router
(``_check_gateway_auth`` in ``gateway.gateway``): when a token is configured the
caller sends ``X-Rover-Token``; with no token only this machine is served.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from core import learned_report

router = APIRouter(prefix="/api/v1", tags=["learned"])


@router.get("/learned")
def learned_summary(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    """Lessons, skills, and proposals with counts; missing stores read empty, never 500."""
    return learned_report.build_learned(limit=limit)


__all__ = ["router"]
