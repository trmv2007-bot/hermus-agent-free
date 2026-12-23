"""Vision content parts must not crash the token counter, and the hosted
vision path (OVH anonymous) must send an image_url part through
chat_completions — previously every non-Ollama provider raised
'vision is not supported' even when the catalog advertised vision.
"""

from __future__ import annotations

import pytest

from core.token_counter import token_counter


def _vision_messages():
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Locate the File menu"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            ],
        }
    ]


def test_count_messages_handles_vision_parts():
    n = token_counter.count_messages(_vision_messages())
    # text part (~5 tokens) + image flat estimate (85) + role overhead (4)
    assert 80 < n < 110, n


def test_count_messages_still_handles_plain_text():
    n = token_counter.count_messages([{"role": "user", "content": "hello world"}])
    assert 0 < n < 20, n


class _FakeResp:
    content = '{"found": true, "x": 65, "y": 85}'

    def __init__(self):
        self.calls = []


def test_generate_image_openai_compat_sends_image_url(monkeypatch):
    from core import llm as llm_mod
    from core import openai_compat

    fake = _FakeResp()

    def fake_chat(**kw):
        fake.calls.append(kw)
        return fake

    monkeypatch.setattr(openai_compat, "chat_completions", fake_chat)
    client = llm_mod.FreeLLM(provider="ovh", model="qwen3-vl-30b-a3b")
    # Keyless free-tier budget: never wait on the real board in a test.
    monkeypatch.setattr(client, "_free_slot", lambda p, m: None)
    resp = client.generate_image("Locate File", "QUJD")
    assert resp.content == fake.content
    assert fake.calls, "chat_completions was not called"
    call = fake.calls[0]
    assert call["provider"] == "ovh" and call["model"] == "qwen3-vl-30b-a3b"
    parts = call["messages"][0]["content"]
    assert parts[0]["type"] == "text" and parts[0]["text"] == "Locate File"
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"


def test_computer_agent_wires_gateway_vision_by_default():
    # Bare ComputerAgent() (the gateway route's construction) must give the
    # detector + analyzer a vision callable, or every vision fallback says
    # "no vision model configured" despite a pinned vision role.
    from core.computer.computer_agent import ComputerAgent
    from core.computer.vision_adapter import GatewayVisionModel

    agent = ComputerAgent()
    assert isinstance(agent.controller.target_detector.vision_model, GatewayVisionModel)
    assert isinstance(agent.analyzer.vision_model, GatewayVisionModel)
    # The verifier's own slot stays empty: _verify prefers the analyzer's
    # evaluate_transition, and the verifier treats a text reply as not matched.
    assert agent.verifier.vision_model is None


def test_gateway_vision_adapter_encodes_and_returns_text(monkeypatch):
    import io

    from PIL import Image

    import core.computer.vision_adapter as va

    captured = {}

    class _FakeGW:
        def vision_complete(self, b64, prompt, **kw):
            captured["b64"] = b64
            captured["prompt"] = prompt
            return "MATCH: YES"

    import core.models as models_mod

    monkeypatch.setattr(models_mod, "get_model_gateway", lambda: _FakeGW())
    img = Image.new("RGB", (8, 8), (255, 0, 0))
    out = va.GatewayVisionModel()(img, "did it match?")
    assert out == "MATCH: YES"
    assert captured["prompt"] == "did it match?"
    # JPEG magic after base64 decode — proves encode_image ran, not raw text.
    import base64

    assert base64.b64decode(captured["b64"])[:2] == b"\xff\xd8"


def test_generate_image_openai_compat_refuses_without_key(monkeypatch):
    from core import llm as llm_mod

    # groq is keyed-only and unset in tests: must raise, never fabricate.
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    client = llm_mod.FreeLLM(provider="groq", model="llama-3.3-70b-versatile")
    with pytest.raises(ValueError, match="vision needs a key"):
        client.generate_image("Locate File", "QUJD")
