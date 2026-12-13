"""The first answer: four measured facts and the route's own sentence.

The defect this pins was seen in the cold trial: a twenty-line model answer
ended "Everything stays local unless you explicitly use a remote model/API"
while the footer under it said the words left the machine through the pooled
gateway. The card is now built from the same facts Systems reads and the same
privacy sentence the resolver hands the footer, so the two cannot disagree.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

# The real home is never the test's data path (see tests/conftest.py).
os.environ["HERMUS_HOME"] = tempfile.mkdtemp(prefix="hermus_first_look_home_")
os.environ["HERMUS_DATA_DIR"] = tempfile.mkdtemp(prefix="hermus_first_look_data_")
os.environ["HERMUS_NO_DOTENV"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

import gateway.gateway as gw  # noqa: E402
import gateway.routes_onboarding as onboarding_routes  # noqa: E402
from core import brain, first_look  # noqa: E402
from core.self_model import FAMILIES  # noqa: E402

POOLED_PRIVACY = (
    "Your words leave this machine through your pooled gateway \u2014 it forwards to a hosted model, not one on this PC."
)


def _voice(stt=True, tts=True, reason="", fix=""):
    return {
        "stt": {"available": stt, "reason": reason, "fix": fix},
        "tts": {"available": tts},
    }


def _rows(**overrides):
    resolved = overrides.pop("resolved", brain.pooled_brain("pooled-model"))
    return first_look.rows(
        resolved,
        voice=overrides.pop("voice", _voice()),
        computer=overrides.pop("computer", {"halted": False}),
        memory=overrides.pop("memory", {"total": 2, "index": {"available": True}}),
        **overrides,
    )


# ------------------------------------------------------------------ the sentence


def test_the_privacy_sentence_is_the_resolvers_own():
    assert first_look.privacy_sentence(brain.privacy_line("pooled"), "pooled") == POOLED_PRIVACY
    assert first_look.privacy_sentence("", "local") == "Answers stay on this machine."
    assert first_look.privacy_sentence("", "stub") == "No model is answering yet, so nothing is sent."


def test_an_unknown_route_gets_no_privacy_claim():
    """No sentence is better than a sentence that might be false."""
    assert first_look.privacy_sentence("", "keyless") == ""


def test_the_footer_tag_names_the_same_fact():
    assert first_look.privacy_tag("local") == "answers stay on this machine"
    assert first_look.privacy_tag("pooled") == ""


# --------------------------------------------------------------------- the rows


def test_four_rows_and_the_answer_names_the_route_that_resolved():
    rows = _rows()
    assert [row["label"] for row in rows] == ["Answer", "Remember", "This PC", "Voice"]
    assert rows[0]["text"] == "Answering with pooled-model through your pooled gateway."
    assert rows[1]["text"] == "Remembering 2 things."
    assert rows[2]["text"] == "Can see this screen and click."
    assert rows[3]["text"] == "Listening, and answers are spoken."


def test_a_local_model_is_named_as_local_and_a_hosted_one_as_leaving():
    local = _rows(resolved={"kind": "local", "name": "llama3.2:1b", "reachable": True})
    assert local[0]["text"] == "Answering with llama3.2:1b on this machine."
    keyless = _rows(resolved={"kind": "keyless", "provider": "groq", "name": "llama-3.1-8b", "reachable": True})
    assert keyless[0]["text"] == "Answering with llama-3.1-8b from the groq free tier."


def test_a_missing_model_says_so_and_names_the_one_command():
    rows = _rows(
        resolved={"kind": "stub", "name": "stub", "reachable": False},
        fix="install Ollama (free) and download llama3.2:1b",
    )
    assert rows[0]["state"] == "off"
    assert rows[0]["text"] == "No model yet, so answers come from an offline placeholder."
    assert rows[0]["fix"] == "install Ollama (free) and download llama3.2:1b"


def test_a_paused_computer_and_unindexed_memory_name_their_fix():
    rows = _rows(
        computer={"halted": True},
        memory={"total": 3, "index": {"available": False}},
    )
    assert rows[1] == {
        "label": "Remember",
        "state": "off",
        "text": "3 things are stored, but recall is not indexed.",
        "fix": "hermus mem2 reindex",
    }
    assert rows[2] == {
        "label": "This PC",
        "state": "off",
        "text": "Paused by the emergency stop, so it cannot touch the screen.",
        "fix": "hermus emergency resume",
    }


def test_voice_off_is_one_sentence_with_its_fix():
    rows = _rows(voice=_voice(stt=False, reason="no microphone the browser can open.", fix="hermus mic devices --fix"))
    assert rows[3]["state"] == "off"
    assert rows[3]["text"] == "Off: no microphone the browser can open."
    assert rows[3]["fix"] == "hermus mic devices --fix"


# --------------------------------------------------------------- everything else


class _AllFamilies:
    """A stand-in whose answer has every family, all proved working."""

    def capabilities(self):
        return {
            "registered": len(FAMILIES),
            "available": [{"key": f.key, "label": f.label, "tools": list(f.tools)} for f in FAMILIES],
            "unavailable": [],
        }


class _OneMissing:
    def capabilities(self):
        return {
            "registered": 2,
            "available": [{"key": "files", "label": "files", "tools": ["file_read"]}],
            "unavailable": [
                {
                    "key": "browser",
                    "label": "browser automation",
                    "tools": [],
                    "enable": "pip install playwright && playwright install chromium",
                    "reason": "playwright: not installed",
                }
            ],
        }


def test_every_capability_family_is_still_in_the_everything_list():
    data = first_look.capability_list(_AllFamilies())
    assert data["label"] == "Everything"
    assert [entry["key"] for entry in data["available"]] == [family.key for family in FAMILIES]
    assert all(entry["blurb"] for entry in data["available"])
    assert data["registered"] == len(FAMILIES)


def test_an_unavailable_family_carries_its_reason_and_its_one_fix():
    data = first_look.capability_list(_OneMissing())
    assert [entry["key"] for entry in data["available"]] == ["files"]
    missing = data["unavailable"][0]
    assert missing["label"] == "browser automation"
    assert missing["enable"] == "pip install playwright && playwright install chromium"
    assert "not installed" in missing["reason"]


# ------------------------------------------------------------------- the endpoint


def _client() -> TestClient:
    return TestClient(gw.app, base_url="http://testserver")


def _patch_systems(monkeypatch, resolved, privacy, tag):
    monkeypatch.setattr(
        onboarding_routes,
        "state_payload",
        lambda: {"resolved": resolved, "privacy": privacy, "privacy_tag": tag, "fix": ""},
    )

    async def voice():
        return _voice()

    async def computer():
        return {"halted": False}

    async def memory():
        return {"total": 0, "index": {"available": True}}

    monkeypatch.setattr("gateway.routes_voice_live.voice_live_status", voice)
    monkeypatch.setattr("gateway.routes_computer.computer_status", computer)
    monkeypatch.setattr("gateway.realtime.memory_stats", memory)


def test_the_endpoint_and_the_footer_say_the_same_pooled_sentence(monkeypatch):
    _patch_systems(
        monkeypatch,
        {"kind": "pooled", "provider": "pooled", "name": "pooled-model", "model": "pooled/pooled-model"},
        brain.privacy_line("pooled"),
        brain.privacy_tag("pooled"),
    )
    body = _client().get("/api/v1/room/first-look").json()
    assert body["privacy"] == POOLED_PRIVACY
    assert body["privacy_tag"] == "words leave this machine through your pooled gateway"
    assert [row["label"] for row in body["rows"]] == ["Answer", "Remember", "This PC", "Voice"]
    assert body["rows"][0]["text"] == "Answering with pooled-model through your pooled gateway."


def test_the_endpoint_never_says_leave_for_a_local_model(monkeypatch):
    _patch_systems(
        monkeypatch,
        {"kind": "local", "provider": "ollama", "name": "llama3.2:1b", "model": "ollama/llama3.2:1b"},
        "",
        "",
    )
    body = _client().get("/api/v1/room/first-look").json()
    assert body["privacy"] == "Answers stay on this machine."
    assert body["privacy_tag"] == "answers stay on this machine"
    assert body["rows"][0]["text"] == "Answering with llama3.2:1b on this machine."


def test_the_capability_endpoint_is_served_without_a_control_token():
    """The first screen cannot sit behind a token a fresh install does not have."""
    response = _client().get("/api/v1/room/capabilities")
    assert response.status_code == 200
    body = response.json()
    assert body["label"] == "Everything"
    assert isinstance(body["available"], list)
    assert isinstance(body["unavailable"], list)
