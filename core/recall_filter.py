"""A recall hit that is the current turn is not context.

The user's message is written to session history and to the embedding index
before the prompt is assembled, so every recall path can return the very
sentence the model is about to be asked. The prompt then carries it twice: once
as the question, and again under a "memory" or "recent sessions" heading. Asked
"what was the first question I asked you?", the model reads the memory copy as
something said earlier and answers with the current question.

Measured on this machine (HOME-276): with the echo removed from the prompt the
same 6,018-token request answered "17 x 23", and with it present the model quoted
the current question as its first — the window was not the deciding factor.

Two callers share this rule: the harness cascade and the personal-context
snapshot. Keeping it in one place stops the two from drifting apart.
"""

from __future__ import annotations

import re

_WORD = re.compile(r"[^\w\s]", re.UNICODE)

#: A hit shorter than this cannot be an echo of a different sentence by prefix
#: alone; below it we only drop an exact match.
MIN_PREFIX = 8


def normalised(text: str) -> str:
    """Lowercase words only, so punctuation and spacing cannot hide a match."""
    return " ".join(_WORD.sub(" ", str(text or "").lower()).split())


def is_echo(content: str, query: str) -> bool:
    """Is this hit the turn's own words coming back to it?

    Both arguments should already be :func:`normalised`. A hit that equals the
    query, or that is a long enough prefix of it (recall truncates its payload),
    is the turn, not a memory of one.
    """
    if not content or not query:
        return False
    if content == query:
        return True
    shorter, longer = (content, query) if len(content) <= len(query) else (query, content)
    return len(shorter) >= MIN_PREFIX and longer.startswith(shorter)


__all__ = ["is_echo", "normalised"]
