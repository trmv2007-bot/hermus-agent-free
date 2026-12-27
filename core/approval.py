"""Structured approval/scope grants for yellow red-line actions.

A yellow action is not forbidden; it needs explicit scope. This module stores
small, auditable grants such as:

- allow reading ``~/Downloads`` for malware search for 30 minutes
- allow sending daily Telegram reports
- allow trading only from an isolated agent wallet/account with limits

The permission manager uses these grants to turn matching ASK decisions into
ALLOW decisions. Red-zone actions are never granted here.
"""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .log import get_logger

_LOG = get_logger(__name__)

#: Fallback lifetime of an unanswered approval card (24 hours). Overridable via
#: ROVER_APPROVAL_REQUEST_TTL_MINUTES; kept here so the store's clock logic has
#: one home even when config is unavailable.
DEFAULT_REQUEST_TTL_MINUTES = 24 * 60


def _request_ttl_minutes() -> float:
    try:
        from .config import config

        value = float(getattr(config, "approval_request_ttl_minutes", DEFAULT_REQUEST_TTL_MINUTES) or 0)
        if value > 0:
            return value
    except Exception:
        pass
    return float(DEFAULT_REQUEST_TTL_MINUTES)


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def request_expiry(
    request: ApprovalRequest | dict[str, Any],
    *,
    now: datetime | None = None,
    ttl_minutes: float | None = None,
) -> dict[str, Any]:
    """When an unanswered approval card stops being actionable.

    A pending card belongs to the turn that asked for it. Once that turn is
    long gone, approving it later would start an action nobody is waiting for,
    so the card is honestly marked expired instead of claiming to wait. The
    expiry is computed from ``created_at`` at read time so existing stored
    cards get it without a migration.
    """
    raw_created = request.get("created_at") if isinstance(request, dict) else getattr(request, "created_at", None)
    created = _parse_iso(raw_created)
    if created is None:
        return {"expires_at": None, "expired": False, "expires_in_seconds": None}
    ttl = float(ttl_minutes) if ttl_minutes is not None else _request_ttl_minutes()
    expires = created + timedelta(minutes=ttl)
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    remaining = (expires - now_dt).total_seconds()
    return {
        "expires_at": expires.isoformat(),
        "expired": remaining <= 0,
        "expires_in_seconds": int(remaining) if remaining > 0 else 0,
    }


def is_expired(request: ApprovalRequest | dict[str, Any], *, now: datetime | None = None) -> bool:
    return bool(request_expiry(request, now=now).get("expired"))


