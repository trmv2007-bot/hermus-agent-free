"""Evidence-backed mission report and "Rover learned" summary (roadmap item 14).

The owner rule is "never tell it's done until verified". This module applies
that rule to Rover itself: every line in a mission report comes from data that
is already stored (the mission JSON, the job log, the artifact manifest, the
mission's own artifacts folder). Nothing here runs the mission, calls a model,
touches the network, or invents a verification result. A mission with no stored
verification data reports ``verified: false`` and an empty evidence list.

``build_learned`` is one read-only projection over the stores that already own
the data:

* lessons   -> ``lessons`` table in ``data/memory.db`` (opened read-only; a
  missing database is never created)
* skills    -> ``<skills_dir>/registry.json`` written by ``core.skill_forge``
* proposals -> ``data/personal_space.json`` written by ``core.personal_space``

Approve/reject for proposals already lives on
``gateway.routes_personal_space`` (``POST /personal-space/proposals/{id}/approve``
and ``.../dismiss``), so this module only points at those paths and never
duplicates the workflow. Lessons have no approval concept in their data model,
so none is invented here.

Missing, empty or corrupt files always degrade to empty lists/counts, never a
500. Nothing in this module reads environment secrets or returns file contents
other than the labelled lesson/skill/proposal text those pages exist to show.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from core.config import config

MAX_ITEMS = 50
MAX_TEXT = 300
MAX_TITLE = 160
MAX_LABEL = 120

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.\-]+$")
_SAFE_DIR = re.compile(r"[^A-Za-z0-9_.\-]")

_OK_STATUSES = {"valid", "passed", "clean", "ok", "verified", "success", "succeeded", "done"}
_BAD_STATUSES = {"failed", "invalid", "error", "blocked", "cancelled", "missing", "timeout"}
_JOB_OK = {"done", "succeeded"}
_JOB_BAD = {"failed", "cancelled", "timeout"}

APPROVE_TEMPLATE = "/personal-space/proposals/{id}/approve"
REJECT_TEMPLATE = "/personal-space/proposals/{id}/dismiss"


# --------------------------------------------------------------------- helpers
def _one_line(value: Any, cap: int = MAX_TEXT) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= cap else text[: cap - 1] + "…"


def _ok_from_status(status: Any) -> bool | None:
    value = str(status or "").strip().lower()
    if value in _OK_STATUSES:
        return True
    if value in _BAD_STATUSES:
        return False
    return None


def valid_mission_id(mission_id: str) -> bool:
    """True for a plain file-stem id (no path separators, no ``..``)."""
    raw = str(mission_id or "")
    return bool(raw) and ".." not in raw and bool(_SAFE_ID.match(raw))


def mission_dir_for(storage_dir: str | Path, mission_id: str) -> Path:
    """Read-only twin of ``Workspace.mission_dir`` (never creates folders)."""
    safe = _SAFE_DIR.sub("_", str(mission_id or "unknown"))
    return Path(storage_dir) / safe


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


# ------------------------------------------------------------- mission report
def unreadable_mission_report(mission_id: str) -> dict[str, Any]:
    """200-shaped answer for a mission file that exists but cannot be parsed."""
    return {
        "mission_id": str(mission_id),
        "title": str(mission_id),
        "goal": "",
        "state": "unknown",
        "domain": "",
        "started_at": None,
        "finished_at": None,
        "blocker_reason": None,
        "final_proof": "",
        "verified": False,
        "status_line": "Mission file could not be read — this goal is not confirmed done.",
        "evidence": [],
        "counts": {"evidence": 0, "verification": 0, "artifacts": 0, "jobs": 0},
        "unreadable": True,
    }


def _fold_job_records(path: Path, tail: int = 4000) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Fold the append-only job log into latest-record-per-job (read-only)."""
    latest: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    try:
        lines = path.read_text(errors="ignore", encoding="utf-8").splitlines()[-max(1, int(tail)) :]
    except OSError:
        return latest, order
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        jid = rec.get("job_id")
        if not isinstance(jid, str) or not jid:
            continue
        if jid not in latest:
            order.append(jid)
        prev = latest.get(jid) or {}
        merged = {**prev, **rec}
        event = rec.get("event")
        if event == "queued" and "status" not in rec:
            merged["status"] = "queued"
            merged.pop("error", None)
        elif event == "started" and "status" not in rec:
            merged["status"] = "running"
        elif event == "retry" and "status" not in rec:
            merged["status"] = "queued"
        elif event == "finished" and not rec.get("status"):
            merged["status"] = "succeeded"
        latest[jid] = merged
    return latest, order


