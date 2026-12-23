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


# --- pinned model survives a cold catalog -----------------------------------
# Live failure: the gateway's in-process catalog is cold (keyless providers
# only list models from live probes, TTL 45s), so resolve_model("vision")
# returned (None, None) even though a validated vision pin was saved. Every
# task then failed verification with "no dynamically discovered vision-capable
# model is available".


class _Prefs:
    def __init__(self, mapping):
        self._mapping = mapping

    def get(self, role):
        return self._mapping.get(role)


def _empty_catalog(probe=False, refresh=False):
    return {"models": []}


def test_resolve_model_honours_saved_pin_with_empty_catalog(monkeypatch):
    import core.models.model_preferences as prefs_mod
    from core.models.gateway import ModelGateway

    gw = ModelGateway()
    monkeypatch.setattr(gw, "catalog", _empty_catalog)
    monkeypatch.setattr(prefs_mod, "model_preferences", _Prefs({"vision": "ovh/Qwen2.5-VL-72B-Instruct"}))

    assert gw.resolve_model("vision", required=["vision"]) == ("ovh", "Qwen2.5-VL-72B-Instruct")
    # No preference + empty catalog still resolves nothing (never fabricate).
    assert gw.resolve_model("default") == (None, None)
    # Provider filter still respected.
    assert gw.resolve_model("vision", provider="groq") == (None, None)


def test_resolve_model_pin_still_vetoed_by_catalog_row(monkeypatch):
    import core.models.model_preferences as prefs_mod
    from core.models.gateway import ModelGateway

    gw = ModelGateway()
    rows = [
        {
            "ref": "ovh/Qwen2.5-VL-72B-Instruct",
            "provider": "ovh",
            "capabilities": {"vision": "no"},
            "reachable": True,
        }
    ]
    monkeypatch.setattr(gw, "catalog", lambda probe=False, refresh=False: {"models": rows})
    monkeypatch.setattr(prefs_mod, "model_preferences", _Prefs({"vision": "ovh/Qwen2.5-VL-72B-Instruct"}))

    # A live row that says vision is unsupported still vetoes the pin.
    assert gw.resolve_model("vision", required=["vision"]) == (None, None)


# --- verification degrades to pixel evidence on vision error ----------------
# A vision failure (quota / rate limit / cold catalog) is not evidence the
# action failed. _verify must fall back to pixel change: changed -> proceed
# unverified, no change -> fail, and surface the vision error on the record.


def _solid_frame(value: int):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (value, value, value)).save(buf, format="PNG")
    return {"data": buf.getvalue(), "encoding": "png"}


class _ErrorAnalyzer:
    vision_model = object()  # non-None so _verify takes the semantic path

    def __init__(self, response=None):
        self.response = response or {
            "matched": False,
            "confidence": 0.0,
            "detail": "vision model error: quota",
            "error": "vision model error: quota",
        }

    def evaluate_transition(self, before, after, expected):
        return dict(self.response)


def test_verify_vision_error_falls_back_to_pixel_change():
    from core.computer.computer_agent import ComputerAgent

    agent = ComputerAgent(analyzer=_ErrorAnalyzer())
    result = agent._verify(_solid_frame(10), _solid_frame(240), "View menu is open")
    assert result["ok"] is True, result
    assert result["matched"] is False
    assert result["verified"] is False
    assert result["changed"] is True
    assert "quota" in result["vision_error"]


def test_verify_vision_error_no_pixel_change_still_fails():
    from core.computer.computer_agent import ComputerAgent

    agent = ComputerAgent(analyzer=_ErrorAnalyzer())
    frame = _solid_frame(128)
    result = agent._verify(frame, frame, "View menu is open")
    assert result["ok"] is False, result
    assert result["changed"] is False
    assert "quota" in result["vision_error"]


def test_verify_without_vision_error_still_gates_on_match():
    from core.computer.computer_agent import ComputerAgent

    gate = ComputerAgent(analyzer=_ErrorAnalyzer({"matched": False, "confidence": 0.9, "detail": "MATCH: NO"}))
    result = gate._verify(_solid_frame(10), _solid_frame(240), "View menu is open")
    assert result["ok"] is False, result
    assert "vision_error" not in result

    ok = ComputerAgent(analyzer=_ErrorAnalyzer({"matched": True, "confidence": 0.9, "detail": "MATCH: YES"}))
    result = ok._verify(_solid_frame(10), _solid_frame(240), "View menu is open")
    assert result["ok"] is True, result
    assert result["matched"] is True
