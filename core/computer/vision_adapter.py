"""Gateway-routed vision adapter for the computer agent.

The computer stack consumes a ``vision_model(image, prompt) -> dict|str``
callable in three places: ``TargetDetector`` (grounding), ``VideoAnalyzer``
(transition semantics), and ``ScreenVerifier``. The only built-in adapter
was Ollama-specific (``OllamaVisionModel`` via ``tools.vision``), so on a
machine with Ollama stopped every vision path reported "no vision model
configured" even with a vision-capable hosted model pinned.

This adapter routes through the canonical ``ModelGateway.vision_complete``
instead — the same boundary ``tools.vision`` uses — so the pinned ``vision``
role (e.g. ``ovh/Qwen2.5-VL-72B-Instruct``) serves grounding and semantics
alike. It returns the gateway's text reply as a plain string, which both
callers already accept (``_call_vision`` wraps strings into
``{"success": True, "description": ...}``).

Availability is checked lazily at call time against the gateway's dynamic
resolution, never at construction: a cold catalog (no probe yet in this
process) resolves to nothing and the call honestly raises, which the
callers convert into their own "vision model error" — the task then fails
or retries on evidence, never on a fabricated description.
"""

from __future__ import annotations

import base64
from typing import Any

from .recorder import encode_image


class GatewayVisionModel:
    """``vision_model(image, prompt) -> str`` via ``ModelGateway``."""

    def __call__(self, image: Any, prompt: str) -> str:
        data = encode_image(image, quality=80)
        if not data:
            raise ValueError("could not encode frame for vision model")
        from core.models import get_model_gateway

        return get_model_gateway().vision_complete(
            base64.b64encode(data).decode("ascii"), prompt
        )
