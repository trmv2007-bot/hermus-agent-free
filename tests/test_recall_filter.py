"""Recall must not hand the turn back to itself.

HOME-276 measured a hands-free conversation where "what was the first question I
asked you?" was answered with the *current* question. The request carried the
earlier turn (it was in the window), and removing the turn's own words from the
prompt made the same request answer "17 x 23". The cause was recall: the user
message is written to session history and to the embedding index before the
prompt is assembled, so the cheapest recall stage returned the sentence being
asked about under a "memory"/"recent sessions" heading, and the model read that
copy as something said earlier.
"""

from __future__ import annotations

from core.personal_context import PersonalContext
from core.recall_filter import is_echo, normalised

QUESTION = "What was the first question I asked you?"
EARLIER = "My name is Rishi, and what is seventeen times twenty-three?"


# --- the rule ---------------------------------------------------------------


def test_is_echo_matches_the_same_words_however_they_are_punctuated():
    assert is_echo(normalised(QUESTION), normalised(QUESTION))
    assert is_echo(normalised("what was the first question i asked you"), normalised(QUESTION + "?"))
    assert is_echo(normalised("What was the first question I asked you?  "), normalised(QUESTION))


def test_is_echo_ignores_a_genuinely_different_memory():
    assert not is_echo(normalised(EARLIER), normalised(QUESTION))
    assert not is_echo(normalised("17 x 23 = 391"), normalised(QUESTION))
    assert not is_echo("", normalised(QUESTION))
    assert not is_echo(normalised(QUESTION), "")


def test_is_echo_catches_a_truncated_copy_but_not_a_short_prefix():
    # recall truncates stored content to 400 chars, so a long turn comes back cut.
    long_turn = QUESTION + " " + ("and then some detail " * 40)
    assert is_echo(normalised(long_turn[:120]), normalised(long_turn))
    # "hi" and "history of the project" share a prefix but are different turns.
    assert not is_echo(normalised("hi"), normalised("history of the project"))


# --- the harness cascade ----------------------------------------------------


class _FakeMemory:
    def __init__(self, rows, recall_rows=None):
        self.rows = rows
        self.recall_rows = recall_rows or []

    def search_sessions(self, query, limit=5, project=None):
        return list(self.rows)[:limit]

    def recall(self, query, limit=5, project=None):
        return list(self.recall_rows)[:limit]


def test_cascade_recall_drops_the_turn_from_its_own_memory(monkeypatch):
    from core.harness import memory_graph
    from core.memory import memory as memory_singleton

    fake = _FakeMemory(
        [
            {"content": QUESTION, "score": 0.9},
            {"content": EARLIER, "score": 0.8},
            {"content": "17 x 23 = 391", "score": 0.7},
        ]
    )
    monkeypatch.setattr(memory_singleton, "search_sessions", fake.search_sessions)
    monkeypatch.setattr(memory_singleton, "recall", fake.recall)

    out = memory_graph.cascade_recall(QUESTION, limit=4)

    contents = [hit["content"] for hit in out["hits"]]
    assert QUESTION not in contents, "the current turn must not come back as a memory"
    assert EARLIER in contents, "an earlier turn must survive the filter"
    assert QUESTION not in out["summary"]


def test_cascade_recall_keeps_working_when_every_hit_is_the_turn(monkeypatch):
    from core.embeddings import embedding_store
    from core.harness import memory_graph
    from core.memory import memory as memory_singleton

    fake = _FakeMemory([{"content": QUESTION, "score": 1.0}])
    monkeypatch.setattr(memory_singleton, "search_sessions", fake.search_sessions)
    monkeypatch.setattr(memory_singleton, "recall", fake.recall)
    # On a machine where Ollama is up the embedding stage is live; pin it off so
    # this asserts the echo rule rather than whatever the local index holds.
    monkeypatch.setattr(embedding_store, "available", lambda: False)

    out = memory_graph.cascade_recall(QUESTION, limit=4)

    assert out["hits"] == []
    assert out["summary"] == ""
    assert out["count"] == 0


# --- the personal-context snapshot -----------------------------------------


def test_personal_context_snapshot_does_not_quote_the_current_turn(monkeypatch):
    fake = _FakeMemory(
        [
            {"content": QUESTION, "score": 1.0, "session_id": "s1", "role": "user"},
            {"content": EARLIER, "score": 0.6, "session_id": "s1", "role": "user"},
        ],
        recall_rows=[
            {"id": 1, "kind": "session", "content": QUESTION, "score": 1.0},
            {"id": 2, "kind": "lesson", "content": "Rishi's name is Rishi", "score": 0.7},
        ],
    )
    fake.load_user_model = lambda: {}
    context = PersonalContext(memory=fake)

    snap = context.snapshot(query=QUESTION, limit=5)

    assert [row["content"] for row in snap.recent_sessions] == [EARLIER]
    assert [row["content"] for row in snap.relevant_memories] == ["Rishi's name is Rishi"]


def test_personal_context_prompt_block_never_carries_the_question_twice(monkeypatch):
    fake = _FakeMemory([{"content": QUESTION, "score": 1.0, "session_id": "s1", "role": "user"}])
    fake.load_user_model = lambda: {}
    context = PersonalContext(memory=fake)

    block = context.prompt_block(query=QUESTION, limit=5)

    assert QUESTION not in block