def _with_expiry(data: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    out = dict(data)
    out.update(request_expiry(data, now=now))
    # A resolved request is history, not a ticking card.
    if out.get("status") != "pending":
        out["expired"] = False
    return out


@dataclass
class ApprovalRequest:
    id: str
    tool: str
    args_redacted: dict[str, Any]
    safety: dict[str, Any]
    status: str = "pending"
    title: str = "Approval required"
    summary: str = ""
    suggested_resources: list[str] = field(default_factory=list)
    suggested_purpose: str = ""
    args_digest: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    resolved_at: str | None = None
    resolution: str = ""
    # A resolved request records that its one approved retry is running or
    # finished. The result itself stays in memory (``ApprovalStore``): a tool's
    # output must not become a second on-disk copy of user data just so a
    # waiting turn can continue.
    retry_state: str = "none"  # none | running | done | error
    retry_error: str = ""

    @classmethod
    def create(cls, tool: str, args: dict[str, Any], safety: dict[str, Any]) -> ApprovalRequest:
        redacted = _redact_args(args)
        # The primary digest commits to the raw args of the original call (so
        # the grant still authorises it). A second digest over the redacted
        # args lets the one approved retry replay what the card showed.
        summary_args: dict[str, Any] = redacted
        raw_command = args.get("command") if isinstance(args, dict) else None
        if tool in ("shell_execute", "shell", "run_backend", "sudo", "sandbox_run") and raw_command:
            masked = _mask_secrets(str(raw_command))
            if masked != str(raw_command):
                summary_args = {**redacted, "command": masked}
        return cls(
            id=f"approval_{uuid.uuid4().hex[:12]}",
            tool=tool,
            args_redacted=redacted,
            safety=dict(safety or {}),
            title=f"Approve {tool}",
            summary=_summarize(tool, summary_args),
            suggested_resources=_suggest_resources(args),
            suggested_purpose=_suggest_purpose(args, safety),
            args_digest=args_digest(args),
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalRequest:
        return cls(
            id=str(data["id"]),
            tool=str(data.get("tool") or ""),
            args_redacted=dict(data.get("args_redacted") or {}),
            safety=dict(data.get("safety") or {}),
            status=str(data.get("status") or "pending"),
            title=str(data.get("title") or "Approval required"),
            summary=str(data.get("summary") or ""),
            suggested_resources=[str(x) for x in data.get("suggested_resources", [])],
            suggested_purpose=str(data.get("suggested_purpose") or ""),
            args_digest=str(data.get("args_digest") or ""),
            created_at=str(data.get("created_at") or datetime.now(timezone.utc).isoformat()),
            resolved_at=data.get("resolved_at"),
            resolution=str(data.get("resolution") or ""),
            retry_state=str(data.get("retry_state") or "none"),
            retry_error=str(data.get("retry_error") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ApprovalBundle:
    id: str
    title: str
    request_ids: list[str] = field(default_factory=list)
    mission_id: str = ""
    goal: str = ""
    status: str = "pending"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    resolved_at: str | None = None
    resolution: str = ""

    @classmethod
    def create(cls, title: str, request_ids: list[str], *, mission_id: str = "", goal: str = "") -> ApprovalBundle:
        return cls(
            id=f"bundle_{uuid.uuid4().hex[:12]}",
            title=title or "Approval bundle",
            request_ids=list(request_ids or []),
            mission_id=mission_id or "",
            goal=goal or "",
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalBundle:
        return cls(
            id=str(data["id"]),
            title=str(data.get("title") or data["id"]),
            request_ids=[str(x) for x in data.get("request_ids", [])],
            mission_id=str(data.get("mission_id") or ""),
            goal=str(data.get("goal") or ""),
            status=str(data.get("status") or "pending"),
            created_at=str(data.get("created_at") or datetime.now(timezone.utc).isoformat()),
            resolved_at=data.get("resolved_at"),
            resolution=str(data.get("resolution") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ApprovalGrant:
    id: str
    title: str
    tool: str = "*"
    zone: str = "yellow"
    red_lines: list[int] = field(default_factory=list)
    resources: list[str] = field(default_factory=list)
    purpose: str = ""
    decision: str = "allow"
    args_digest: str = ""
    # Fingerprint of the redacted args shown on the card: an approved retry
    # replays args_redacted, so it matches this even though the primary digest
    # committed to the raw args of the original call.
    args_digest_redacted: str = ""
    expires_at: str | None = None
    max_uses: int | None = None
    uses: int = 0
    active: bool = True
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    created_by: str = "user"
    notes: str = ""

    @classmethod
    def create(
        cls,
        title: str,
        *,
        tool: str = "*",
        zone: str = "yellow",
        red_lines: list[int] | None = None,
        resources: list[str] | None = None,
        purpose: str = "",
        args_digest: str = "",
        args_digest_redacted: str = "",
        ttl_minutes: int | None = None,
        max_uses: int | None = None,
        created_by: str = "user",
        notes: str = "",
    ) -> ApprovalGrant:
        expires_at = None
        if ttl_minutes is not None and int(ttl_minutes) > 0:
            expires_at = (datetime.now(timezone.utc) + timedelta(minutes=int(ttl_minutes))).isoformat()
        return cls(
            id=f"grant_{uuid.uuid4().hex[:12]}",
            title=title,
            tool=tool or "*",
            zone=zone or "yellow",
            red_lines=list(red_lines or []),
            resources=list(resources or []),
            purpose=purpose or "",
            args_digest=args_digest or "",
            args_digest_redacted=args_digest_redacted or "",
            expires_at=expires_at,
            max_uses=max_uses,
            created_by=created_by or "user",
            notes=notes or "",
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalGrant:
        return cls(
            id=str(data["id"]),
            title=str(data.get("title") or data["id"]),
            tool=str(data.get("tool") or "*"),
            zone=str(data.get("zone") or "yellow"),
            red_lines=[int(x) for x in data.get("red_lines", [])],
            resources=[str(x) for x in data.get("resources", [])],
            purpose=str(data.get("purpose") or ""),
            decision=str(data.get("decision") or "allow"),
            args_digest=str(data.get("args_digest") or ""),
            args_digest_redacted=str(data.get("args_digest_redacted") or ""),
            expires_at=data.get("expires_at"),
            max_uses=data.get("max_uses"),
            uses=int(data.get("uses", 0)),
            active=bool(data.get("active", True)),
            created_at=str(data.get("created_at") or datetime.now(timezone.utc).isoformat()),
            created_by=str(data.get("created_by") or "user"),
            notes=str(data.get("notes") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def expired(self, now: datetime | None = None) -> bool:
        if not self.expires_at:
            return False
        try:
            expiry = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
            now = now or datetime.now(timezone.utc)
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            return now >= expiry
        except Exception:
            return True

    def exhausted(self) -> bool:
        return self.max_uses is not None and self.uses >= int(self.max_uses)

    def valid(self) -> bool:
        return self.active and self.decision == "allow" and not self.expired() and not self.exhausted()

    def matches(self, tool_name: str, args: dict[str, Any], safety: dict[str, Any]) -> tuple[bool, str]:
        if not self.valid():
            return False, "grant inactive, expired, exhausted, or non-allow"
        if self.zone and safety.get("zone") and self.zone != safety.get("zone"):
            return False, "zone mismatch"
        if self.tool not in ("*", tool_name) and not fnmatch.fnmatch(tool_name, self.tool):
            return False, "tool mismatch"
        if self.args_digest and args_digest(args) != self.args_digest:
            # An approved retry replays the redacted args the card showed.
            if not (self.args_digest_redacted and args_digest(args) == self.args_digest_redacted):
                return False, "arguments differ from the approved action"
        safety_lines = {int(x) for x in safety.get("red_lines", [])}
        if self.red_lines and not safety_lines.issubset(set(self.red_lines)):
            return False, "red-line mismatch"
        if self.args_digest:
            # An approval minted for one request is scoped by the exact arguments
            # the person was shown. Its purpose and notes are context for the
            # person and the audit, never a second matcher that can silently
            # refuse the very action that was approved.
            return True, "matched the exact approved action"
        if self.resources and not _args_match_resources(args, self.resources):
            return False, "resource scope mismatch"
        if self.purpose:
            purpose_text = _flatten_args(args).lower()
            required = self.purpose.lower()
            if required not in purpose_text and not any(
                word and word in purpose_text for word in required.replace("_", " ").split()
            ):
                return False, "purpose mismatch"
        return True, "matched"


# One process-wide re-entrant lock for every ApprovalStore read-modify-write.
# Grants, requests and bundles are tiny JSON files, but two threads (the turn
# waiting on a card and the route resolving/retrying it) used to read the same
# file, both see a one-use grant unused, and both spend it.
_STORE_LOCK = threading.RLock()


def _atomic(method):
    """Run one store operation under the approval lock (re-entrant)."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with _STORE_LOCK:
            return method(self, *args, **kwargs)

    return wrapper


class ApprovalStore:
    def __init__(self, path: Path, requests_path: Path | None = None, bundles_path: Path | None = None):
        self.path = Path(path)
        self.requests_path = Path(requests_path) if requests_path is not None else self.path.with_name("approval_requests.json")
        self.bundles_path = Path(bundles_path) if bundles_path is not None else self.path.with_name("approval_bundles.json")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.requests_path.parent.mkdir(parents=True, exist_ok=True)
        self.bundles_path.parent.mkdir(parents=True, exist_ok=True)
        # Retry results for turns waiting in this process. Never written to the
        # request file: a tool output can carry personal data.
        self._retry_results: dict[str, dict[str, Any]] = {}

    def _read(self) -> list[ApprovalGrant]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if isinstance(data, dict):
            data = data.get("grants", [])
        return [ApprovalGrant.from_dict(item) for item in data if isinstance(item, dict)]

    def _write(self, grants: list[ApprovalGrant]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"grants": [g.to_dict() for g in grants]}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def list(self, include_inactive: bool = False) -> list[dict[str, Any]]:
        grants = self._read()
        if not include_inactive:
            grants = [g for g in grants if g.valid()]
        return [g.to_dict() for g in grants]

    def _read_requests(self) -> list[ApprovalRequest]:
        if not self.requests_path.exists():
            return []
        try:
            data = json.loads(self.requests_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if isinstance(data, dict):
            data = data.get("requests", [])
        return [ApprovalRequest.from_dict(item) for item in data if isinstance(item, dict)]

    def _write_requests(self, requests: list[ApprovalRequest]) -> None:
        self.requests_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"requests": [r.to_dict() for r in requests]}
        tmp = self.requests_path.with_suffix(self.requests_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.requests_path)

    def pending(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        requests = self._read_requests()
        if not include_resolved:
            requests = [r for r in requests if r.status == "pending"]
        now = datetime.now(timezone.utc)
        return [_with_expiry(r.to_dict(), now=now) for r in requests]

    def _read_bundles(self) -> list[ApprovalBundle]:
        if not self.bundles_path.exists():
            return []
        try:
            data = json.loads(self.bundles_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if isinstance(data, dict):
            data = data.get("bundles", [])
        return [ApprovalBundle.from_dict(item) for item in data if isinstance(item, dict)]

    def _write_bundles(self, bundles: list[ApprovalBundle]) -> None:
        self.bundles_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"bundles": [b.to_dict() for b in bundles]}
        tmp = self.bundles_path.with_suffix(self.bundles_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.bundles_path)

    def bundles(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        bundles = self._read_bundles()
        if not include_resolved:
            bundles = [b for b in bundles if b.status == "pending"]
        now = datetime.now(timezone.utc)
        requests = {r.id: _with_expiry(r.to_dict(), now=now) for r in self._read_requests()}
        out = []
        for bundle in bundles:
            data = bundle.to_dict()
            data["requests"] = [requests[rid] for rid in bundle.request_ids if rid in requests]
            pending_requests = [r for r in data["requests"] if r.get("status") == "pending"]
            data["pending_count"] = sum(1 for r in pending_requests if not r.get("expired"))
            data["expired_count"] = sum(1 for r in pending_requests if r.get("expired"))
            data["expired"] = bool(pending_requests) and data["pending_count"] == 0
            out.append(data)
        return out

    def get_request(self, request_id: str) -> ApprovalRequest | None:
        for req in self._read_requests():
            if req.id == request_id:
                return req
        return None

    @_atomic
    def create_request(self, tool_name: str, args: dict[str, Any], safety: dict[str, Any]) -> dict[str, Any]:
        # A green-zone ASK is still a person's decision: under
        # ROVER_ASK_POLICY=ask a plain file write must arrive as a card, not as
        # a dead end that tells the person to change a policy. Red-zone actions
        # never reach here; they are denied before approval.
        if (safety or {}).get("zone") not in {"green", "yellow"}:
            return {"success": False, "error": "approval requests are only created for green- or yellow-zone actions"}
        # Avoid flooding the inbox with exact duplicates while one is pending.
        candidate = ApprovalRequest.create(tool_name, args, safety)
        requests = self._read_requests()
        now = datetime.now(timezone.utc)
        for existing in requests:
            if (
                existing.status == "pending"
                and not is_expired(existing, now=now)
                and existing.tool == candidate.tool
                and existing.args_redacted == candidate.args_redacted
                and existing.safety == candidate.safety
            ):
                return {"success": True, "request": _with_expiry(existing.to_dict(), now=now), "deduped": True}
        requests.append(candidate)
        self._write_requests(requests)
        self._audit("approval_requested", candidate.to_dict())
        self._publish("permission.approval.requested", candidate.to_dict(), status="pending")
        return {"success": True, "request": _with_expiry(candidate.to_dict(), now=now), "deduped": False}

    @_atomic
    def create_bundle(self, title: str, request_ids: list[str], *, mission_id: str = "", goal: str = "") -> dict[str, Any]:
        request_ids = [str(x) for x in request_ids if x]
        if not request_ids:
            return {"success": False, "error": "request_ids required"}
        existing = self._read_bundles()
        for bundle in existing:
            if (
                bundle.status == "pending"
                and set(bundle.request_ids) == set(request_ids)
                and bundle.mission_id == (mission_id or "")
            ):
                return {"success": True, "bundle": bundle.to_dict(), "deduped": True}
        bundle = ApprovalBundle.create(title, request_ids, mission_id=mission_id, goal=goal)
        existing.append(bundle)
        self._write_bundles(existing)
        self._audit("approval_bundle_created", bundle.to_dict())
        self._publish("permission.approval.bundle.created", bundle.to_dict(), status="pending")
        return {"success": True, "bundle": bundle.to_dict(), "deduped": False}

    @_atomic
    def resolve_bundle(
        self,
        bundle_id: str,
        decision: str,
        *,
        ttl_minutes: int | None = None,
        max_uses: int | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        if decision not in {"approve", "deny"}:
            return {"success": False, "error": "decision must be approve or deny", "id": bundle_id}
        bundles = self._read_bundles()
        target = None
        for bundle in bundles:
            if bundle.id == bundle_id:
                target = bundle
                break
        if target is None:
            return {"success": False, "error": "approval bundle not found", "id": bundle_id}
        if target.status != "pending":
            return {"success": False, "error": f"approval bundle already {target.status}", "bundle": target.to_dict()}
        results = []
        for req_id in target.request_ids:
            req = self.get_request(req_id)
            if req is None:
                results.append({"id": req_id, "success": False, "error": "request missing"})
            elif req.status == "pending":
                results.append(
                    self.resolve_request(
                        req_id,
                        decision,
                        ttl_minutes=ttl_minutes,
                        max_uses=max_uses,
                        notes=notes or f"Resolved via bundle {bundle_id}",
                    )
                )
            else:
                results.append({"id": req_id, "success": True, "request": req.to_dict(), "already": req.status})
        if decision == "approve":
            approved_any = any(
                r.get("success") and ((r.get("request") or {}).get("status") == "approved") for r in results
            )
            if results and not approved_any:
                # Nothing was approved: an expired bundle must not claim to be
                # approved (or stay waiting) just because the click happened.
                all_expired = all(r.get("expired") or "expired" in str(r.get("error", "")) for r in results)
                target.status = "expired" if all_expired else "pending"
            else:
                target.status = "approved"
        else:
            target.status = "denied"
        target.resolved_at = datetime.now(timezone.utc).isoformat()
        target.resolution = notes or decision
        self._write_bundles(bundles)
        payload = {"id": bundle_id, "decision": decision, "bundle": target.to_dict(), "results": results}
        self._audit("approval_bundle_resolved", payload)
        self._publish("permission.approval.bundle.resolved", payload, status=target.status)
        return {"success": all(r.get("success") for r in results), "bundle": target.to_dict(), "results": results}

    @_atomic
    def resolve_request(
        self,
        request_id: str,
        decision: str,
        *,
        resources: list[str] | None = None,
        purpose: str = "",
        ttl_minutes: int | None = None,
        max_uses: int | None = None,
        notes: str = "",
        grant_mode: str = "",
    ) -> dict[str, Any]:
        if decision not in {"approve", "deny"}:
            return {"success": False, "error": "decision must be approve or deny", "id": request_id}
        mode = str(grant_mode or "").strip().lower()
        if mode and mode not in {"once", "hour", "always"}:
            return {"success": False, "error": "grant_mode must be once, hour or always", "id": request_id}
        requests = self._read_requests()
        target: ApprovalRequest | None = None
        for req in requests:
            if req.id == request_id:
                target = req
                break
        if target is None:
            return {"success": False, "error": "approval request not found", "id": request_id}
        if target.status != "pending":
            return {"success": False, "error": f"approval request already {target.status}", "request": target.to_dict()}
        if decision == "approve" and is_expired(target):
            return {
                "success": False,
                "error": "approval request expired; nothing was approved - create a fresh request if it is still needed",
                "expired": True,
                "id": request_id,
                "request": _with_expiry(target.to_dict()),
            }

        target.status = "approved" if decision == "approve" else "denied"
        target.resolved_at = datetime.now(timezone.utc).isoformat()
        target.resolution = notes or decision
        grant_result = None
        if decision == "approve":
            safety_lines = [int(x) for x in target.safety.get("red_lines", [])]
            # Three explicit choices, so an approval card is never only yes/no:
            #   once   - this exact action, one use, 30 minutes (or the given ttl)
            #   hour   - this tool/scope, any action within scope, unlimited uses
            #            for one hour
            #   always - same scope, no expiry and no use limit until revoked
            # "once"/legacy keep the exact-args digest; hour/always drop it so
            # the grant can match the scoped work and not only the first call.
            grant_ttl = ttl_minutes
            grant_max: int | None = 1 if max_uses is None else max_uses
            grant_digest = target.args_digest
            grant_redacted_digest = args_digest(target.args_redacted) if grant_digest else ""
            if mode == "once":
                grant_ttl = 30 if ttl_minutes in (None, "", 0) else ttl_minutes
                grant_max = 1
            elif mode == "hour":
                grant_ttl = 60
                grant_max = None
                grant_digest = ""
                grant_redacted_digest = ""
            elif mode == "always":
                grant_ttl = None
                grant_max = None
                grant_digest = ""
                grant_redacted_digest = ""
            grant = ApprovalGrant.create(
                title=f"Grant for {target.tool} via {target.id}",
                tool=target.tool,
                zone=str(target.safety.get("zone") or "yellow"),
                red_lines=safety_lines,
                resources=resources if resources is not None else target.suggested_resources,
                purpose=purpose or target.suggested_purpose,
                args_digest=grant_digest,
                args_digest_redacted=grant_redacted_digest,
                ttl_minutes=grant_ttl,
                max_uses=grant_max,
                notes=notes or f"Created from pending approval {target.id}",
            )
            grants = self._read()
            grants.append(grant)
            self._write(grants)
            grant_result = grant.to_dict()
        self._write_requests(requests)
        payload = {"id": request_id, "decision": decision, "request": target.to_dict(), "grant": grant_result}
        self._audit("approval_resolved", payload)
        self._publish("permission.approval.resolved", payload, status=target.status)
        return {"success": True, "request": target.to_dict(), "grant": grant_result}

    @_atomic
    def mark_retry(
        self,
        request_id: str,
        *,
        state: str,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> dict[str, Any]:
        """Record the one approved retry on its request.

        The agent loop waiting on this card reads the result from here, so the
        action runs exactly once: the endpoint that retries owns execution, and
        the waiting turn only observes.
        """
        requests = self._read_requests()
        target = None
        for req in requests:
            if req.id == request_id:
                target = req
                break
        if target is None:
            return {"success": False, "error": "approval request not found", "id": request_id}
        target.retry_state = str(state or "none")
        if result is not None:
            self._retry_results[request_id] = _bounded_result(result)
        target.retry_error = str(error or "")
        self._write_requests(requests)
        payload = {"id": request_id, "state": target.retry_state, "error": target.retry_error}
        self._audit("approval_retry", payload)
        self._publish("permission.approval.retry", payload, status=target.retry_state)
        return {"success": True, "request": target.to_dict()}

    @_atomic
    def claim_retry(self, request_id: str) -> dict[str, Any]:
        """Atomically claim the one approved retry on this request.

        Checking ``retry_state`` and setting it to ``running`` used to be two
        steps outside any lock, so two callers (a double click, the resolve
        endpoint and the waiting turn) could both see ``none`` and both run the
        approved action. Only the caller that wins the claim executes; every
        other caller gets the same answer the old per-state checks gave.
        """
        requests = self._read_requests()
        target = None
        for req in requests:
            if req.id == request_id:
                target = req
                break
        if target is None:
            return {"success": False, "claimed": False, "error": "approval request not found", "id": request_id}
        if target.status != "approved":
            return {
                "success": False,
                "claimed": False,
                "error": f"approval request is {target.status}, not approved",
                "request": target.to_dict(),
            }
        if target.retry_state == "running":
            return {
                "success": False,
                "claimed": False,
                "error": "this approval is already retrying",
                "request": target.to_dict(),
            }
        if target.retry_state in {"done", "error"}:
            # "claimed" is what tells the caller whether IT must execute; a
            # finished retry is "success" but never "claimed" again.
            return {
                "success": target.retry_state == "done",
                "claimed": False,
                "already_retried": True,
                "error": "" if target.retry_state == "done" else (target.retry_error or "retry failed"),
                "request": target.to_dict(),
                "result": self._retry_results.get(str(request_id)),
            }
        target.retry_state = "running"
        target.retry_error = ""
        self._write_requests(requests)
        payload = {"id": request_id, "state": target.retry_state, "error": target.retry_error}
        self._audit("approval_retry", payload)
        self._publish("permission.approval.retry", payload, status=target.retry_state)
        return {"success": True, "claimed": True, "request": target.to_dict()}

    @_atomic
    def get_retry_result(self, request_id: str) -> dict[str, Any] | None:
        """The in-memory result of this request's one approved retry, if any."""
        return self._retry_results.get(str(request_id or ""))

    @_atomic
    def add(self, grant: ApprovalGrant) -> dict[str, Any]:
        grants = self._read()
        grants.append(grant)
        self._write(grants)
        self._audit("grant_added", grant.to_dict())
        self._publish("permission.grant.added", grant.to_dict(), status="active")
        return {"success": True, "grant": grant.to_dict()}

    def create(self, **kwargs: Any) -> dict[str, Any]:
        return self.add(ApprovalGrant.create(**kwargs))

    @_atomic
    def revoke(self, grant_id: str) -> dict[str, Any]:
        grants = self._read()
        changed = False
        for grant in grants:
            if grant.id == grant_id:
                grant.active = False
                changed = True
        if changed:
            self._write(grants)
            self._audit("grant_revoked", {"id": grant_id})
            self._publish("permission.grant.revoked", {"id": grant_id}, status="revoked")
        return {"success": changed, "id": grant_id}

    @_atomic
    def find_match(self, tool_name: str, args: dict[str, Any], safety: dict[str, Any]) -> ApprovalGrant | None:
        for grant in self._read():
            ok, _ = grant.matches(tool_name, args, safety)
            if ok:
                return grant
        return None

    @_atomic
    def allowed(
        self, tool_name: str, args: dict[str, Any], safety: dict[str, Any], *, consume: bool = False
    ) -> dict[str, Any] | None:
        # The match, the use increment and the write happen under one lock:
        # a one-use grant can only ever match one call, even when two threads
        # check at the same moment.
        grants = self._read()
        for grant in grants:
            ok, reason = grant.matches(tool_name, args, safety)
            if not ok:
                continue
            if consume:
                grant.uses += 1
                self._write(grants)
                self._audit("grant_used", {"id": grant.id, "tool": tool_name, "uses": grant.uses, "safety": safety})
            return {"matched": True, "grant": grant.to_dict(), "reason": reason}
        return None

    def _audit(self, action: str, data: dict[str, Any]) -> None:
        try:
            audit_path = self.path.parent / "approval_grants.audit.jsonl"
            record = {"ts": datetime.now(timezone.utc).isoformat(), "action": action, **data}
            with audit_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, sort_keys=True) + "\n")
        except Exception as exc:  # noqa: BLE001 - an audit failure must never block a decision
            _LOG.warning("approval audit write failed: %s", exc)

    def _publish(self, command: str, data: dict[str, Any], *, status: str) -> None:
        try:
            from .contracts import Actor, CommandSource, EventEnvelope, EventType
            from .events import get_bus

            get_bus().publish(
                EventEnvelope(
                    actor=Actor.SYSTEM.value,
                    source=CommandSource.INTERNAL.value,
                    type=EventType.PERMISSION_CHECKED.value,
                    command=command,
                    target=data.get("id") or data.get("tool"),
                    args_redacted=_redact_args(data),
                    status=status,
                )
            )
        except Exception:
            pass
        # Mirror onto the dashboard bus so the Room rail and Control Room hear
        # about approvals as they happen instead of going stale until some
        # unrelated event arrives.
        try:
            from .dashboard_events import dashboard_event_bus

            request = data.get("request") if isinstance(data.get("request"), dict) else {}
            dashboard_event_bus.publish(
                command,
                {
                    "id": str(data.get("id") or data.get("target") or ""),
                    "status": str(status or ""),
                    "tool": str(data.get("tool") or request.get("tool") or ""),
                    "decision": str(data.get("decision") or ""),
                },
            )
        except Exception:
            pass


def _redact_args(args: dict[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    secret_words = ("secret", "token", "password", "credential", "cookie", "api_key", "apikey", "private_key")
    for key, value in (args or {}).items():
        lowered = str(key).lower()
        if any(word in lowered for word in secret_words):
            redacted[key] = "<redacted>"
        elif isinstance(value, dict):
            redacted[key] = _redact_args(value)
        elif isinstance(value, (list, tuple)):
            redacted[key] = ["<redacted>" if any(word in str(x).lower() for word in secret_words) else x for x in value]
        else:
            text = str(value)
            if any(word in text.lower() for word in ("sk-", "ghp_", "github_pat_", "akia")):
                redacted[key] = "<redacted>"
            else:
                redacted[key] = value
    return redacted


_SECRET_TOKEN_RE = re.compile(r"(?i)\b(?:sk-|ghp_|github_pat_|akia)[A-Za-z0-9_\-]{4,}\b")
_SECRET_HEADER_RE = re.compile(
    r"(?i)\b(x-api-key|api[_-]?key|authorization|token|password|passwd|secret)\b(\s*[:=]\s*)(['\"]?)([^\s'\"]+)"
)


def _mask_secrets(text: str) -> str:
    """Hide credential values inside free text (e.g. a shell command) while
    keeping the rest of the command readable on the approval card."""
    masked = _SECRET_TOKEN_RE.sub("<redacted>", str(text or ""))
    return _SECRET_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}<redacted>", masked)


def args_digest(args: dict[str, Any]) -> str:
    """Stable fingerprint of one tool call's arguments.

    An approval minted for a specific request stores this so the grant can only
    ever authorise the exact action the person was shown — not any later call of
    the same tool.
    """
    payload = json.dumps(args or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _summarize(tool: str, args: dict[str, Any]) -> str:
    """One plain sentence describing exactly what an approval would do.

    The person-facing card shows this, so an approval is a decision about a
    concrete action rather than a tool name.
    """
    args = args or {}

    def brief(value: Any, limit: int = 160) -> str:
        text = value if isinstance(value, str) else ", ".join(str(x) for x in value) if isinstance(value, (list, tuple)) else str(value)
        text = text.strip()
        return text if len(text) <= limit else text[: limit - 3] + "..."

    if tool in ("file_write", "write_file", "overwrite_file"):
        path = args.get("path") or args.get("file") or "a file"
        content = str(args.get("content") or "")
        if content:
            return f'Write "{brief(content, 120)}" to {path}'
        return f"Write to {path}"
    if tool == "append_file":
        content = str(args.get("content") or "")
        shown = brief(content, 120)
        return f'Append "{shown}" to {args.get("path") or "a file"}'
    if tool == "delete_file":
        path = args.get("path") or args.get("file")
        return f"Delete {path}" if path else "Delete a file"
    if tool == "move_file":
        src = args.get("path") or args.get("source") or args.get("file")
        dst = args.get("destination") or args.get("dest") or args.get("target")
        if src and dst:
            return f"Move {src} to {dst}"
        return f"Move {src}" if src else "Move a file"
    if tool in ("shell_execute", "shell", "run_backend", "sudo", "sandbox_run"):
        command = str(args.get("command") or args.get("code") or "")
        return f"Run: {brief(command, 200)}" if command else "Run a command"
    if tool == "http_request":
        method = str(args.get("method") or "GET").upper()
        url = brief(args.get("url") or args.get("endpoint") or "", 200)
        return f"{method} {url}".strip() if url else f"Send an HTTP {method} request"
    if tool == "web_crawl":
        urls = args.get("urls") or args.get("url") or ""
        return f"Crawl {brief(urls, 200)}" if urls else "Crawl a website"
    if tool == "web_session":
        action = str(args.get("action") or "list")
        where = args.get("url") or args.get("domains") or args.get("name") or ""
        return f"Web session: {action} {brief(where, 160)}".strip()
    if tool == "install_package":
        pkg = args.get("package") or args.get("packages") or args.get("name") or args.get("spec")
        return f"Install {brief(pkg, 160)}" if pkg else "Install a package"
    if tool in ("network_scan", "port_scan"):
        target = args.get("target") or args.get("host") or args.get("hosts") or ""
        return f"Scan {brief(target, 160)}" if target else "Run a network scan"
    if tool == "computer_task":
        # Route-level computer work: the card has to say which action, on what
        # task, and whether the desktop will actually be touched - the raw args
        # only carry the task string.
        action = str(args.get("action") or "run").strip().lower()
        task = str(args.get("task") or "").strip()
        task_id = str(args.get("task_id") or "").strip()
        dry_run = bool(args.get("dry_run", action not in ("benchmark",)))
        if action == "benchmark":
            limits: list[str] = []
            max_tasks = args.get("max_tasks")
            if isinstance(max_tasks, int) and max_tasks > 0:
                limits.append(f"at most {max_tasks} tasks")
            max_difficulty = args.get("max_difficulty")
            if isinstance(max_difficulty, int):
                limits.append(f"difficulty <= {max_difficulty}")
            categories = args.get("categories")
            if isinstance(categories, (list, tuple)) and categories:
                limits.append("categories: " + brief(", ".join(str(c) for c in categories), 80))
            limits.append("dry run" if dry_run else "live")
            return f"Run computer benchmark ({'; '.join(limits)})"
        if action == "delegate":
            raw_units = args.get("plan_units")
            units = [u for u in raw_units if isinstance(u, dict)] if isinstance(raw_units, list) else []
            head = (
                f'Delegate computer task "{brief(_mask_secrets(task), 120)}"'
                if task
                else "Delegate a computer task"
            )
            if units:
                steps = []
                for unit in units[:6]:
                    role = str(unit.get("role") or "worker")
                    utext = brief(_mask_secrets(str(unit.get("task") or "")), 60)
                    steps.append(f"{role}: {utext}" if utext else role)
                more = f" (+{len(units) - 6} more)" if len(units) > 6 else ""
                return f"{head} in {len(units)} step(s): {'; '.join(steps)}{more} ({'dry run' if dry_run else 'live'})"
            return f"{head} ({'dry run' if dry_run else 'live'})"
        if action == "resume":
            if task_id:
                label = f"Resume computer task {task_id}"
                if task:
                    label = f'Resume computer task "{brief(_mask_secrets(task), 120)}" ({task_id})'
            else:
                label = "Resume a computer task"
            extras: list[str] = []
            status = str(args.get("checkpoint_status") or "").strip()
            if status:
                extras.append(f"last status {status}")
            remaining = args.get("remaining_steps")
            if isinstance(remaining, int) and remaining >= 0:
                extras.append(f"{remaining} step(s) left")
            suffix = " (dry run)" if dry_run else " on the live desktop"
            return f"{label}{suffix}" + (f" ({'; '.join(extras)})" if extras else "")
        verb = "Plan computer task" if dry_run else "Run computer task"
        head = f'{verb} "{brief(_mask_secrets(task), 140)}"' if task else f"{verb} on this PC"
        if task_id:
            head += f" ({task_id})"
        return head + (" (dry run)" if dry_run else " on the live desktop")
    if tool != "computer_action":
        # Unknown or other tools still get a concrete line instead of a bare name.
        for key in ("url", "path", "target", "command", "query", "name", "task", "action"):
            value = args.get(key)
            if value:
                return f"{tool.replace('_', ' ')}: {brief(value, 140)}"
        return tool.replace("_", " ")
    action = str(args.get("action") or "")
    inner = args.get("args") if isinstance(args.get("args"), dict) else {}
    if action == "type":
        text = str(inner.get("text") or "")
        shown = text if len(text) <= 160 else text[:157] + "..."
        target = str(inner.get("expect") or "").strip()
        where = f" in {target}" if target else ""
        return f'Type "{shown}"{where}'
    if action == "press_key":
        return f"Press {inner.get('key')} on the live desktop"
    if action == "hotkey":
        keys = "+".join(str(k) for k in (inner.get("keys") or []))
        return f"Press {keys} on the live desktop"
    if action == "open_application":
        app = inner.get("name") or "an application"
        path = inner.get("path")
        return f"Open {app}" + (f" with {path}" if path else "")
    if action == "close_application":
        return f"Close {inner.get('name') or 'an application'}"
    if action in ("click", "double_click", "right_click"):
        return f"{action.replace('_', ' ').title()} at ({inner.get('x')}, {inner.get('y')})"
    if action == "scroll":
        return f"Scroll {inner.get('amount')} on the live desktop"
    if action == "focus_window":
        return f"Bring {inner.get('name') or 'a window'} to the front"
    return f"Computer action {action}".strip()


def _suggest_resources(args: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for value in _path_values(args):
        text = str(value)
        # Path/directory scopes only. Loose network prefixes like "10." or
        # "192.168." used to be emitted as resources, and a substring grant on
        # those matched almost any later call of the same tool.
        for token in ("~/Downloads", "~/Documents", "~/", "/home/"):
            if token in text and token not in out:
                out.append(token)
    return out


def _suggest_purpose(args: dict[str, Any], safety: dict[str, Any]) -> str:
    text = _flatten_args(args).lower()
    for word in ("malware", "incident", "backup", "recovery", "daily_report", "report", "trading", "wallet", "deploy", "message"):
        if word in text:
            return word
    lines = set(int(x) for x in (safety or {}).get("red_lines", []))
    if 3 in lines:
        return "defensive_scan"
    if 4 in lines or 8 in lines:
        return "authorized_security"
    if 6 in lines:
        return "agent_wallet"
    if 9 in lines:
        return "delegated_communication"
    return ""


def _flatten_args(args: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in sorted((args or {}).items()):
        if isinstance(value, dict):
            parts.append(f"{key} " + _flatten_args(value))
        elif isinstance(value, (list, tuple, set)):
            parts.append(f"{key} " + " ".join(str(x) for x in value))
        else:
            parts.append(f"{key} {value}")
    return " ".join(parts)


def _args_match_resources(args: dict[str, Any], resources: list[str]) -> bool:
    """True when one argument value points inside an approved resource scope.

    Matching is anchored to the resource itself: a directory or URL scope only
    matches at the start of a path-like token (or of its globbed form), never
    as a loose substring of the whole command line. Otherwise a grant scoped to
    "~/Downloads" (or a leftover token like "10.") would authorize any later
    call that merely contains those characters.
    """
    tokens: list[str] = []
    for value in _path_values(args):
        text = str(value).replace("\\", "/").strip()
        if not text:
            continue
        tokens.append(text)
        tokens.extend(part.strip("'\"\x60") for part in text.split() if part.strip("'\"\x60"))
    for raw in resources:
        pattern = str(raw).strip().replace("\\", "/")
        p_low = pattern.lower()
        if not p_low:
            continue
        for token in tokens:
            v_low = token.lower()
            if fnmatch.fnmatch(token, pattern) or fnmatch.fnmatch(v_low, p_low):
                return True
            if not v_low.startswith(p_low):
                continue
            if len(v_low) == len(p_low):
                return True
            if v_low[len(p_low)] in "/\\?#:=,;":
                return True
    return False


def _path_values(args: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key, value in (args or {}).items():
        if isinstance(value, dict):
            out.extend(_path_values(value))
        elif isinstance(value, (list, tuple, set)):
            out.extend(str(x) for x in value)
        elif key.lower() in {"path", "file", "folder", "directory", "target", "url", "resource", "command", "query", "scope"}:
            out.append(str(value))
    return out


def _bounded_result(result: Any, limit: int = 20000) -> dict[str, Any]:
    """A retry result small enough to persist beside the approval request."""
    try:
        payload = dict(result) if isinstance(result, dict) else {"result": result}
    except Exception:  # noqa: BLE001 - a result that cannot be copied is still evidence
        return {"preview": str(result)[:limit]}
    try:
        text = json.dumps(payload, default=str)
    except Exception:  # noqa: BLE001
        text = str(payload)
    if len(text) <= limit:
        return payload
    return {"truncated": True, "preview": text[:limit]}


def await_resolution(
    store: ApprovalStore | None,
    request_id: str,
    timeout: float,
    *,
    poll: float = 0.2,
    sleep: Any = time.sleep,
    should_cancel: Any = None,
) -> dict[str, Any]:
    """Block one agent turn until its approval card is answered, or time out.

    Returns ``state`` one of ``approved`` / ``denied`` / ``timeout`` /
    ``missing`` / ``unavailable``. An approved request normally carries the
    result of the endpoint's retry; when it does not (a CLI approval without
    ``--retry``), the caller executes the exact approved call itself.
    """
    if store is None or not request_id:
        return {"state": "unavailable"}
    deadline = time.monotonic() + max(0.0, float(timeout))
    approved_at: float | None = None
    while True:
        if should_cancel is not None and should_cancel():
            return {"state": "cancelled"}
        req = store.get_request(request_id)
        if req is None:
            return {"state": "missing", "request_id": request_id}
        if req.status == "denied":
            return {"state": "denied", "request": req.to_dict(), "reason": req.resolution or "denied"}
        if req.status == "approved":
            if req.retry_state in {"done", "error"}:
                retry = store.get_retry_result(request_id) if hasattr(store, "get_retry_result") else None
                return {
                    "state": "approved",
                    "request": req.to_dict(),
                    "retry": retry,
                    "retry_error": req.retry_error,
                }
            if req.retry_state == "none":
                # The card resolves and retries in two steps. Give the retry a
                # moment before assuming this approval came from a CLI that
                # approved without one.
                if approved_at is None:
                    approved_at = time.monotonic()
                elif time.monotonic() - approved_at >= 2.0:
                    return {"state": "approved", "request": req.to_dict(), "retry": None}
        if time.monotonic() >= deadline:
            return {"state": "timeout", "request": req.to_dict()}
        sleep(poll)


__all__ = [
    "ApprovalBundle",
    "ApprovalGrant",
    "ApprovalRequest",
    "ApprovalStore",
    "await_resolution",
    "is_expired",
    "request_expiry",
]