def _artifact_entry(path_text: str, kind: str = "artifact") -> dict[str, Any]:
    p = Path(path_text)
    exists = False
    size = 0
    try:
        if p.is_file():
            size = p.stat().st_size
            exists = size > 0
    except OSError:
        exists = False
    detail = path_text if exists else f"{path_text} (missing or empty)"
    return {"kind": kind, "label": _one_line(p.name or path_text, MAX_LABEL), "detail": _one_line(detail), "ok": bool(exists)}


def _verification_entries(raw_evidence: Any, limit: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw_evidence, list):
        return out
    for ev in raw_evidence:
        if len(out) >= limit:
            break
        if isinstance(ev, dict):
            status = ev.get("status")
            head = ev.get("type") or ev.get("stage") or "check"
            check = ev.get("check") or ev.get("file") or ev.get("step") or ""
            label = f"{head}: {check}" if check else str(head)
            bits = []
            if status:
                bits.append(f"status: {status}")
            for key in ("file", "reason", "error", "output"):
                val = ev.get(key)
                if val:
                    bits.append(_one_line(val, 160))
                    break
            out.append(
                {
                    "kind": "verification",
                    "label": _one_line(label, MAX_LABEL),
                    "detail": _one_line("; ".join(bits), MAX_TEXT),
                    "ok": _ok_from_status(status),
                }
            )
        elif isinstance(ev, str) and ev.strip():
            out.append({"kind": "verification", "label": _one_line(ev, MAX_LABEL), "detail": _one_line(ev), "ok": None})
    return out


