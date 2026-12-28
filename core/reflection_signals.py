"""Shared predicates for reading tool failures and user corrections.

One place so the agent loop, lessons store, reflection and the tool registry
agree on what a failed result is and what a directed user correction is.
Nothing here searches successful output for the bare words "error"/"failed",
and a policy pause that merely waits for the person is not a tool failure.
"""

from __future__ import annotations

import re

FAILED_STATUS = frozenset({"error", "failed", "failure", "timeout", "cancelled", "canceled", "denied", "blocked"})

# Gates that stopped a tool to ask the person, or refused it by policy: these
# are normal approval flow, not tool failures to learn from.
_PAUSE_ERROR_CODES = frozenset({"APPROVAL_REQUIRED", "POLICY_DENIED", "PERMISSION_DENIED"})
_PAUSE_ERROR_VALUES = frozenset({"acknowledgement_required", "refused_by_inventory"})

# Directed correction phrasing only. Bare "wrong", "incorrect" or "I said" in
# an ordinary request ("what went wrong with the build?") is not a correction.
_STRONG_CORRECTION = re.compile(
    r"(?:"
    r"\byou(?:'re| are| were)\s+(?:wrong|incorrect|mistaken)\b|"
    r"\b(?:that|this)(?:'s| is| was)\s+(?:wrong|incorrect)\b|"
    r"\b(?:that|this)(?:'s| is| was)\s+not\s+(?:right\b(?!\s+now\b)|what\b)|"
    r"\bnot what i (?:asked|meant|wanted)\b|"
    r"\bno,?\s+not\b(?!\s+(?:sure|now|yet|only|just|really)\b)|"
    r"\bi meant\b(?!\s+to\s+ask\b)|"
    r"\byou (?:misunderstood|made a mistake|got (?:that|this) wrong)\b|"
    r"\bdon'?t do that\b|\bstop doing that\b"
    r")",
    re.IGNORECASE,
)
_WEAK_CORRECTION = re.compile(
    r"(?:"
    r"\byour\s+(?:answer|response|result|output|code|edit|fix)\s+(?:is|was)\s+(?:wrong|incorrect)\b|"
    r"\b(?:answer|response|result|output|code|edit|fix)\s+(?:is|was)\s+(?:wrong|incorrect)\b"
    r")",
    re.IGNORECASE,
)
_CORRECTION = re.compile(_STRONG_CORRECTION.pattern + "|" + _WEAK_CORRECTION.pattern, re.IGNORECASE)

_HEAD_ERROR = re.compile(r'"(?:error|error_message)"\s*:\s*(?:"([^"]*)"|true)', re.IGNORECASE)
_HEAD_FALSE = re.compile(r'"(?:success|ok)"\s*:\s*false\b', re.IGNORECASE)
_HEAD_BAD_STATUS = re.compile(
    r'"status"\s*:\s*"(?:error|failed|failure|timeout|cancelled|canceled|denied|blocked)"', re.IGNORECASE
)


def is_policy_pause(payload: dict) -> bool:
    """True when a result is an approval/acknowledgement wait or policy refusal."""
    if not isinstance(payload, dict):
        return False
    code = str(payload.get("error_code") or "").strip().upper()
    if code in _PAUSE_ERROR_CODES:
        return True
    if payload.get("approval_required") is True or payload.get("acknowledgement_required") is True:
        return True
    if str(payload.get("error") or "").strip().lower() in _PAUSE_ERROR_VALUES:
        return True
    return False


def payload_failed(payload: dict) -> bool:
    """Read the structured failure fields a tool result carries.

    Never searches free text: a successful result may quote the words
    "error" or "failed" in its output (logs, docs, a grep hit) without
    being a failure.
    """
    if not isinstance(payload, dict):
        return False
    if is_policy_pause(payload):
        return False
    if payload.get("error") or payload.get("error_message"):
        return True
    if payload.get("success") is False or payload.get("ok") is False:
        return True
    status = str(payload.get("status") or "").strip().lower()
    if status in FAILED_STATUS:
        return True
    code = str(payload.get("error_code") or "").strip().lower()
    if code and code not in {"ok", "success", "none"}:
        return True
    for key in ("returncode", "exit_code", "exitcode"):
        if key in payload:
            val = payload.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val != 0:
                return True
    if payload.get("timed_out") is True or payload.get("cancelled") is True:
        return True
    return False


def payload_strong_failed(payload: dict) -> bool:
    """A failure signal explicit enough to override an explicit failed:false.

    A bare "error" key is not strong (a successful search result can quote
    one); ok/success false, a failed status, a non-ok error_code, a nonzero
    exit code or a timeout are.
    """
    if not isinstance(payload, dict) or is_policy_pause(payload):
        return False
    if payload.get("success") is False or payload.get("ok") is False:
        return True
    status = str(payload.get("status") or "").strip().lower()
    if status in FAILED_STATUS:
        return True
    code = str(payload.get("error_code") or "").strip().lower()
    if code and code not in {"ok", "success", "none"}:
        return True
    for key in ("returncode", "exit_code", "exitcode"):
        if key in payload:
            val = payload.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val != 0:
                return True
    if payload.get("timed_out") is True or payload.get("cancelled") is True:
        return True
    return False


def head_failed(head: str, strong_only: bool = False) -> bool:
    """Failure markers near the start of a clipped JSON payload."""
    head = str(head or "")[:400]
    failed = bool(_HEAD_FALSE.search(head) or _HEAD_BAD_STATUS.search(head))
    if not failed and not strong_only:
        for hit in _HEAD_ERROR.finditer(head):
            value = (hit.group(1) or "").strip().lower()
            if value not in {"", "false", "none", "null", "ok", "success"}:
                failed = True
                break
    return failed


def result_failed(result) -> bool:
    """True when a tool result dict reports failure (not a policy pause)."""
    return payload_failed(result) if isinstance(result, dict) else False


def is_directed_correction(text: str) -> bool:
    """True only when a user message directs a correction at the previous answer."""
    text = str(text or "")
    if _STRONG_CORRECTION.search(text):
        return True
    if _WEAK_CORRECTION.search(text):
        # "Check whether the code is wrong?" asks a question; it is not a correction.
        if "?" in text or re.search(r"\b(?:whether|if)\b", text, re.IGNORECASE):
            return False
        return True
    return False
