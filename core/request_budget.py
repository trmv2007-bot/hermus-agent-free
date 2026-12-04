"""Measure a model request before it is sent, and refuse one that cannot fit.

A free tier publishes a prompt ceiling and enforces it with HTTP 413 before the
model sees the turn. Measured on this PC (HOME-283): Pollinations Classic allows
16,000 characters counting messages and tools, and the product's default turn
was 31,872 — 15,806 of messages plus 16,066 of 41 tool schemas. The endpoint
rejected the request before it could call a tool, and no amount of model quality
fixes a request that is never sent.

So the size is computed from the exact wire body (:func:`wire_messages`,
:func:`wire_tools`) and fitted in the cheapest order that preserves capability:

* **compact** the system prompt when the caller can supply a smaller one,
* **disclose** only the core tool set (the rest stay reachable through
  ``expand_tools``),
* **trim** older history as a last resort.

A request that still does not fit is refused with one plain sentence naming the
tier and the number. It is never sent for the endpoint to reject: a known 413 is
a request the product decided not to make, and saying so is the honest answer.

The numbers here are not invented. Only a provider whose preset carries a
measured, published ``max_request_chars`` has a budget; everything else is
unmetered by this module.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .providers import get_provider, uses_text_tool_protocol


@dataclass(frozen=True)
class TierBudget:
    """One provider's published request ceiling."""

    provider: str
    label: str
    max_chars: int


@dataclass(frozen=True)
class RequestSize:
    """What one request costs, from the body that would go on the wire."""

    total_chars: int
    message_chars: int
    tool_chars: int
    messages: int
    tools: int

    def as_dict(self) -> dict[str, int]:
        return {
            "total_chars": self.total_chars,
            "message_chars": self.message_chars,
            "tool_chars": self.tool_chars,
            "messages": self.messages,
            "tools": self.tools,
        }


@dataclass
class FittedRequest:
    """A request that fits, with what had to change to make it fit."""

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    size: RequestSize
    budget: TierBudget | None
    compacted: bool = False
    tools_dropped: list[str] = field(default_factory=list)
    history_trimmed: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.compacted or self.tools_dropped or self.history_trimmed)


class RequestTooLargeError(Exception):
    """A request that cannot fit its tier, with the sentence a person should see."""

    def __init__(self, budget: TierBudget, size: RequestSize, tried: list[str] | None = None):
        self.budget = budget
        self.size = size
        what = " and ".join(tried or []) or "a smaller prompt and a smaller tool set"
        self.sentence = (
            f"{budget.label} allows {budget.max_chars:,} characters per request, and this turn needs "
            f"{size.total_chars:,} even after {what}. Nothing was sent; a different model or a shorter "
            f"request is needed."
        )
        super().__init__(self.sentence)


def budget_for(provider: str) -> TierBudget | None:
    """The published ceiling for a provider, or ``None`` when it has none."""
    preset = get_provider(provider)
    cap = preset.get("max_request_chars")
    try:
        max_chars = int(cap or 0)
    except (TypeError, ValueError):
        max_chars = 0
    if max_chars <= 0:
        return None
    label = str(preset.get("budget_label") or preset.get("name") or provider).strip()
    return TierBudget(provider=str(provider or "").lower(), label=label, max_chars=max_chars)


def wire_tools(tools: list[dict[str, Any]] | None, provider: str) -> list[dict[str, Any]]:
    """The tool schemas that actually go on the wire for this provider.

    A text-protocol provider gets none: its tools are described inside the
    prompt, and sending schemas it ignores would spend budget for nothing.
    """
    if uses_text_tool_protocol(provider):
        return []
    return list(tools or [])


def wire_messages(messages: list[dict[str, Any]] | None, provider: str) -> list[dict[str, Any]]:
    """The message list that actually goes on the wire for this provider.

    A chat-only provider cannot read OpenAI ``tool_calls``. Its own calls are
    written back as the JSON objects it produced, and a tool result becomes a
    plain user observation — which is exactly what the prompt protocol asked
    for.
    """
    rows = list(messages or [])
    if not uses_text_tool_protocol(provider):
        try:
            from .openai_compat import _normalize_messages

            return _normalize_messages(rows)
        except Exception:
            return rows

    out: list[dict[str, Any]] = []
    for message in rows:
        role = str(message.get("role") or "user")
        content = message.get("content", "")
        content = "" if content is None else str(content)
        if role == "tool":
            name = str(message.get("name") or "")
            out.append({"role": "user", "content": f"Tool {name} returned:\n{content}"})
            continue
        if message.get("tool_calls"):
            calls = []
            for call in message.get("tool_calls") or []:
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = function.get("name") or call.get("name") or ""
                arguments = function.get("arguments", call.get("arguments", {}))
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments) if arguments else {}
                    except Exception:
                        arguments = {"raw": arguments}
                calls.append(json.dumps({"tool": str(name), "arguments": arguments}, ensure_ascii=False, default=str))
            content = (content + "\n" + "\n".join(calls)).strip()
        out.append({"role": role, "content": content})
    return out


