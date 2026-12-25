"""The first answer a person gets when they ask what Rover can do.

The room used to send that question to the model, and the model answered from
the prompt's tool inventory: a twenty-line list of internals ("SQLite FTS5 +
embeddings", ``skill_use``) with a privacy sentence it had no way to verify.
The footer under it said the words left the machine. Two claims, one screen,
and the model's was the false one.

So the first answer is built here, from the same facts the room's Systems sheet
shows: the model that really resolved, the voice, the screen, the memory, and
the capability families the doctor's own probe has proved. Four rows are what a
person needs on first contact; every family is still there, one word away
behind "Everything", with each unavailable one naming the command that fixes
it. The privacy sentence is the resolver's own sentence — the same one the
footer follows — never a guess about where the model runs.

Nothing in this module invents a capability: an entry is available only when
the registry holds its tools and the probe raised no objection, exactly as
:mod:`core.self_model` decides it.
"""

from __future__ import annotations

from typing import Any

#: The one line a family gets in the "Everything" list. A capability is
#: described by what a person can ask for, never by the tool that implements it.
FAMILY_BLURBS: dict[str, str] = {
    "files": "read, write, and search files",
    "shell": "run commands in a sandbox",
    "web": "search the web and read pages",
    "memory": "remember facts and reuse skills",
    "missions": "longer jobs and helper agents",
    "browser": "read pages in Rover's own hidden browser",
    "desktop": "see the screen and click or type",
    "voice": "hear you and speak answers",
}

#: What the first answer is called when the person asks. It is the room's own
#: opening line, so the answer begins where the empty room left off.
LEAD = "Ask me anything."


def _clause(text: Any) -> str:
    """A reason read inside our sentence, without its own capital or full stop."""
    value = str(text or "").strip().rstrip(".")
    return value[:1].lower() + value[1:] if value else ""


def _row(label: str, state: str, text: str, fix: str = "") -> dict[str, str]:
    return {"label": label, "state": state, "text": text, "fix": fix.strip()}


def _answer_row(resolved: dict[str, Any], fix: str) -> dict[str, str]:
    kind = str(resolved.get("kind") or "")
    name = str(resolved.get("name") or resolved.get("model") or "a model")
    if kind == "stub":
        return _row(
            "Answer",
            "off",
            "No model yet, so answers come from an offline placeholder.",
            fix,
        )
    if resolved.get("reachable") is False:
        return _row("Answer", "off", f"{name} is set but not answering.", fix)
    if kind == "local":
        where = " on this machine"
    elif kind == "pooled":
        where = " through your pooled gateway"
    elif kind in ("keyless", "freekey"):
        provider = str(resolved.get("provider") or "").strip()
        where = f" from the {provider} free tier" if provider else " from a free tier"
    else:
        where = ""
    return _row("Answer", "on", f"Answering with {name}{where}.")


def _memory_row(memory: dict[str, Any] | None) -> dict[str, str]:
    if not memory:
        return _row("Remember", "unknown", "The gateway did not answer this one.")
    total = memory.get("total")
    total = int(total) if isinstance(total, (int, float)) else 0
    indexed = bool((memory.get("index") or {}).get("available"))
    if not total:
        return _row("Remember", "on", "Nothing remembered yet.")
    if not indexed:
        return _row(
            "Remember",
            "off",
            f"{total} {'thing is' if total == 1 else 'things are'} stored, but recall is not indexed.",
            "rover mem2 reindex",
        )
    return _row("Remember", "on", f"Remembering {total} {'thing' if total == 1 else 'things'}.")


def _computer_row(computer: dict[str, Any] | None) -> dict[str, str]:
    if not computer:
        return _row("This PC", "unknown", "The gateway did not answer this one.")
    if computer.get("halted"):
        return _row(
            "This PC",
            "off",
            "Paused by the emergency stop, so it cannot touch the screen.",
            "rover emergency resume",
        )
    return _row("This PC", "on", "Can see this screen and click.")


def _voice_row(voice: dict[str, Any] | None) -> dict[str, str]:
    if not voice:
        return _row("Voice", "unknown", "The gateway did not answer this one.")
    stt = voice.get("stt") or {}
    tts = voice.get("tts") or {}
    if not stt.get("available"):
        reason = _clause(stt.get("reason") or "local speech-to-text is not installed")
        return _row("Voice", "off", f"Off: {reason}.", str(stt.get("fix") or ""))
    if tts.get("available"):
        return _row("Voice", "on", "Listening, and answers are spoken.")
    return _row("Voice", "on", "Listening, with answers on the screen.")


def rows(
    resolved: dict[str, Any],
    *,
    fix: str = "",
    voice: dict[str, Any] | None = None,
    computer: dict[str, Any] | None = None,
    memory: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """The four capabilities that matter on first contact, in the order asked."""
    return [
        _answer_row(resolved or {}, fix),
        _memory_row(memory),
        _computer_row(computer),
        _voice_row(voice),
    ]


def privacy_sentence(privacy: str, kind: str) -> str:
    """The route's own sentence, as the answer says it.

    ``privacy`` is :func:`core.brain.privacy_line` for the resolved brain, so a
    pooled gateway is named as a pooled gateway and a hosted free tier is named
    as one. A local model gets the fact that nothing was sent; a stub says there
    is nothing answering. An empty string is a real "no sentence available",
    never a licence to claim privacy.
    """
    text = str(privacy or "").strip()
    if text:
        text = text[:1].upper() + text[1:]
        if not text.endswith((".", "!", "?")):
            text += "."
        return text
    if str(kind or "") == "local":
        return "Answers stay on this machine."
    if str(kind or "") == "stub":
        return "No model is answering yet, so nothing is sent."
    return ""


def privacy_tag(kind: str) -> str:
    """The footer's short form for the first answer, matching the room's line."""
    if str(kind or "") == "local":
        return "answers stay on this machine"
    return ""


def capability_list(model: Any | None = None) -> dict[str, Any]:
    """Every capability family, proved available or refused with its one fix.

    ``model`` is a :class:`core.self_model.SelfModel` (or a stand-in with the
    same ``capabilities()`` answer); the default asks the real registry and the
    doctor's probe. No capability is added here, and none is dropped: the
    "Everything" list is the same eight families the prompt carries.
    """
    if model is None:
        from .self_model import SelfModel

        model = SelfModel()
    capabilities = model.capabilities()
    available = [
        {
            "key": entry.get("key"),
            "label": entry.get("label"),
            "blurb": FAMILY_BLURBS.get(str(entry.get("key") or ""), ""),
        }
        for entry in capabilities.get("available") or []
    ]
    unavailable = [
        {
            "key": entry.get("key"),
            "label": entry.get("label"),
            "blurb": FAMILY_BLURBS.get(str(entry.get("key") or ""), ""),
            "reason": entry.get("reason") or "",
            "enable": entry.get("enable") or "",
        }
        for entry in capabilities.get("unavailable") or []
    ]
    return {
        "label": "Everything",
        "registered": int(capabilities.get("registered") or 0),
        "available": available,
        "unavailable": unavailable,
    }


__all__ = [
    "FAMILY_BLURBS",
    "LEAD",
    "capability_list",
    "privacy_sentence",
    "privacy_tag",
    "rows",
]