def _requirement_entries(requirements: Any, limit: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(requirements, list):
        return out
    for req in requirements:
        if len(out) >= limit or not isinstance(req, dict):
            continue
        refs = [str(x) for x in (req.get("evidence") or []) if str(x).strip()] if isinstance(req.get("evidence"), list) else []
        satisfied = bool(req.get("satisfied"))
        # A requirement with neither a verdict nor references proves nothing.
        if not satisfied and not refs:
            continue
        detail = "; ".join(_one_line(x, 160) for x in refs[:4]) if refs else "marked satisfied"
        out.append(
            {
                "kind": "requirement",
                "label": _one_line(req.get("description") or req.get("id") or "Requirement", MAX_LABEL),
                "detail": _one_line(detail),
                "ok": satisfied,
            }
        )
    return out


def _artifact_entries(
    mission_id: str,
    artifacts: Any,
    storage_dir: Path,
    manifest_path: Path,
    limit: int,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(path_text: str) -> None:
        if len(out) >= limit or not path_text:
            return
        key = str(Path(path_text))
        if key in seen:
            return
        seen.add(key)
        out.append(_artifact_entry(path_text))

    if isinstance(artifacts, list):
        for item in artifacts:
            if isinstance(item, str) and item.strip():
                add(item.strip())

    manifest = _read_json(manifest_path)
    if isinstance(manifest, dict):
        for entry in manifest.values():
            if len(out) >= limit:
                break
            if isinstance(entry, dict) and str(entry.get("mission_id") or "") == mission_id:
                path_text = str(entry.get("path") or "").strip()
                if path_text:
                    add(path_text)

    folder = mission_dir_for(storage_dir, mission_id) / "artifacts"
    try:
        if folder.is_dir():
            for child in sorted(folder.rglob("*")):
                if len(out) >= limit:
                    break
                if child.is_file():
                    add(str(child))
    except OSError:
        pass
    return out


def _job_entries(mission_id: str, jobs_log: Path, limit: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    latest, order = _fold_job_records(jobs_log)
    results_dir = jobs_log.parent / "results"
    for jid in order:
        if len(out) >= limit:
            break
        rec = latest.get(jid) or {}
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
        linked = str(rec.get("mission_id") or data.get("mission_id") or "")
        if linked != mission_id:
            continue
        status = str(rec.get("status") or "").strip().lower()
        kind = str(rec.get("kind") or "job")
        bits = [f"status: {status or 'unknown'}"]
        if rec.get("run_id"):
            bits.append(f"run: {rec['run_id']}")
        if rec.get("error"):
            bits.append(f"error: {_one_line(rec['error'], 160)}")
        try:
            if (results_dir / f"{jid}.json").is_file():
                bits.append("result saved")
        except OSError:
            pass
        ok = True if status in _JOB_OK else False if status in _JOB_BAD else None
        out.append({"kind": "job", "label": _one_line(f"Job {jid} ({kind})", MAX_LABEL), "detail": _one_line("; ".join(bits)), "ok": ok})
    return out


def build_mission_report(
    mission: Any,
    *,
    storage_dir: str | Path | None = None,
    jobs_log: str | Path | None = None,
    limit: int = MAX_ITEMS,
) -> dict[str, Any]:
    """Compose the evidence-backed report for one stored mission.

    ``mission`` is a ``MissionReport`` or its ``to_dict()`` shape. Returns a
    JSON-serializable dict; never raises for missing optional sources.
    """
    limit = max(1, min(int(limit), MAX_ITEMS))
    data = mission.to_dict() if hasattr(mission, "to_dict") else dict(mission or {})
    mission_id = str(data.get("mission_id") or "")
    goal = _one_line(data.get("goal") or "", MAX_TITLE)
    state = str(data.get("state") or "unknown")

    if storage_dir is None:
        try:
            from core.mission import mission_engine

            storage_dir = mission_engine.storage_dir
        except Exception:
            storage_dir = Path(getattr(config, "workspace_dir", "~/.rover")).expanduser() / "missions"
    storage = Path(storage_dir)
    if jobs_log is None:
        try:
            jobs_log = config.resolve_path(str(getattr(config, "gateway_jobs_log", "data/jobs/jobs.jsonl")))
        except Exception:
            jobs_log = Path("data/jobs/jobs.jsonl")
    jobs_path = Path(jobs_log)
    manifest_path = storage.parent / "artifacts" / "manifest.json"

    evidence: list[dict[str, Any]] = []
    verification = _verification_entries(data.get("evidence"), limit)
    evidence.extend(verification)
    requirements = _requirement_entries(data.get("requirements"), max(0, limit - len(evidence)))
    evidence.extend(requirements)
    artifacts = _artifact_entries(mission_id, data.get("artifacts"), storage, manifest_path, max(0, limit - len(evidence)))
    evidence.extend(artifacts)
    jobs = _job_entries(mission_id, jobs_path, max(0, limit - len(evidence)))
    evidence.extend(jobs)

    error = data.get("error") if isinstance(data.get("error"), dict) else None
    blocker = data.get("blocker_reason")
    finished_at = data.get("finished_at")
    if len(evidence) < limit and finished_at:
        evidence.append({"kind": "timeline", "label": "Finished", "detail": _one_line(finished_at, 80), "ok": None})
    if len(evidence) < limit and blocker:
        evidence.append({"kind": "blocker", "label": "Blocker", "detail": _one_line(blocker), "ok": False})
    if len(evidence) < limit and error and (error.get("message") or error.get("type")):
        reason = error.get("message") or error.get("type")
        evidence.append({"kind": "error", "label": "Error", "detail": _one_line(reason), "ok": False})

    verification_ok = any(e["kind"] in ("verification", "requirement") and e.get("ok") is True for e in evidence)
    verified = state == "completed" and verification_ok

    if verified:
        status_line = "Verified — the mission finished with verification evidence recorded."
    elif state == "completed":
        status_line = "Recorded as completed, but there is no verification record — this goal is not confirmed done."
    elif state == "failed":
        reason = (error or {}).get("message") or blocker or data.get("final_proof") or ""
        status_line = _one_line(f"Not done — the mission failed: {reason}" if reason else "Not done — the mission failed.", 240)
    elif state == "blocked":
        reason = blocker or (error or {}).get("message") or ""
        status_line = _one_line(
            f"Not done — blocked: {reason}" if reason else "Not done — blocked on an unresolved prerequisite.",
            240,
        )
    elif state == "cancelled":
        status_line = "Not done — the mission was cancelled before it finished."
    else:
        status_line = _one_line(f"Not done — the mission is still {state}.", 240)

    return {
        "mission_id": mission_id,
        "title": goal or mission_id,
        "goal": str(data.get("goal") or ""),
        "state": state,
        "domain": str(data.get("domain") or ""),
        "started_at": data.get("started_at"),
        "finished_at": finished_at,
        "blocker_reason": blocker,
        "final_proof": _one_line(data.get("final_proof") or "", 400),
        "verified": bool(verified),
        "status_line": status_line,
        "evidence": evidence[:limit],
        "counts": {
            "evidence": len(evidence[:limit]),
            "verification": len(verification),
            "artifacts": len(artifacts),
            "jobs": len(jobs),
        },
        "unreadable": False,
    }


# --------------------------------------------------------------- learned page
def _lessons(memory_db: Path, limit: int) -> tuple[list[dict[str, Any]], int]:
    if not memory_db.is_file():
        return [], 0
    rows: list[Any] = []
    total = 0
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{memory_db.as_posix()}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT id, lesson, category, times_applied, outcome_improved, created_at "
            "FROM lessons ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        total = int(conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0])
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return [], 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    out: list[dict[str, Any]] = []
    for rid, lesson, category, applied, improved, created in rows:
        text = str(lesson or "")
        out.append(
            {
                "id": rid,
                "title": _one_line(text, 120),
                "text": text,
                "category": str(category or "general"),
                "created_at": created,
                "status": "active",
                "times_applied": int(applied or 0),
                "outcome_improved": int(improved or 0),
            }
        )
    return out, total


def _provenance(entry: dict[str, Any]) -> dict[str, Any]:
    evaluation = entry.get("evaluation") if isinstance(entry.get("evaluation"), dict) else {}
    metrics = evaluation.get("metrics") if isinstance(evaluation.get("metrics"), dict) else {}
    harvested = bool(entry.get("created") or entry.get("source_session"))
    return {
        "source": "harvested" if harvested else "installed",
        "session": entry.get("source_session"),
        "verified": bool(metrics.get("verified")) if metrics else False,
        "created": entry.get("created"),
    }


def _skills(skills_dir: Path, limit: int) -> tuple[list[dict[str, Any]], int]:
    registry = _read_json(skills_dir / "registry.json")
    if not isinstance(registry, dict) or not isinstance(registry.get("skills"), dict):
        return [], 0
    entries = list(registry["skills"].items())
    total = len(entries)
    out: list[dict[str, Any]] = []
    for name, entry in list(reversed(entries))[:limit]:
        if not isinstance(entry, dict):
            continue
        prov = _provenance(entry)
        out.append(
            {
                "name": str(name),
                "title": _one_line(entry.get("title") or name, 120),
                "description": _one_line(entry.get("description") or "", MAX_TEXT),
                "status": str(entry.get("status") or "active"),
                "version": entry.get("version"),
                "created": entry.get("created"),
                "provenance": prov,
                "source": prov["source"],
                "runs": int(entry.get("runs") or 0),
                "successes": int(entry.get("successes") or 0),
                "tools": [str(t) for t in (entry.get("tools") or []) if t][:10],
            }
        )
    return out, total


def _proposals(personal_space_path: Path, limit: int) -> tuple[list[dict[str, Any]], dict[str, int]]:
    counts = {"pending": 0, "approved": 0, "rejected": 0, "total": 0}
    raw = _read_json(personal_space_path)
    if not isinstance(raw, dict) or not isinstance(raw.get("proposals"), list):
        return [], counts
    rows = [p for p in raw["proposals"] if isinstance(p, dict)]
    for prop in rows:
        status = str(prop.get("status") or "").strip().lower()
        if status == "pending":
            counts["pending"] += 1
        elif status in {"approved", "queued"}:
            counts["approved"] += 1
        elif status in {"dismissed", "rejected"}:
            counts["rejected"] += 1
    counts["total"] = len(rows)
    out: list[dict[str, Any]] = []
    for prop in list(reversed(rows))[:limit]:
        pid = str(prop.get("id") or "")
        out.append(
            {
                "id": pid,
                "title": _one_line(prop.get("title") or "", MAX_LABEL),
                "summary": _one_line(prop.get("summary") or "", MAX_TEXT),
                "status": str(prop.get("status") or "pending"),
                "category": prop.get("category"),
                "confidence": prop.get("confidence"),
                "created_at": prop.get("created_at"),
                "approve_path": APPROVE_TEMPLATE.format(id=pid) if pid else None,
                "reject_path": REJECT_TEMPLATE.format(id=pid) if pid else None,
            }
        )
    return out, counts


def build_learned(
    *,
    limit: int = 20,
    memory_db: str | Path | None = None,
    skills_dir: str | Path | None = None,
    personal_space_path: str | Path | None = None,
) -> dict[str, Any]:
    """Aggregate lessons, skills and proposals from their existing stores.

    Strictly read-only: missing or corrupt stores give empty lists and zero
    counts. ``limit`` caps each list; counts always cover the whole store.
    """
    limit = max(1, min(int(limit), 100))
    db_path = Path(memory_db) if memory_db is not None else Path(config.resolve_path(config.memory_db_path))
    sk_dir = Path(skills_dir) if skills_dir is not None else Path(config.resolve_path(config.skills_dir))
    ps_path = (
        Path(personal_space_path)
        if personal_space_path is not None
        else Path(config.resolve_path(config.personal_space_state_path))
    )

    lessons, lessons_total = _lessons(db_path, limit)
    skills, skills_total = _skills(sk_dir, limit)
    proposals, proposal_counts = _proposals(ps_path, limit)

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "lessons": lessons,
        "skills": skills,
        "proposals": proposals,
        "proposal_counts": proposal_counts,
        "counts": {
            "lessons": lessons_total,
            "skills": skills_total,
            "proposals": proposal_counts["total"],
            "pending_proposals": proposal_counts["pending"],
        },
    }


__all__ = [
    "APPROVE_TEMPLATE",
    "REJECT_TEMPLATE",
    "build_learned",
    "build_mission_report",
    "mission_dir_for",
    "unreadable_mission_report",
    "valid_mission_id",
]
