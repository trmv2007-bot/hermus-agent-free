"""The cheap conversational turn.

A greeting does not need the tool catalogue, the memory cascade, the skill
forge or a 15 KB self-model. Measured on Rishi's pooled endpoint (2026-12-05,
five alternating requests): the full agent prompt reached its first token in
4.05 s at the median, the same question with a 122-character prompt in 1.73 s.
On this machine the prompt is most of the wait a person actually feels.

:func:`is_simple_conversation` is the gate. It is deliberately conservative:
a message that could plausibly need the machine, the web, the person's files,
their calendar or a memory lookup is *not* simple, and takes the normal turn.
A false negative costs nothing but the old latency; a false positive is caught
by :func:`looks_like_tool_request`, which sends the turn back to the full loop
before the person sees a draft.

The fast path never claims work: it sends no tools, has no approval surface,
and only answers text.
"""

from __future__ import annotations

import re
from typing import Any

#: Longer messages are rarely small talk, and the long ones are where the
#: full turn's memory and plan actually pay for themselves.
MAX_CHARS = 240
MAX_WORDS = 45

#: Words that mean "do something", "look at my machine", or "tell me something
#: only a tool can know". Any hit keeps the turn on the full path.
_ACTION = re.compile(
    r"\b("
    r"install|uninstall|download|upload|open|close|launch|run|execute|delete|remove|"
    r"create|write|edit|rename|move|copy|paste|send|email|mail|message|schedule|remind|"
    r"search|browse|google|find|scan|check|fix|repair|clean|backup|restore|update|upgrade|"
    r"restart|start|stop|kill|click|type|screenshot|record|save|print|list|"
    r"look|read|analy[sz]e|summari[sz]e|translate|transcribe|play|pause|set|enable|disable|"
    r"connect|disconnect|automate|build|deploy|commit|push|test|debug|refactor|"
    r"weather|news|forecast|price|stock|score|calendar|inbox|files?|folders?|desktop|"
    r"downloads?|documents?|screen|computer|machine|system|apps?|applications?|processes|"
    r"password|wallet|browser|tab|window|volume|wifi|bluetooth|battery|disk|memory usage|"
    r"games?|steam|epic|installed|programs?|software|librar(?:y|ies)|drives?|storage|hardware|gpu|cpu|ram|pc"
    r")\b",
    re.IGNORECASE,
)

#: Questions that need this conversation's own history.
_MEMORY = re.compile(
    r"\b(remember|forget|earlier|yesterday|last time|we talked|we discussed|"
    r"my name|know me|told you|said before|previous)\b",
    re.IGNORECASE,
)

#: "What can you do" is a question about the product, not small talk: the full
#: prompt is the only place that knows the real answer.
_CAPABILITY = re.compile(r"\b(what can you do|help me|commands?|capabilit|features?|tools?)\b", re.IGNORECASE)

_PATH = re.compile(r"([A-Za-z]:\\|\\\\|~/|\bfile://)")
_URL = re.compile(r"(https?://|www\.)", re.IGNORECASE)
_CODE = re.compile(r"(`|```|\{|\}|</?[a-z]+>)", re.IGNORECASE)

#: What a model says when it wanted a tool and did not have one. The cheap
#: prompt tells it to say so; this catches the case where it answers with the
#: product's own {"tool": ...} shape instead.
_TOOL_JSON = re.compile(r'^\s*\{[^}]*"(tool|name)"\s*:', re.DOTALL)
_NEEDS_ACCESS = re.compile(
    r"\b("
    r"i (can'?t|cannot|can not|don'?t|do not) (?:directly )?(?:have )?(?:direct )?"
    r"(?:access|see|reach|know|browse|read|list|check|view|scan|inspect|open)|"
    r"i (would )?need (?:access|permission|to use|you to)|"
    r"no (direct )?access to|"
    r"i'?m not able to (?:see|access|browse|read|check)|"
    r"i still (can'?t|cannot|don'?t)|"
    r"point me to|paste a list|pass (?:me )?a list|provide a list|"
    r"you(?:'ll| will)? (?:have to|need to) (?:paste|provide|point)"
    r")\b",
    re.IGNORECASE,
)


def fast_turn_allowed() -> bool:
    """Whether this process's turns may take the tool-less conversational road.

    Off when the owner chose full-access (OS agent) mode: every turn then goes
    through the full tool loop so the model can actually look at the machine.
    """
    try:
        from core.config import config
    except Exception:  # noqa: BLE001 - a config we cannot read never widens access
        return False
    return bool(getattr(config, "fast_chat_enabled", True)) and not bool(getattr(config, "full_access", False))


def is_simple_conversation(text: str) -> bool:
    """Whether this message is plain conversation a short prompt can answer."""
    body = str(text or "").strip()
    if not body or len(body) > MAX_CHARS or len(body.split()) > MAX_WORDS:
        return False
    if body.count("\n") > 1:
        return False
    if _URL.search(body) or _PATH.search(body) or _CODE.search(body):
        return False
    if _ACTION.search(body) or _MEMORY.search(body) or _CAPABILITY.search(body):
        return False
    return True


def looks_like_tool_request(answer: str) -> bool:
    """A cheap answer that is really a request for the full turn."""
    body = str(answer or "").strip()
    if not body:
        return True
    if _TOOL_JSON.search(body):
        return True
    if _NEEDS_ACCESS.search(body):
        return True
    return False


def _identity(persona: str = "") -> str:
    """The chosen profile's persona if there is one; FAIRY otherwise."""
    body = " ".join(str(persona or "").split())[:480]
    if body:
        return body
    return "You are FAIRY, the calm companion inside Rover, a local-first desktop companion."


def small_system(name: str = "", persona: str = "") -> str:
    """The whole prompt a conversational turn gets: identity, register, limits."""
    who = "The person you are talking with is " + name.strip() + ". " if str(name or "").strip() else ""
    return (
        _identity(persona)
        + " "
        + who
        + "Answer in the person's own register, briefly - one or two sentences unless they ask for more. "
        "You have no tools and cannot see their machine on this turn: answer from what you know, "
        "and if the answer truly needs something you cannot see, say what you would need instead of guessing."
    )


def recent_turns(trajectory: list[dict[str, Any]], limit: int = 6, max_chars: int = 400) -> list[dict[str, str]]:
    """The last few user/assistant turns, small enough to stay cheap."""
    out: list[dict[str, str]] = []
    for turn in (trajectory or [])[-limit * 2 :]:
        role = str(turn.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        content = str(turn.get("content") or "").strip()
        if not content:
            continue
        out.append({"role": role, "content": content[:max_chars]})
    return out[-limit:]


def build_messages(trajectory: list[dict[str, Any]], text: str, name: str = "", persona: str = "") -> list[dict[str, str]]:
    messages = [{"role": "system", "content": small_system(name, persona)}]
    messages.extend(recent_turns(trajectory))
    messages.append({"role": "user", "content": str(text or "").strip()})
    return messages
