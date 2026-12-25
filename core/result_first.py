"""Result-first answers: do the task and report what happened, not a plan.

Two failure modes make a companion sound useless:

* answering a request with a plan/proposal ("PROPOSAL: 1. Use ls ...") instead
  of doing it and reporting the result;
* claiming "I don't have access to your PC" when it is running on that PC.

These helpers are deterministic (zero tokens). The agent loop uses them to
nudge a plan-only final answer back to tools; the council uses them to reject a
synthesizer that echoed the plan instead of the execution results. An explicit
"how do I ..." ask is left alone: there the steps ARE the wanted answer.
"""

from __future__ import annotations

import re

_HOW_RE = re.compile(
    r"\b(?:how\s+(?:do|can|should|would|to)\b|steps?\s+(?:to|for)\b|"
    r"explain\s+how|show\s+me\s+how|tell\s+me\s+how|teach\s+me|walk\s+me\s+through|"
    r"guide\s+me|tutorial|instructions?\s+(?:for|on|to)|what\s+are\s+the\s+steps)\b",
    re.I,
)

_NO_ACCESS_RE = re.compile(
    r"\b(?:i\s+(?:do\s+not|don't|dont)\s+have\s+(?:direct\s+)?access\s+to|"
    r"i\s+(?:cannot|can't|can not|am\s+unable\s+to|am\s+not\s+able\s+to)\s+(?:directly\s+)?"
    r"(?:access|see|browse|read|check|inspect|reach|look\s+(?:at|through)))\s+"
    r"(?:(?:your|the)\s+(?:pc|computer|machine|device|files?|folders?|directories|system|disk|drive)\b|"
    r"(?:the\s+)?[a-z][a-z _-]{0,24}?\s+on\s+(?:your|the)\s+(?:pc|computer|machine|device|system)\b)",
    re.I,
)

_PLAN_HEAD_RE = re.compile(
    r"^\s*(?:#{1,4}\s*)?(?:\*\*|__)?\s*(?:proposal|plan|proposed\s+plan|approach|steps|"
    r"action\s+plan|here'?s\s+(?:my|a|the)\s+plan|to\s+do\s+this|"
    r"i(?:'ll| will| am going to)|let\s+me\s+(?:check|look|see\s+if|try|search|run|inspect|start|find|use))\b",
    re.I,
)

_STEP_LINE_RE = re.compile(
    r"^\s*(?:\d+[\.\):]|[-*])\s+(?:\*\*)?"
    r"(?:use|check|search|run|open|list|find|look|inspect|verify|confirm|create|write|install|"
    r"compile|gather|determine|identify|locate|browse|read|scan|query|test|try|start|launch|"
    r"navigate|execute|delete|move|copy|update|fix|build|set\s+up|download)\b",
    re.I,
)

_RESULT_MARK_RE = re.compile(
    r"\b(?:you\s+have|there\s+(?:are|is)|i\s+found|found\s+\d|i\s+checked|i\s+ran|"
    r"i\s+searched|i\s+looked|installed\s*:|not\s+installed|no\s+games|none\s+found|"
    r"is\s+installed|are\s+installed|returned|exit\s+code|result\s*:)\b",
    re.I,
)


def asks_for_how(text: str) -> bool:
    """True when the person asked *how* to do something (steps are wanted)."""
    return bool(_HOW_RE.search(str(text or "")))


def claims_no_access(text: str) -> bool:
    """True when the answer says it cannot reach the PC it runs on."""
    return bool(_NO_ACCESS_RE.search(str(text or "")))


def looks_like_plan_only(text: str) -> bool:
    """True when an answer is a proposal / list of steps instead of a result."""
    body = str(text or "").strip()
    if not body:
        return False
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    step_lines = sum(1 for ln in lines if _STEP_LINE_RE.match(ln))
    # A result only counts outside the numbered step lines: "1. Check whether
    # there are games in Steam" is still a step, not a finding.
    plain = "\n".join(ln for ln in lines if not _STEP_LINE_RE.match(ln))
    has_result = bool(_RESULT_MARK_RE.search(plain))
    if _PLAN_HEAD_RE.match(lines[0]) and not has_result:
        return True
    return step_lines >= 2 and not has_result


def results_nudge(answer: str, task: str, *, has_tools: bool = True) -> str | None:
    """Follow-up instruction when a final answer dodged the request.

    Returns None when the person asked how to do it (steps are the answer) and
    the answer is not refusing the PC, or when the answer already reports a
    result. Otherwise returns the user-turn message that sends the agent back
    to its tools. A "I cannot access your PC" refusal is nudged even for a
    how-to ask: the model runs on that PC and steps grounded in the real
    machine are better than a blanket refusal.
    """
    if claims_no_access(answer):
        return (
            "You run directly on this PC with full access - never say you cannot access it. "
            "Open the real folders/files with tools now and report what you actually find. "
            "Request: " + str(task or "")[:300]
        )
    if asks_for_how(task):
        return None
    if has_tools and looks_like_plan_only(answer):
        return (
            "That was a plan, not a result. The person asked you to do it, not describe steps. "
            "Carry out the task now with tools and answer with what you actually found or did. "
            "Only give steps if the person explicitly asks how to do it. "
            "Request: " + str(task or "")[:300]
        )
    return None