def measure_request(
    messages: list[dict[str, Any]] | None,
    tools: list[dict[str, Any]] | None,
    provider: str,
) -> RequestSize:
    """Characters the endpoint will count, from the exact body that would be sent."""
    sent_messages = wire_messages(messages, provider)
    sent_tools = wire_tools(tools, provider)
    message_chars = len(json.dumps(sent_messages, ensure_ascii=False, default=str))
    tool_chars = len(json.dumps(sent_tools, ensure_ascii=False, default=str))
    return RequestSize(
        total_chars=message_chars + tool_chars,
        message_chars=message_chars,
        tool_chars=tool_chars,
        messages=len(sent_messages),
        tools=len(sent_tools),
    )


def core_schemas(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The core offer: the six named tools plus the discovery tool."""
    from .tool_select import CORE_TOOLS, EXPAND_TOOL_SCHEMA, tool_name

    rows = list(tools or [])
    core = [tool for tool in rows if tool_name(tool) in CORE_TOOLS]
    if not core:
        return []
    if len(core) < len(rows) and not any(tool_name(tool) == EXPAND_TOOL_SCHEMA["function"]["name"] for tool in core):
        core.append(EXPAND_TOOL_SCHEMA)
    return core


def trim_history(
    messages: list[dict[str, Any]],
    *,
    keep_recent: int = 6,
    content_chars: int = 1500,
) -> tuple[list[dict[str, Any]], int]:
    """Keep the system prompt, the opening request and the newest steps.

    Older tool observations are where a long turn's bytes go, and the newest
    steps are the ones the next decision depends on. This is a last resort after
    the prompt and the tool set have already been reduced, and it reports how
    many messages it dropped so the caller can say what happened.
    """
    rows = list(messages or [])
    if len(rows) <= keep_recent + 2:
        return rows, 0
    head = rows[:2]
    tail = [dict(message) for message in rows[-keep_recent:]]
    for message in tail:
        content = message.get("content")
        if isinstance(content, str) and len(content) > content_chars:
            message["content"] = content[:content_chars].rstrip() + "…"
    kept = head + tail
    return kept, len(rows) - len(kept)


def _drop_tool_names(tools: list[dict[str, Any]] | None) -> list[str]:
    from .tool_select import tool_name

    return [tool_name(tool) for tool in (tools or []) if tool_name(tool)]


def fit_request(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    provider: str,
    *,
    compact_system: Callable[[], str] | None = None,
) -> FittedRequest:
    """Fit one request to its provider's ceiling, or raise :class:`RequestTooLargeError`.

    The order is deliberate: compacting the prompt keeps every capability, and
    hiding a tool is recoverable in the same turn through ``expand_tools``.
    Trimming history is last because it removes evidence the next step may need.
    """
    budget = budget_for(provider)
    working_messages = list(messages or [])
    working_tools = list(tools or [])
    size = measure_request(working_messages, working_tools, provider)
    if budget is None or size.total_chars <= budget.max_chars:
        return FittedRequest(working_messages, working_tools, size, budget)

    tried: list[str] = []
    compacted = False
    dropped_tools: list[str] = []
    if compact_system is not None and working_messages and str(working_messages[0].get("role")) == "system":
        try:
            compact = compact_system() or ""
        except Exception:
            compact = ""
        if compact and compact != str(working_messages[0].get("content") or ""):
            candidate_messages = [dict(working_messages[0], content=compact), *working_messages[1:]]
            candidate_size = measure_request(candidate_messages, working_tools, provider)
            if candidate_size.total_chars <= budget.max_chars:
                return FittedRequest(candidate_messages, working_tools, candidate_size, budget, compacted=True)
            working_messages = candidate_messages
            compacted = True
            tried.append("compacting the system prompt")

    if working_tools:
        core = core_schemas(working_tools)
        if core and len(core) < len(working_tools):
            core_names = {_name(tool) for tool in core}
            dropped_tools = [name for name in _drop_tool_names(working_tools) if name not in core_names]
            candidate_size = measure_request(working_messages, core, provider)
            if candidate_size.total_chars <= budget.max_chars:
                return FittedRequest(
                    working_messages,
                    core,
                    candidate_size,
                    budget,
                    compacted=compacted,
                    tools_dropped=dropped_tools,
                )
            working_tools = core
            tried.append("hiding every non-core tool")

    trimmed, dropped_messages = trim_history(working_messages)
    if dropped_messages:
        candidate_size = measure_request(trimmed, working_tools, provider)
        if candidate_size.total_chars <= budget.max_chars:
            return FittedRequest(
                trimmed,
                working_tools,
                candidate_size,
                budget,
                compacted=compacted,
                tools_dropped=dropped_tools,
                history_trimmed=dropped_messages,
            )
        working_messages = trimmed
        tried.append("dropping older steps")

    size = measure_request(working_messages, working_tools, provider)
    raise RequestTooLargeError(budget, size, tried or ["a smaller prompt and tool set"])


def _name(tool: dict[str, Any]) -> str:
    from .tool_select import tool_name

    return tool_name(tool)


def refusal_for(provider: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> str:
    """The plain sentence for a request that cannot fit, without sending it."""
    budget = budget_for(provider)
    size = measure_request(messages, tools, provider)
    if budget is None:
        return ""
    return RequestTooLargeError(budget, size).sentence
