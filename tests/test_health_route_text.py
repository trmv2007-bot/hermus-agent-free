"""The health line follows the route the resolver chose, not a fixed script.

The cold retrial (HOME-351) read the room's Systems sheet one line at a time: the
row above said the install was answering through the pooled gateway, and the line
under it said "install Ollama (free, no account) to answer on this machine with
nothing leaving it, or paste a free-tier key for a larger allowance" — on a machine
where Ollama was already serving six models. The Doctor had the same fault in a
sharper form: a *verified* pooled model fell past two route checks and was told to
start Ollama and configure a provider.

One sentence per route answers all three surfaces (the install's ``Faster:`` line,
the room's Systems sheet and the Doctor's hint), because they all call
:func:`core.brain.speed_hint`. These tests pin the sentence for each route, and pin
that only the route with nothing answering carries an install instruction.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

# The real home is never the test's data path (see tests/conftest.py).
os.environ["ROVER_HOME"] = tempfile.mkdtemp(prefix="rover_health_text_home_")
os.environ["ROVER_DATA_DIR"] = tempfile.mkdtemp(prefix="rover_health_text_data_")
os.environ["ROVER_NO_DOTENV"] = "1"

from core import (
    brain,  # noqa: E402
    diagnostics,  # noqa: E402
)

POOLED = "answering through your pooled gateway — your words leave this machine"
LOCAL = "answering on this machine — nothing leaves it"
UNAVAILABLE = (
    "nothing is answering yet — install Ollama (free, no account) and pull "
    f"{brain.SMALLEST_LOCAL_MODEL}, or paste a free-tier key"
)


def test_a_pooled_route_says_pooled_and_where_the_words_go():
    assert brain.speed_hint({"kind": "pooled"}) == POOLED


def test_a_local_route_says_it_answers_here():
    assert brain.speed_hint({"kind": "local"}) == LOCAL


def test_the_route_with_nothing_answering_is_the_only_one_that_says_install():
    for nothing in ({"kind": "stub"}, {}, {"kind": "unknown-rung"}):
        assert brain.speed_hint(nothing) == UNAVAILABLE


def test_only_the_unavailable_sentence_names_an_install():
    """The retrial's complaint, in one assertion: a working route never says install."""
    working = [
        {"kind": "local"},
        {"kind": "pooled"},
        {"kind": "keyless", "provider": "groq"},
        {"kind": "freekey", "provider": "openai"},
    ]
    for resolved in working:
        hint = brain.speed_hint(resolved)
        assert "install Ollama" not in hint, hint
        assert "paste a free-tier key" not in hint, hint
    assert "install Ollama" in UNAVAILABLE


def test_a_hosted_free_tier_is_named_and_still_says_the_words_leave():
    assert (
        brain.speed_hint({"kind": "keyless", "provider": "groq"})
        == "answering from the Groq free tier — your words leave this machine"
    )
    assert brain.speed_hint({"kind": "freekey", "provider": "openai"}).endswith("— your words leave this machine")


def test_the_doctor_hint_is_the_same_sentence_for_a_verified_pooled_install():
    """The exact cell that lied: INSTALLED + VERIFIED on the pooled rung."""
    hint = diagnostics._model_hint({"kind": "pooled"}, diagnostics.INSTALLED_VERIFIED)
    assert hint == f"It is {POOLED}", hint


def test_the_doctor_hint_follows_each_route():
    assert diagnostics._model_hint({"kind": "local"}, diagnostics.INSTALLED_VERIFIED) == f"It is {LOCAL}"
    assert diagnostics._model_hint({"kind": "stub"}, diagnostics.INSTALLED_UNVERIFIED) == UNAVAILABLE
    assert diagnostics._model_hint({"kind": "pooled"}, diagnostics.OPTIONAL_UNAVAILABLE) == UNAVAILABLE
