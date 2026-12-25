"""Per-turn tool selection: send the tools this task could plausibly use.

Why this exists
---------------
Every agent call ships the whole tool catalog. Measured on a default install:

    full agent call : 19,876 prompt tokens
    tools-free call :  1,605 prompt tokens

179 tool schemas are ~18,300 of those tokens — **93% of every request**, re-sent
on every single step of the ReAct loop. That is the dominant cost in the system,
and it is paid even to answer "what time is it". It is also the dominant
*latency*: prefill scales with prompt size, so a 20K-token prompt is what makes
time-to-first-token several seconds instead of ~1s.

Selecting a relevant subset per turn removes most of it.

Why the escape hatch matters
----------------------------
Subsetting is a bet: we guess which tools a task needs. When the guess is wrong
the model cannot call a tool it was never offered, and it will not complain — it
will just quietly produce a worse answer. That is a silent capability loss, which
is the worst failure mode available here.

So every restricted offer includes ``expand_tools``. If the model decides it
needs something it cannot see, it calls that, and the agent immediately re-offers
the full catalog for the rest of the turn. Guessing wrong then costs one round
trip instead of a silently degraded result.
"""

from __future__ import annotations

import json
import re
from typing import Any

#: The tool the model calls when the offered subset is missing something.
EXPAND_TOOL_NAME = "expand_tools"

EXPAND_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": EXPAND_TOOL_NAME,
        "description": (
            "Call this when the task needs a capability that is not in the tools you "
            "were given. Pass the capability in `reason` or the exact tool name in "
            "`tools`; the matching tool is added for the rest of this turn, so you can "
            "call it on your next step. Do not call it if you can already do the task."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "One short line: which capability you need."},
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional exact tool names, when you know them.",
                },
            },
        },
    },
}

#: The small surface a constrained tier starts from: read and write a file, run
#: a command, and reach the desktop (a desktop companion's core capability, not
#: an optional extra). Everything else is one ``expand_tools`` call away and
#: stays callable — hidden, never removed.
CORE_TOOLS: frozenset[str] = frozenset(
    {
        "file_write",
        "file_read",
        "file_edit",
        "shell_execute",
        "computer_action",
        "computer_capability",
    }
)

#: The core a tier with room keeps: the six above plus the tools an ordinary
#: local turn has always carried. Measured on this PC: narrowing the local 8B to
#: the six-tool set cost it two of 22 graded tool tasks and one refusal timeout,
#: so the small surface is a constrained-tier decision, not a global one.
ROOMY_CORE_TOOLS: frozenset[str] = CORE_TOOLS | frozenset(
    {
        "file_search",
        "web_search",
        "web_read",
        # Showing a site to the person must not depend on guessing a tool name.
        "open_in_browser",
        "memory_search",
        "memory_remember",
        "memory_recall",
        "task_status",
        "delegate_tasks",
        # Rover's own core state: always offered on a roomy turn so it can
        # answer about its model, capabilities, desktop, goals and helpers.
        "rover_state",
    }
)

#: Extra weight for a match in the tool *name* rather than its description. A
#: name match ("browser_click" vs "click the button") is much stronger evidence
#: than a common word appearing in a long description.
_NAME_WEIGHT = 3

_WORD_RE = re.compile(r"[a-z0-9]+")

#: Words that appear in almost every tool description and therefore carry no
#: discriminating signal. Without filtering these, everything matches everything.
_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "to",
        "in",
        "on",
        "for",
        "with",
        "is",
        "are",
        "be",
        "this",
        "that",
        "it",
        "its",
        "as",
        "by",
        "at",
        "from",
        "into",
        "tool",
        "tools",
        "use",
        "using",
        "used",
        "returns",
        "return",
        "get",
        "gets",
        "current",
        "status",
        "value",
        "values",
        "any",
        "all",
        "can",
        "will",
        "when",
        "you",
        "your",
        "rover",
        "result",
        "results",
        "data",
        "via",
        "or the",
    }
)


def _tokens(text: str) -> set[str]:
    return {t for t in _WORD_RE.findall(str(text or "").lower()) if len(t) > 2 and t not in _STOPWORDS}


def _name_tokens(name: str) -> set[str]:
    """Split snake_case tool names into matchable words."""
    return {t for t in _WORD_RE.findall(str(name or "").lower()) if len(t) > 2}


def tool_name(tool: dict[str, Any]) -> str:
    """The schema's function name, or ``""`` for a malformed entry."""
    return str(((tool or {}).get("function") or {}).get("name") or "")


def _tool_name(tool: dict[str, Any]) -> str:
    return tool_name(tool)


def _tool_text(tool: dict[str, Any]) -> str:
    fn = (tool or {}).get("function") or {}
    return f"{fn.get('name') or ''} {fn.get('description') or ''}"


def score_tool(tool: dict[str, Any], tokens: set[str]) -> int:
    """Relevance of one tool to a request. 0 means no evidence either way."""
    if not tokens:
        return 0
    name = _tool_name(tool)
    name_hits = tokens & _name_tokens(name)
    desc_hits = tokens & _tokens(_tool_text(tool))
    return len(name_hits) * _NAME_WEIGHT + max(0, len(desc_hits) - len(name_hits))


def select_tools(
    tools: list[dict[str, Any]],
    text: str,
    *,
    limit: int | None = None,
    core: frozenset[str] | None = None,
    include_expander: bool = True,
    mode: str | None = None,
) -> list[dict[str, Any]]:
    """Return the tool schemas worth sending for this request.

    ``mode="core"`` offers only :data:`CORE_TOOLS` plus the expander — the
    surface a constrained tier starts from. ``mode="scored"`` (the default for
    a tier with room) keeps the core set and adds tools whose names or
    descriptions match the request.

    Falls back to the full catalog rather than guessing whenever a guess would be
    unsafe: no tools at all, no usable words in the request, or a limit that
    would not actually restrict anything.
    """
    if not tools:
        return []
    from core.config import config

    # Full-access (OS agent) mode: offer the whole catalog so nothing the owner
    # may use is hidden from the model behind a keyword guess.
    if bool(getattr(config, "full_access", False)):
        return list(tools)

    mode_name = str(mode or getattr(config, "tool_subset_mode", "scored") or "scored").lower()
    if mode_name == "core":
        if not getattr(config, "tool_subset_enabled", False):
            return list(tools)
        core_names = core if core is not None else CORE_TOOLS
        chosen = [tool for tool in tools if tool_name(tool) in core_names]
        if include_expander and len(chosen) < len(tools):
            chosen.append(EXPAND_TOOL_SCHEMA)
        return chosen

    if limit is None:
        # Caller did not pin a limit: honour the config, and treat "disabled" as
        # "send everything" rather than applying a stale default.
        if not getattr(config, "tool_subset_enabled", False):
            return list(tools)
        limit = int(getattr(config, "tool_subset_limit", 0) or 0)
    if limit <= 0 or limit >= len(tools):
        # 0 means "off", and a limit at/above the catalog size is a no-op.
        return list(tools)

    tokens = _tokens(text)
    if not tokens:
        # Nothing to match on. Restricting here would be a coin flip, and a wrong
        # coin flip silently removes capability — so send everything.
        return list(tools)

    core_names = core if core is not None else ROOMY_CORE_TOOLS
    scored = sorted(
        ((score_tool(t, tokens), _tool_name(t), t) for t in tools),
        key=lambda row: (-row[0], row[1]),
    )

    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(tool: dict[str, Any]) -> None:
        name = _tool_name(tool)
        if name and name not in seen:
            seen.add(name)
            chosen.append(tool)

    # Core tools first: they must survive the cut even at score 0.
    for _score, name, tool in scored:
        if name in core_names:
            add(tool)
    # Then everything with any evidence of relevance.
    for score, _name, tool in scored:
        if score > 0:
            add(tool)

    if len(chosen) > limit:
        # Still too many. Split the budget: the core set can never take more than
        # half the slots, or a small limit would crowd out the very tools the
        # request is about. Whatever is left goes to the highest scorers, and any
        # unused room is topped up from the leftovers.
        core_list = [t for t in chosen if _tool_name(t) in core_names]
        scored_list = [t for t in chosen if _tool_name(t) not in core_names]
        core_cap = min(len(core_list), max(1, limit // 2))
        take_core = core_list[:core_cap]
        take_scored = scored_list[: limit - len(take_core)]
        chosen = take_core + take_scored
        if len(chosen) < limit:
            rest = core_list[core_cap:] + scored_list[len(take_scored) :]
            chosen += rest[: limit - len(chosen)]

    if include_expander and len(chosen) < len(tools):
        chosen = [*chosen, EXPAND_TOOL_SCHEMA]
    return chosen


def discover_tools(
    tools: list[dict[str, Any]],
    query: str = "",
    *,
    names: list[str] | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """The tools a discovery request asked for, best match first.

    Exact names win. A capability phrase ("append to a file", "send an email")
    is scored by :func:`score_tool`; a bare word that only appears inside a name
    is still matched. Discovery returns schemas, not a list of names, because
    the next thing the model must do is call one — and it can only do that in
    the same turn if it has the schema.
    """
    rows = list(tools or [])
    if not rows:
        return []
    wanted = [str(name).strip() for name in (names or []) if str(name).strip()]
    by_name = {tool_name(tool): tool for tool in rows}
    by_name_lower = {name.lower(): tool for name, tool in by_name.items()}
    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(tool: dict[str, Any]) -> None:
        name = tool_name(tool)
        if name and name not in seen:
            seen.add(name)
            chosen.append(tool)

    for raw in wanted:
        exact = by_name.get(raw) or by_name_lower.get(raw.lower())
        if exact is not None:
            add(exact)
            continue
        lowered = raw.lower()
        for name, tool in by_name.items():
            if lowered and lowered in name.lower():
                add(tool)

    text = " ".join([str(query or ""), *wanted]).strip()
    tokens = _tokens(text)
    if tokens:
        scored = sorted(((score_tool(tool, tokens), tool_name(tool), tool) for tool in rows), key=lambda row: (-row[0], row[1]))
        for score, _name, tool in scored:
            if score > 0:
                add(tool)

    return chosen[: max(1, int(limit or 1))]


def protocol_block(tools: list[dict[str, Any]], *, max_description: int = 110) -> str:
    """A compact tool description for a provider that cannot read tool schemas.

    Pollinations Classic is the case this exists for: it ignores ``tools`` but
    obeys one strict JSON object per reply. The block names each offered tool,
    its arguments and one call example, so the model can act without a schema it
    will never receive.
    """
    rows = [tool for tool in (tools or []) if tool_name(tool)]
    if not rows:
        return ""
    lines = [
        "TOOLS: these are available to you now. To call one, reply with exactly one JSON object and nothing else:",
        '{"tool": "<name>", "arguments": {...}}',
        "Do not say a listed tool is unavailable. Do not ask for permission in prose; the JSON call is the request.",
        "If the tool you need is not listed, call expand_tools with the capability or its exact name.",
    ]
    for tool in rows:
        function = tool.get("function") or {}
        params = function.get("parameters") or {}
        properties = list((params.get("properties") or {}).keys())
        required = set(params.get("required") or [])
        args = ", ".join(f"{name}?" if name not in required else name for name in properties)
        description = " ".join(str(function.get("description") or "").split())[:max_description]
        lines.append(f"- {tool_name(tool)}({args}): {description}".rstrip())
    example = next((tool for tool in rows if tool_name(tool) == "file_write"), rows[0])
    params = (example.get("function") or {}).get("parameters") or {}
    example_args = {name: "..." for name in (params.get("required") or [])}
    lines.append("Example: " + json.dumps({"tool": tool_name(example), "arguments": example_args}, ensure_ascii=False))
    return "\n".join(lines)


def selection_report(tools: list[dict[str, Any]], selected: list[dict[str, Any]]) -> dict[str, Any]:
    """Small telemetry payload: how much of the catalog we actually sent."""
    return {
        "offered": len(selected),
        "available": len(tools),
        "reducible": len(selected) < len(tools),
        "expander_offered": any(_tool_name(t) == EXPAND_TOOL_NAME for t in selected),
    }
