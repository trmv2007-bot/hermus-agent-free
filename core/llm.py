"""
Free / Universal LLM Abstraction
- Ollama local
- Any OpenAI-compatible API key (Groq, OpenRouter, OpenAI, Together, Gemini, DeepSeek, ...)
- HF legacy text generation
- Mock
+ multi-key round-robin, rate-limit awareness, tool calling
"""

from __future__ import annotations

import json
import os
from collections.abc import Generator

import httpx
import requests

from . import free_tier, ladder, model_catalog
from .aio import get_async_client, run_sync
from .cache import llm_cache, make_llm_key
from .config import config
from .providers import get_provider, parse_model_ref
from .request_budget import RequestTooLargeError, fit_request
from .token_counter import token_counter

# Default per-request HTTP budget for a provider call (seconds).
_DEFAULT_REQUEST_TIMEOUT = 120
# Under full access a turn has no wall-clock deadline, so a slow local model
# reply must not fail on the 120 s socket timeout either. An explicit timeout
# passed to FreeLLM still wins.
_FULL_ACCESS_REQUEST_TIMEOUT = 900


def _default_request_timeout() -> int:
    try:
        if bool(getattr(config, "full_access", False)):
            return _FULL_ACCESS_REQUEST_TIMEOUT
    except Exception:  # noqa: BLE001 - unreadable config keeps the normal default
        pass
    return _DEFAULT_REQUEST_TIMEOUT


class LLMResponse:
    def __init__(self, content: str, tool_calls: list[dict] | None = None, usage: dict | None = None, error: str = ""):
        self.content = content
        self.tool_calls = tool_calls or []
        self.usage = usage or {}
        #: set when no answer came back and ``content`` is the provider's error
        #: text instead. Without this the failure is indistinguishable from an
        #: answer, and a rate-limited turn reads to the person as the model
        #: replying with JSON.
        self.error = error
        #: A sentence the person should see beside this answer: a free tier that
        #: queued the request, or nothing at all.
        self.notice: str = ""
        #: Why the provider stopped: "stop", "tool_calls", "length" (the answer
        #: was cut off at the output limit), "content_filter", ... Empty when the
        #: provider did not say (Ollama native, mock, cached legacy entries).
        self.finish_reason: str = ""
        #: The model that actually produced the words, as returned by the
        #: upstream when it names one (the pooled gateway returns the real
        #: upstream model name, not the alias that was asked for).
        self.model: str = ""
        #: Provider that served the call, when known.
        self.provider: str = ""
        #: True when the call was answered from the in-process response cache.
        self.cache_hit: bool = False

    @property
    def truncated(self) -> bool:
        """True when the provider stopped because the output limit was reached."""
        return str(self.finish_reason or "").lower() == "length"


def _clone_llm_response(resp: LLMResponse) -> LLMResponse:
    """A copy safe to hand to a caller: cache entries must not be mutated."""
    import copy as _copy

    out = _copy.copy(resp)
    out.usage = dict(resp.usage or {})
    out.tool_calls = list(resp.tool_calls or [])
    return out


def _from_compat(resp, provider: str, requested_model: str = "") -> LLMResponse:
    """Build an LLMResponse from a CompatResponse, keeping finish_reason + model."""
    out = LLMResponse(resp.content, getattr(resp, "tool_calls", None), usage=resp.usage)
    returned = str(getattr(resp, "model", "") or "").strip()
    out.model = returned or str(requested_model or "")
    out.provider = str(provider or "")
    out.finish_reason = str(
        getattr(resp, "finish_reason", "") or (getattr(resp, "usage", None) or {}).get("finish_reason") or ""
    )
    return out


class _ModelMissingError(Exception):
    """The local provider is up and does not have the model that was asked for.

    Ollama answers 404 for a model that was never pulled. To a person that is
    the same dead end as an Ollama that is not running — "say something now" —
    so it travels the same fallback path rather than ending the turn.
    """


def _raise_model_missing(response, model: str) -> None:
    """Turn Ollama's 404 for a model into :class:`_ModelMissingError`."""
    if getattr(response, "status_code", 0) != 404:
        return
    raise _ModelMissingError(f"{model} is not pulled on the local model (ollama pull {model})")


def failure_note(provider: str, error: Exception | None) -> str:
    """One line saying why a model call produced no answer."""
    if getattr(error, "is_rate_limit", False):
        return f"{provider} is rate-limiting requests right now"
    if getattr(error, "is_auth_error", False):
        return f"{provider} refused the key"
    status = getattr(error, "status_code", 0)
    return f"{provider} could not answer (HTTP {status})" if status else f"{provider} could not answer"


class FreeLLM:
    """Abstraction for free + any OpenAI-compatible providers."""

    def __init__(
        self,
        model: str = None,
        api_key: str = None,
        base_url: str = None,
        provider: str = None,
        temperature: float | None = None,
        timeout: int | None = None,
        max_tokens: int | None = None,
    ):
        self.model = model or config.model
        self.temperature = temperature
        # Per-instance output budget override; None -> config.max_tokens
        # (ROVER_MAX_TOKENS). 0 or false -> send no max_tokens at all and let the
        # provider pick its own default (which is what used to happen, and some
        # providers cut long answers at a few hundred tokens without saying so).
        self.max_tokens = max_tokens
        # Per-call HTTP budget. A caller that owns a wall clock (a council under
        # its own deadline) lowers this so one stalled member cannot outlive the
        # budget by a full socket timeout.
        self.request_timeout = int(timeout or _default_request_timeout())
        # Allow override of provider/model
        if provider:
            self.provider = provider.lower()
            name = model or get_provider(provider).get("default_model")
            # Only drop a leading segment that *is* this provider. Ollama serves
            # namespaced tags (``SparkLLM/Spark-X2.6-4B:q4_k_m``), and stripping
            # the namespace turned an installed model into a 404 on every call.
            if model and "/" in model and model.split("/", 1)[0].lower() == self.provider:
                name = model.split("/", 1)[1]
            self.model_name = name
        else:
            self.provider, self.model_name = parse_model_ref(self.model)
        self.api_key_override = api_key
        self.base_url_override = base_url
        # Set per-call when tools were requested but the chosen provider cannot
        # accept them (preset ``supports_tools: False``). The agent surfaces
        # this to the user instead of silently going tool-less — the model then
        # answers "I can't do agentic tasks" with no visible reason otherwise.
        self.last_tools_disabled_reason: str | None = None
        #: Set when this call's provider drives tools through the prompt
        #: protocol instead of native ``tool_calls`` (Pollinations Classic).
        self.last_tool_protocol: bool = False
        # Record when the call actually used a different provider than the one
        # requested (e.g. Ollama offline -> Groq/OpenRouter from .env). This
        # makes runtime behavior observable instead of implicit.
        self.last_fallback: dict | None = None
        # Every non-local answer is a fact the person is owed: which endpoint has
        # the words, and — when a free tier made the call wait — the sentence that
        # says why. Both are set here so a caller can show them without guessing.
        self.last_notice: str = ""
        self.last_route: dict | None = None

    def _no_provider_response(self, *, requested_tools, model: str, prompt_tokens: int) -> LLMResponse:
        """Shared sync/async answer when no usable provider/key was found."""
        from .provider_resolver import diagnose

        diag = diagnose(
            require_tools=bool(requested_tools),
            model=f"{self.provider}/{self.model_name}",
        )
        usable = [p["provider"] for p in diag.get("usable_providers", [])]
        configured = [f"{p['provider']} — {p.get('reason') or 'configured'}" for p in diag.get("configured", [])]
        if requested_tools:
            err = (
                "No tool-capable provider is currently usable.\n"
                f"Requested provider: {self.provider}\n"
                f"Detected:\n- " + "\n- ".join(configured or ["none"]) + "\n"
                f"Recommended provider: {diag.get('recommended_provider') or 'none'}\n"
                f"Model: {diag.get('recommended_model') or '<none>'}"
            )
        else:
            err = (
                f"No usable provider for '{self.provider}'."
                + ("\nDetected:\n- " + "\n- ".join(configured) if configured else "")
                + f"\nRecommended provider: {diag.get('recommended_provider') or 'none'}"
            )
            if not usable:
                err += f"\nAdd one: rover multikey add --provider {self.provider} --key YOUR_KEY" + (
                    " --base-url https://..." if self.provider in ("custom", "vllm", "azure") else ""
                )
        usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err), model=f"{self.provider}/{model}")
        return LLMResponse(err, usage=usage)

    def _ollama_down_response(self, *, tools, prompt_tokens: int, messages: list[dict]) -> LLMResponse:
        """Shared sync/async answer when Ollama is down and no fallback exists."""
        try:
            from .provider_resolver import diagnose

            diag = diagnose(
                require_tools=bool(tools),
                model=f"ollama/{self.model_name}",
            )
            configured = [f"{p['provider']} — {p.get('reason') or 'configured'}" for p in diag.get("configured", [])]
            detail = "\n- ".join(configured) if configured else "none"
            mock_content = (
                f"⚠️ Ollama not running at {config.ollama_base_url}. "
                "No usable hosted provider was found"
                + (" for tool calls." if tools else ".")
                + f"\n\nDetected:\n- {detail}"
                + f"\nRecommended provider: {diag.get('recommended_provider') or 'none'}"
                + f"\nRecommended model: {diag.get('recommended_model') or 'none'}"
                + "\nStart Ollama with: ollama serve && ollama pull "
                + f"{self.model_name} — or add any key: "
                + "rover multikey add --provider custom --base-url https://... --key sk-...\n\n"
                # Human words, not "Fallback mock for: …" — but the phrase
                # "no model was reachable" stays stable: the dashboard detects
                # it so a no-model reply is never presented as a real answer.
                + "This reply came from the built-in helper because no model was reachable. "
                + f'Your message was: "{str(messages[-1].get("content", ""))[:100]}"'
            )
        except Exception:
            mock_content = (
                f"⚠️ Ollama not running at {config.ollama_base_url} and no API keys configured. "
                f"Start with: ollama serve && ollama pull {self.model_name} — or add any key: "
                f"rover multikey add --provider custom --base-url https://... --key sk-...\n\n"
                "This reply came from the built-in helper because no model was reachable. "
                f'Your message was: "{str(messages[-1].get("content", ""))[:100]}"'
            )
        usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(mock_content), model="ollama/mock")
        return LLMResponse(mock_content, usage=usage)

    def _parse_model(self, model_str: str) -> tuple:
        return parse_model_ref(model_str)

    def _ollama_num_ctx(self) -> int:
        """The window to ask Ollama for; 0 means "leave the model's default".

        Ollama's OpenAI-compatible endpoint ignores `num_ctx` (measured: the same
        6,018-token request reported `prompt_tokens: 2050` with the field set at
        top level and under `options`), so a prompt that would be truncated can
        only be sent through the native `/api/chat` call.
        """
        try:
            return max(0, int(getattr(config, "ollama_num_ctx", 0) or 0))
        except Exception:
            return 0

    def _ollama_native_available(self) -> bool:
        """Does this endpoint speak Ollama's native API, or only `/v1`?

        A real Ollama answers `/api/version`. A stub or a plain OpenAI-compatible
        proxy in front of a model often does not — those keep the compatible
        call, which is the only one they answer. Only a positive answer is
        cached: a server that was down when first asked gets asked again.
        """
        if getattr(self, "_native_probe_ok", False):
            return True
        try:
            resp = requests.get(f"{config.ollama_base_url.rstrip('/')}/api/version", timeout=3)
            ok = resp.status_code == 200 and isinstance(resp.json(), dict) and "version" in resp.json()
        except Exception:
            ok = False
        if ok:
            self._native_probe_ok = True
        return ok

    def _ollama_room_for_compat(self, prompt_tokens: int = 0) -> bool:
        """Can the OpenAI-compatible call be trusted with this prompt?

        It cannot be told a context window, so it always runs at whatever the
        model was loaded with — 2,048 tokens for the model measured here, while
        the prompt this app builds is ~6,000. So a requested window means the
        native call whenever the endpoint has one; the compatible call is kept
        when no window was asked for, and for endpoints that only speak `/v1`.
        """
        return not self._ollama_num_ctx() or not self._ollama_native_available()

    async def _aollama_room_for_compat(self, prompt_tokens: int = 0) -> bool:
        """Async mirror of :meth:`_ollama_room_for_compat`; the probe runs off the loop."""
        if not self._ollama_num_ctx():
            return True
        return not await run_sync(self._ollama_native_available)

    def _ollama_options(self) -> dict:
        options: dict = {}
        if self.temperature is not None:
            options["temperature"] = self.temperature
        num_ctx = self._ollama_num_ctx()
        if num_ctx:
            options["num_ctx"] = num_ctx
        return options

    def _resolve_bundle(self) -> dict:
        """Resolve api_key + base_url from override or multi_key_manager."""
        if self.api_key_override is not None or self.base_url_override:
            preset = get_provider(self.provider)
            return {
                "key": self.api_key_override if self.api_key_override is not None else "",
                "base_url": self.base_url_override or preset.get("base_url") or "",
                "default_model": self.model_name or preset.get("default_model"),
                "provider": self.provider,
            }
        try:
            from .multi_key import multi_key_manager

            bundle = multi_key_manager.get_key_bundle(self.provider)
            if bundle:
                return bundle
            # Unknown/custom providers with no own key → shared "custom" pool
            from .providers import PROVIDER_PRESETS

            if self.provider not in PROVIDER_PRESETS:
                custom_bundle = multi_key_manager.get_key_bundle("custom")
                if custom_bundle:
                    return custom_bundle
        except Exception:
            pass
        preset = get_provider(self.provider)
        env_name = preset.get("env_key")
        key = os.getenv(env_name) if env_name else None
        if self.provider == "groq":
            key = key or config.groq_api_key
        if self.provider in ("hf", "huggingface"):
            key = key or config.hf_token
        return {
            "key": key or "",
            "base_url": preset.get("base_url") or "",
            "default_model": self.model_name or preset.get("default_model"),
            "provider": self.provider,
        }

    def _fallback_bundle(self, require_tools: bool = False) -> dict | None:
        """First usable API key bundle across providers (custom preferred).

        ``require_tools=True`` skips providers whose presets reject tool
        calls, so a tool-required request lands on a provider that can
        actually accept the tool definitions.
        """
        try:
            from .multi_key import multi_key_manager

            return multi_key_manager.first_available_bundle(
                require_tools=require_tools,
            )
        except Exception:
            return None

    def _tools_for_provider(self, tools: list[dict] | None, provider: str) -> list[dict] | None:
        """Return a tool set accepted by the selected provider.

        The registry can contain more functions than hosted APIs permit.  In
        particular Groq validates ``tools`` at a hard maximum of 128 items.
        Keep the local registry intact, but advertise only the provider's
        supported maximum for each model request.

        When the provider rejects tools outright, record why on the instance
        (``last_tools_disabled_reason``) so callers can tell the user their
        agent is running without tool access on this provider.
        """
        if not tools:
            return None
        preset = get_provider(provider)
        if preset.get("text_tool_protocol"):
            # The prompt carries the tool list and the call shape; the endpoint
            # neither reads ``tools`` nor returns ``tool_calls``. This is a
            # working route, not a disabled one, so no warning is raised.
            self.last_tool_protocol = True
            return None
        if preset.get("supports_tools") is False:
            self.last_tools_disabled_reason = (
                f"provider '{provider}' does not support tool calls "
                f"(preset supports_tools=false) — the model saw zero tools this turn"
            )
            return None
        max_tools = preset.get("max_tools")
        if max_tools:
            return tools[: int(max_tools)]
        return tools

    def _free_slot(self, provider: str, model: str) -> dict | None:
        """Take this request's place in a documented free-tier allowance.

        A keyless tier publishes a ceiling, so a request that would exceed it is
        queued behind the others with one plain sentence instead of being fired
        off and answered with an HTTP 429. ``gave_up`` means the queue is longer
        than a turn should wait, which is the caller's cue to try the next rung.
        """
        slot = free_tier.board.reserve(provider, model)
        if slot is None:
            return None
        waited = free_tier.wait_for_turn(slot).to_dict()
        if waited.get("sentence"):
            self.last_notice = str(waited["sentence"])
        return waited

    def _note_hop(self, from_provider: str, rung, why: str, *, require_tools: bool = False) -> None:
        """Record that this answer came from a rung other than the requested one."""
        if rung.provider == from_provider:
            return
        self.last_fallback = {
            "from_provider": from_provider,
            "to_provider": rung.provider,
            "model": rung.model,
            "source": "keyless" if rung.tier == "keyless" else (rung.source or "stored"),
            "require_tools": bool(require_tools),
            "why": why,
        }

    def _output_limit(self) -> int | None:
        """Output token budget to send as ``max_tokens`` (None = provider default).

        An explicit per-instance value wins; otherwise ``config.max_tokens``
        (env ``ROVER_MAX_TOKENS``). 0 turns the field off entirely.
        """
        value = self.max_tokens if self.max_tokens is not None else getattr(config, "max_tokens", None)
        try:
            limit = int(value or 0)
        except (TypeError, ValueError):
            return None
        return limit if limit > 0 else None

    def _note_route(self, provider: str, model: str) -> None:
        """Record where this answer went, and whether it stayed on this machine."""
        local = model_catalog.tier_of(f"{provider}/{model}") == "local"
        self.last_route = {
            "provider": provider,
            "model": model,
            "tier": model_catalog.tier_of(f"{provider}/{model}"),
            "leaves_machine": not local,
            "notice": self.last_notice,
        }

    def _configured_ref(self, fallback: str = "") -> str:
        """The model this call was built for, in ``provider/model`` form."""
        name = str(self.model_name or "")
        if "/" in name:
            return name
        return f"{self.provider}/{name}" if name else str(fallback or "")

    def _hosted_candidates(self, requested, *, require_tools: bool, chain: bool = True) -> list:
        """The chain this call walks: the requested rung first, then the rest.

        A caller that deliberately pointed at one endpoint (``base_url_override``)
        did not ask for the ladder, so that call gets its one rung and stops. The
        HuggingFace path passes ``chain=False`` too: it has its own readable
        degradation when the legacy SDK is absent, and a keyless answer would
        hide that contract.
        """
        if not chain or self.base_url_override:
            return [requested]
        candidates = ladder.plan(requested, need_tools=require_tools)
        return candidates or [requested]

    def _call_openai_compat(self, messages: list[dict], tools: list[dict] = None, *, chain: bool = True) -> LLMResponse:
        """Universal path for any OpenAI-compatible provider, measured per rung."""
        from .multi_key import multi_key_manager
        from .openai_compat import CompatAPIError, chat_completions

        bundle = self._resolve_bundle()
        api_key = bundle.get("key") or ""
        base_url = bundle.get("base_url") or ""
        model = self.model_name or bundle.get("default_model")
        preset = get_provider(self.provider)
        used_provider = self.provider
        requested_tools = tools
        tools = self._tools_for_provider(requested_tools, used_provider)
        prompt_tokens = token_counter.count_messages(messages) + token_counter.count_tools(tools)

        if not api_key and not preset.get("no_auth") and not self.base_url_override:
            # No key for the requested provider -> discover any configured key
            # from the multikey store OR .env. This intentionally does NOT
            # depend on whether the requested model equals ``config.model``:
            # a tool-required request must recover to a tool-capable provider
            # even when the user explicitly chose another model. A base_url
            # override is left alone (the caller deliberately pointed at a
            # specific endpoint).
            fb = self._fallback_bundle(require_tools=bool(requested_tools))
            if fb:
                used_provider = (fb.get("provider") or self.provider).lower()
                api_key = fb.get("key") or ""
                base_url = fb.get("base_url") or base_url
                fb_model = fb.get("default_model") or ""
                # If we switched providers, a model name from the original
                # provider is unlikely to exist on the fallback endpoint;
                # prefer the fallback bundle's default model.
                if used_provider != self.provider or not model or model in ("default", "", "auto"):
                    model = fb_model or model
                self.last_fallback = {
                    "from_provider": self.provider,
                    "to_provider": used_provider,
                    "model": model,
                    "source": fb.get("source") or "stored",
                    "require_tools": bool(requested_tools),
                }
            if not api_key:
                return self._no_provider_response(requested_tools=requested_tools, model=model, prompt_tokens=prompt_tokens)

        requested = ladder.Rung(used_provider, model, api_key, base_url, str(bundle.get("source") or ""))
        candidates = self._hosted_candidates(requested, require_tools=bool(requested_tools), chain=chain)
        first_provider = candidates[0].provider if candidates else used_provider
        last_err = None
        last_provider, last_model, last_base = used_provider, model, base_url
        last_why = ""
        steps: list[dict] = []

        for rung in candidates:
            verdict = ladder.verdict_for(rung)
            if verdict is not None and verdict.state != ladder.ANSWERED:
                steps.append(ladder.step(verdict.state, rung, verdict.detail))
                continue
            if model_catalog.is_keyless(rung.provider):
                waited = self._free_slot(rung.provider, rung.model)
                if waited and waited.get("gave_up"):
                    trial = ladder.remember_busy(rung, str(waited.get("sentence") or "the free endpoint is busy"))
                    steps.append(ladder.step(trial.state, trial, trial.detail))
                    continue
            hop_tools = self._tools_for_provider(requested_tools, rung.provider)
            try:
                fitted = fit_request(messages, hop_tools, rung.provider)
            except RequestTooLargeError as exc:
                # A request this tier is known to reject is never sent. The
                # rung is skipped without poisoning its health: it is our
                # request that was too big, not the endpoint that is down.
                last_err = exc
                last_provider, last_model, last_base = rung.provider, rung.model, rung.base_url
                last_why = exc.sentence
                steps.append(ladder.step(ladder.DOWN, rung, exc.sentence, 0))
                self._note_hop(self.provider, rung, exc.sentence, require_tools=bool(requested_tools))
                continue
            hop_messages = fitted.messages
            hop_tools = fitted.tools
            cache_key = None
            # Optional cache (skip when tools present — side effects)
            if not hop_tools:
                cache_key = make_llm_key(
                    rung.provider,
                    rung.model,
                    hop_messages,
                    temperature=self.temperature,
                    key_suffix=(rung.key or "nokey")[-6:],
                )
                cached = llm_cache.get(cache_key)
                if cached:
                    self._note_hop(
                        self.provider,
                        rung,
                        last_why or "a cached answer from this rung",
                        require_tools=bool(requested_tools),
                    )
                    self._note_route(rung.provider, rung.model)
                    measured = ladder.remember_answer(rung)
                    steps.append(ladder.step(measured.state, measured, "a cached answer from this rung"))
                    ladder.record_route(measured, steps, configured=self._configured_ref(requested.ref))
                    hit = _clone_llm_response(cached)
                    hit.cache_hit = True
                    return hit
            try:
                extra_kwargs = {}
                if self.temperature is not None:
                    extra_kwargs["temperature"] = self.temperature
                output_limit = self._output_limit()
                if output_limit:
                    extra_kwargs["max_tokens"] = output_limit
                resp = chat_completions(
                    provider=rung.provider,
                    model=rung.model,
                    messages=hop_messages,
                    api_key=rung.key or None,
                    base_url=rung.base_url or None,
                    tools=hop_tools,
                    timeout=self.request_timeout,
                    **extra_kwargs,
                )
            except CompatAPIError as e:
                last_err = e
                last_provider, last_model, last_base = rung.provider, rung.model, rung.base_url
                trial = ladder.remember_error(rung, e)
                last_why = trial.detail or e.message
                steps.append(ladder.step(trial.state, trial, trial.detail, trial.latency_ms))
                if rung.key:
                    try:
                        multi_key_manager.mark_key_failed(rung.provider, rung.key, e.message, rate_limit=e.rate_limit)
                    except Exception:
                        pass
                self._note_hop(self.provider, rung, trial.detail or e.message, require_tools=bool(requested_tools))
                continue
            except Exception as e:  # noqa: BLE001 - a dead rung is a state, not a crash
                last_err = e
                last_provider, last_model, last_base = rung.provider, rung.model, rung.base_url
                trial = ladder.remember_error(rung, e)
                last_why = trial.detail or str(e)
                steps.append(ladder.step(trial.state, trial, trial.detail, trial.latency_ms))
                self._note_hop(self.provider, rung, trial.detail or str(e), require_tools=bool(requested_tools))
                continue

            if model_catalog.is_keyless(rung.provider):
                free_tier.mark_up(rung.provider)
            measured = ladder.remember_answer(rung, int(getattr(resp, "latency_ms", 0) or 0))
            steps.append(ladder.step(measured.state, measured, "", measured.latency_ms))
            ladder.record_last_answer(measured, steps)
            ladder.record_route(measured, steps, configured=self._configured_ref(requested.ref))
            try:
                multi_key_manager.mark_key_success(
                    rung.provider,
                    rung.key,
                    tokens=resp.usage.get("total_tokens", 0),
                    latency_ms=resp.latency_ms,
                    rate_limit=resp.headers or resp.usage.get("rate_limit"),
                )
            except Exception:
                pass
            out = _from_compat(resp, rung.provider, rung.model)
            out.notice = self.last_notice
            self._note_hop(self.provider, rung, last_why, require_tools=bool(requested_tools))
            self._note_route(rung.provider, rung.model)
            if cache_key is not None:
                try:
                    llm_cache.set(cache_key, out)
                except Exception:
                    pass
            return out

        if isinstance(last_err, RequestTooLargeError):
            # The honest answer to "this tier cannot carry the turn": one plain
            # sentence with the number, and no request made.
            usage = token_counter.estimate_cost(
                prompt_tokens, token_counter.count_text(last_err.sentence), model=f"{last_provider}/{last_model}"
            )
            return LLMResponse(last_err.sentence, usage=usage)
        err = f"{first_provider} error (base_url={last_base or 'preset'}): {last_err}"
        usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err), model=f"{last_provider}/{last_model}")
        return LLMResponse(err, usage=usage, error=failure_note(last_provider, last_err))

    def _call_ollama(self, messages: list[dict], tools: list[dict] = None) -> LLMResponse:
        """Ollama — prefer OpenAI-compatible /v1, fallback to native /api/chat."""
        prompt_tokens = token_counter.count_messages(messages) + token_counter.count_tools(tools)
        # Try openai compat first (tool calling better on newer ollama) — but only
        # while it can carry the prompt: compat cannot be told the window, and a
        # truncated history is what makes a turn forget the one before it.
        if self._ollama_room_for_compat(prompt_tokens):
            try:
                from .openai_compat import CompatAPIError, chat_completions

                base = config.ollama_base_url.rstrip("/")
                base_v1 = base if base.endswith("/v1") else base + "/v1"
                try:
                    resp = chat_completions(
                        provider="ollama",
                        model=self.model_name,
                        messages=messages,
                        api_key="ollama",
                        base_url=base_v1,
                        tools=tools,
                        timeout=self.request_timeout,
                    )
                    return _from_compat(resp, "ollama", self.model_name)
                except CompatAPIError:
                    pass
            except Exception:
                pass

        # Native Ollama chat
        cache_key = make_llm_key(
            "ollama", self.model_name, messages, temperature=self.temperature
        )
        cached = llm_cache.get(cache_key)
        if cached and not tools:
            hit = _clone_llm_response(cached)
            hit.usage = token_counter.estimate_cost(
                prompt_tokens, token_counter.count_text(hit.content), model=f"ollama/{self.model_name}"
            )
            hit.cache_hit = True
            return hit

        url = f"{config.ollama_base_url.rstrip('/')}/api/chat"
        payload = {"model": self.model_name, "messages": messages, "stream": False}
        options = self._ollama_options()
        if options:
            payload["options"] = options
        if tools:
            payload["tools"] = tools
        try:
            resp = requests.post(url, json=payload, timeout=self.request_timeout)
            _raise_model_missing(resp, self.model_name)
            resp.raise_for_status()
            data = resp.json()
            content = data.get("message", {}).get("content", "") or data.get("response", "")
            tool_calls = []
            if "message" in data and "tool_calls" in data["message"]:
                for tc in data["message"]["tool_calls"]:
                    args = tc.get("function", {}).get("arguments", {})
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception:
                            args = {}
                    tool_calls.append(
                        {
                            "name": tc.get("function", {}).get("name"),
                            "arguments": args,
                            "id": tc.get("id", ""),
                        }
                    )
            completion_tokens = token_counter.count_text(content)
            usage = token_counter.estimate_cost(prompt_tokens, completion_tokens, model=f"ollama/{self.model_name}")
            response = LLMResponse(content, tool_calls, usage=usage)
            if not tools:
                llm_cache.set(cache_key, response)
            return response
        except (requests.exceptions.ConnectionError, _ModelMissingError) as exc:
            # The local model cannot answer here — Ollama is not running, or it
            # is running without the model that was asked for. Both are the same
            # question to a person ("say something now"), so both fall back to
            # any configured API key (custom URL / groq / openai / …) and chat
            # keeps working. The reason is kept, so the answer can say where it
            # came from instead of pretending the local model replied.
            missing = exc if isinstance(exc, _ModelMissingError) else None
            fb = self._fallback_bundle(require_tools=bool(tools))
            if fb:
                fb_provider = (fb.get("provider") or "custom").lower()
                fb_model = fb.get("default_model") or ""
                ollama_default = get_provider("ollama").get("default_model")
                model = self.model_name
                if not model or model == ollama_default or fb_provider != "ollama":
                    model = fb_model or model
                self.last_fallback = {
                    "from_provider": "ollama",
                    "to_provider": fb_provider,
                    "model": model,
                    "source": fb.get("source") or "stored",
                    "require_tools": bool(tools),
                    "reason": str(missing) if missing else "ollama is not running",
                }
                try:
                    from .multi_key import multi_key_manager
                    from .openai_compat import CompatAPIError, chat_completions

                    fallback_tools = self._tools_for_provider(tools, fb_provider)
                    fb_kwargs = {}
                    if self._output_limit():
                        fb_kwargs["max_tokens"] = self._output_limit()
                    resp = chat_completions(
                        provider=fb_provider,
                        model=model or "default",
                        messages=messages,
                        api_key=fb.get("key") or "",
                        base_url=fb.get("base_url") or "",
                        tools=fallback_tools,
                        timeout=self.request_timeout,
                        **fb_kwargs,
                    )
                    try:
                        multi_key_manager.mark_key_success(
                            fb_provider,
                            fb.get("key") or "",
                            tokens=resp.usage.get("total_tokens", 0),
                            latency_ms=resp.latency_ms,
                        )
                    except Exception:
                        pass
                    return _from_compat(resp, fb_provider, model or "default")
                except Exception as e:
                    fb_err = f"Ollama not running and fallback key failed: {e}"
                    usage = token_counter.estimate_cost(
                        prompt_tokens, token_counter.count_text(fb_err), model=f"{fb_provider}/{model}"
                    )
                    return LLMResponse(fb_err, usage=usage, error=failure_note(fb_provider, e))
            if missing is not None:
                # No hosted key to fall back to: say what would fix this one,
                # which is a pull, not a running Ollama.
                content = f"⚠️ {missing}"
                usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(content), model="ollama/mock")
                return LLMResponse(content, usage=usage, error=failure_note("ollama", None))
            return self._ollama_down_response(tools=tools, prompt_tokens=prompt_tokens, messages=messages)
        except Exception as e:
            err_content = f"Ollama error: {e}"
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err_content), model="ollama/mock")
            return LLMResponse(err_content, usage=usage, error=failure_note("ollama", e))

    def _call_hf_free(self, messages: list[dict], tools: list[dict] = None) -> LLMResponse:
        """HF — try OpenAI-compatible router first, then legacy text_generation."""
        # Prefer router openai path
        compat = self._call_openai_compat(messages, tools=None, chain=False)  # tools often unsupported
        compat_content = (compat.content or "").strip()
        lowered = compat_content.lower()
        # Treat the compat answer as usable only when it clearly is NOT an
        # error/help message emitted by the fallback paths above.
        error_like = (
            not compat_content
            or "no api key" in lowered
            or "hf error" in lowered
            or "huggingface error" in lowered
            or lowered.startswith(("error", "huggingface"))
            or lowered[:40].find("error:") >= 0
        )
        if not error_like:
            return compat

        prompt_tokens = token_counter.count_messages(messages) + token_counter.count_tools(tools)
        current_token: str | None = None
        try:
            from .multi_key import multi_key_manager

            token = self.api_key_override or multi_key_manager.get_key("hf") or config.hf_token or os.getenv("HF_TOKEN")
            # Bind early so the except-path below can always report the key
            # that was attempted (previously `current_token` could be
            # unbound when the client constructor itself raised).
            current_token = token
            from huggingface_hub import InferenceClient

            client = InferenceClient(token=token)
            prompt = "\n".join([f"{m['role']}: {m['content']}" for m in messages])
            response = client.text_generation(
                prompt=prompt,
                model=self.model_name,
                max_new_tokens=512,
                temperature=0.7,
            )
            content = response if isinstance(response, str) else str(response)
            if content.startswith(prompt):
                content = content[len(prompt) :].strip()
            completion_tokens = token_counter.count_text(content)
            try:
                multi_key_manager.mark_key_success("hf", current_token, tokens=completion_tokens)
            except Exception:
                pass
            usage = token_counter.estimate_cost(prompt_tokens, completion_tokens, model=f"hf/{self.model_name}")
            return LLMResponse(content, usage=usage)
        except ImportError:
            err = "huggingface_hub not installed. pip install huggingface_hub or use ollama/"
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err), model="hf/mock")
            return LLMResponse(err, usage=usage)
        except Exception as e:
            try:
                if current_token:
                    from .multi_key import multi_key_manager

                    multi_key_manager.mark_key_failed("hf", current_token, str(e))
            except Exception:
                pass
            # Fall back to compat error message if we had one
            if compat and compat.content:
                return compat
            err = f"HF error: {e} - Try ollama/ for free offline"
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err), model=f"hf/{self.model_name}")
            return LLMResponse(err, usage=usage)

    def _call_mock(self, messages: list[dict], tools: list[dict] = None) -> LLMResponse:
        prompt_tokens = token_counter.count_messages(messages) + token_counter.count_tools(tools)
        last = messages[-1].get("content", "") if messages else ""
        if "search" in last.lower() or "weather" in last.lower():
            content = "I'll search for that."
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(content), model="mock/mock")
            return LLMResponse(
                content,
                tool_calls=[{"name": "web_search", "arguments": {"query": last[:100]}, "id": "call_1"}],
                usage=usage,
            )
        if "write" in last.lower() or "file" in last.lower():
            content = "I'll handle file operation."
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(content), model="mock/mock")
            return LLMResponse(content, usage=usage)
        content = (
            f"[MOCK {self.model_name}] Echo: {last[:200]} - "
            "This is mock free LLM. Install Ollama or add any API key: "
            "rover multikey add --provider groq --key gsk_..."
        )
        usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(content), model="mock/mock")
        return LLMResponse(content, usage=usage)

    def generate_image(self, prompt: str, image_base64: str) -> LLMResponse:
        """Single-image vision completion through the provider adapter.

        The provider owns the HTTP call; the caller never issues a request to a
        model backend. Two wirings: the free-local Ollama path (native
        ``/api/generate``, stream off — a 404 (model not pulled) raises a
        ``ValueError`` that the gateway maps to ``model_unavailable`` rather
        than silently returning text), and the OpenAI-compatible path for
        every hosted provider, which sends the standard ``image_url`` content
        part through ``chat_completions`` so keyless tiers (OVH anonymous) and
        keyed providers resolve their bundle/budget the same way chat does.
        """
        if self.provider != "ollama":
            return self._generate_image_openai_compat(prompt, image_base64)
        base = (self.base_url_override or config.ollama_base_url).rstrip("/")
        if base.endswith("/v1"):
            base = base[: -len("/v1")]
        url = f"{base}/api/generate"
        payload = {
            "model": self.model_name,
            "prompt": prompt,
            "images": [image_base64],
            "stream": False,
        }
        if self.temperature is not None:
            payload["options"] = {"temperature": self.temperature}
        try:
            resp = requests.post(url, json=payload, timeout=self.request_timeout)
        except requests.exceptions.ConnectionError:
            raise requests.exceptions.ConnectionError(
                f"Ollama not running at {base}. Start: ollama serve && ollama pull {self.model_name}"
            ) from None
        if resp.status_code == 404:
            raise ValueError(f"Model {self.model_name} not found. Pull with: ollama pull {self.model_name} (free)")
        resp.raise_for_status()
        data = resp.json()
        content = data.get("response", "")
        return LLMResponse(content)

    def _generate_image_openai_compat(self, prompt: str, image_base64: str) -> LLMResponse:
        """Vision via the OpenAI-compatible chat endpoint (hosted providers).

        Sends one user message with a text part and an ``image_url`` part
        (``data:image/jpeg;base64,...`` — OVH and friends accept jpeg/png;
        the callers encode JPEG). Bundle resolution (key/base_url), the
        keyless free-tier budget, and the compat error taxonomy are shared
        with ``_call_openai_compat`` so a vision call is accounted exactly
        like a chat call. A provider with neither key nor ``no_auth`` preset
        raises ``ValueError`` — the gateway maps it, never fabricates text.
        """
        from .openai_compat import CompatAPIError, chat_completions

        bundle = self._resolve_bundle()
        api_key = bundle.get("key") or ""
        base_url = bundle.get("base_url") or ""
        model = self.model_name or bundle.get("default_model")
        preset = get_provider(self.provider)
        if not api_key and not preset.get("no_auth") and not self.base_url_override:
            raise ValueError(
                f"vision needs a key for provider '{self.provider}' "
                f"(add one: rover multikey add --provider {self.provider} --key YOUR_KEY)"
            )
        if model_catalog.is_keyless(self.provider):
            waited = self._free_slot(self.provider, model)
            if waited and waited.get("gave_up"):
                raise ValueError(
                    "the free vision allowance is busy right now ("
                    + str(waited.get("sentence") or "limit reached")
                    + ") — try again shortly"
                )
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"},
                    },
                ],
            }
        ]
        extra_kwargs: dict[str, Any] = {}
        if self.temperature is not None:
            extra_kwargs["temperature"] = self.temperature
        try:
            resp = chat_completions(
                provider=self.provider,
                model=model,
                messages=messages,
                api_key=api_key or None,
                base_url=base_url or None,
                timeout=self.request_timeout,
                **extra_kwargs,
            )
        except CompatAPIError as exc:
            # Surface the provider's own words (429/402/404...) as a ValueError
            # so the gateway's failure classifier sees the real reason.
            raise ValueError(f"vision request failed ({self.provider}/{model}): {exc.message}") from exc
        self._note_route(self.provider, model)
        return LLMResponse(resp.content or "")

    def chat(self, messages: list[dict], tools: list[dict] = None) -> LLMResponse:
        """Route to provider. Any unknown provider → OpenAI-compatible HTTP."""
        self.last_tools_disabled_reason = None
        self.last_tool_protocol = False
        self.last_fallback = None
        p = self.provider
        if p == "mock":
            return self._call_mock(messages, tools)
        if p == "ollama":
            return self._call_ollama(messages, tools)
        if p in ("hf", "huggingface"):
            # HF gets special dual path
            return self._call_hf_free(messages, tools)
        # Everything else (groq, openai, openrouter, together, gemini, custom, ...)
        return self._call_openai_compat(messages, tools)

    # ------------------------------------------------------------- async API
    async def achat(self, messages: list[dict], tools: list[dict] = None, client=None) -> LLMResponse:
        """Async mirror of :meth:`chat` (httpx, pooled connections).

        ``client`` defaults to the shared :mod:`core.aio` client; pass an
        explicit client (e.g. a ``MockTransport`` one) in tests. The sync
        :meth:`chat` path is untouched — same routing, fallbacks and cache.
        """
        self.last_tools_disabled_reason = None
        self.last_tool_protocol = False
        self.last_fallback = None
        p = self.provider
        if p == "mock":
            return self._call_mock(messages, tools)
        if p == "ollama":
            return await self._acall_ollama(messages, tools, client=client)
        if p in ("hf", "huggingface"):
            return await self._acall_hf_free(messages, tools, client=client)
        return await self._acall_openai_compat(messages, tools, client=client)

    async def _acall_openai_compat(
        self, messages: list[dict], tools: list[dict] = None, client=None, *, chain: bool = True
    ) -> LLMResponse:
        """Async mirror of :meth:`_call_openai_compat` (same chain, same states)."""
        from .multi_key import multi_key_manager
        from .openai_compat import CompatAPIError, achat_completions

        bundle = self._resolve_bundle()
        api_key = bundle.get("key") or ""
        base_url = bundle.get("base_url") or ""
        model = self.model_name or bundle.get("default_model")
        preset = get_provider(self.provider)
        used_provider = self.provider
        requested_tools = tools
        tools = self._tools_for_provider(requested_tools, used_provider)
        prompt_tokens = token_counter.count_messages(messages) + token_counter.count_tools(tools)

        if not api_key and not preset.get("no_auth") and not self.base_url_override:
            fb = self._fallback_bundle(require_tools=bool(requested_tools))
            if fb:
                used_provider = (fb.get("provider") or self.provider).lower()
                api_key = fb.get("key") or ""
                base_url = fb.get("base_url") or base_url
                fb_model = fb.get("default_model") or ""
                if used_provider != self.provider or not model or model in ("default", "", "auto"):
                    model = fb_model or model
                self.last_fallback = {
                    "from_provider": self.provider,
                    "to_provider": used_provider,
                    "model": model,
                    "source": fb.get("source") or "stored",
                    "require_tools": bool(requested_tools),
                }
            if not api_key:
                return self._no_provider_response(requested_tools=requested_tools, model=model, prompt_tokens=prompt_tokens)

        requested = ladder.Rung(used_provider, model, api_key, base_url, str(bundle.get("source") or ""))
        candidates = self._hosted_candidates(requested, require_tools=bool(requested_tools), chain=chain)
        first_provider = candidates[0].provider if candidates else used_provider
        last_err = None
        last_provider, last_model, last_base = used_provider, model, base_url
        last_why = ""
        steps: list[dict] = []

        for rung in candidates:
            verdict = ladder.verdict_for(rung)
            if verdict is not None and verdict.state != ladder.ANSWERED:
                steps.append(ladder.step(verdict.state, rung, verdict.detail))
                continue
            if model_catalog.is_keyless(rung.provider):
                waited = self._free_slot(rung.provider, rung.model)
                if waited and waited.get("gave_up"):
                    trial = ladder.remember_busy(rung, str(waited.get("sentence") or "the free endpoint is busy"))
                    steps.append(ladder.step(trial.state, trial, trial.detail))
                    continue
            hop_tools = self._tools_for_provider(requested_tools, rung.provider)
            try:
                fitted = fit_request(messages, hop_tools, rung.provider)
            except RequestTooLargeError as exc:
                # A request this tier is known to reject is never sent. The
                # rung is skipped without poisoning its health: it is our
                # request that was too big, not the endpoint that is down.
                last_err = exc
                last_provider, last_model, last_base = rung.provider, rung.model, rung.base_url
                last_why = exc.sentence
                steps.append(ladder.step(ladder.DOWN, rung, exc.sentence, 0))
                self._note_hop(self.provider, rung, exc.sentence, require_tools=bool(requested_tools))
                continue
            hop_messages = fitted.messages
            hop_tools = fitted.tools
            cache_key = None
            if not hop_tools:
                cache_key = make_llm_key(
                    rung.provider,
                    rung.model,
                    hop_messages,
                    temperature=self.temperature,
                    key_suffix=(rung.key or "nokey")[-6:],
                )
                cached = llm_cache.get(cache_key)
                if cached:
                    self._note_hop(
                        self.provider,
                        rung,
                        last_why or "a cached answer from this rung",
                        require_tools=bool(requested_tools),
                    )
                    self._note_route(rung.provider, rung.model)
                    measured = ladder.remember_answer(rung)
                    steps.append(ladder.step(measured.state, measured, "a cached answer from this rung"))
                    ladder.record_route(measured, steps, configured=self._configured_ref(requested.ref))
                    hit = _clone_llm_response(cached)
                    hit.cache_hit = True
                    return hit
            try:
                extra_kwargs = {}
                if self.temperature is not None:
                    extra_kwargs["temperature"] = self.temperature
                output_limit = self._output_limit()
                if output_limit:
                    extra_kwargs["max_tokens"] = output_limit
                resp = await achat_completions(
                    rung.provider,
                    rung.model,
                    hop_messages,
                    api_key=rung.key or None,
                    base_url=rung.base_url or None,
                    tools=hop_tools,
                    timeout=self.request_timeout,
                    client=client,
                    **extra_kwargs,
                )
            except CompatAPIError as e:
                last_err = e
                last_provider, last_model, last_base = rung.provider, rung.model, rung.base_url
                trial = ladder.remember_error(rung, e)
                last_why = trial.detail or e.message
                steps.append(ladder.step(trial.state, trial, trial.detail, trial.latency_ms))
                if rung.key:
                    try:
                        multi_key_manager.mark_key_failed(rung.provider, rung.key, e.message, rate_limit=e.rate_limit)
                    except Exception:
                        pass
                self._note_hop(self.provider, rung, trial.detail or e.message, require_tools=bool(requested_tools))
                continue
            except Exception as e:  # noqa: BLE001 - a dead rung is a state, not a crash
                last_err = e
                last_provider, last_model, last_base = rung.provider, rung.model, rung.base_url
                trial = ladder.remember_error(rung, e)
                last_why = trial.detail or str(e)
                steps.append(ladder.step(trial.state, trial, trial.detail, trial.latency_ms))
                self._note_hop(self.provider, rung, trial.detail or str(e), require_tools=bool(requested_tools))
                continue

            if model_catalog.is_keyless(rung.provider):
                free_tier.mark_up(rung.provider)
            measured = ladder.remember_answer(rung, int(getattr(resp, "latency_ms", 0) or 0))
            steps.append(ladder.step(measured.state, measured, "", measured.latency_ms))
            ladder.record_last_answer(measured, steps)
            ladder.record_route(measured, steps, configured=self._configured_ref(requested.ref))
            try:
                multi_key_manager.mark_key_success(
                    rung.provider,
                    rung.key,
                    tokens=resp.usage.get("total_tokens", 0),
                    latency_ms=resp.latency_ms,
                    rate_limit=resp.headers or resp.usage.get("rate_limit"),
                )
            except Exception:
                pass
            out = _from_compat(resp, rung.provider, rung.model)
            out.notice = self.last_notice
            self._note_hop(self.provider, rung, last_why, require_tools=bool(requested_tools))
            self._note_route(rung.provider, rung.model)
            if cache_key is not None:
                try:
                    llm_cache.set(cache_key, out)
                except Exception:
                    pass
            return out

        if isinstance(last_err, RequestTooLargeError):
            # The honest answer to "this tier cannot carry the turn": one plain
            # sentence with the number, and no request made.
            usage = token_counter.estimate_cost(
                prompt_tokens, token_counter.count_text(last_err.sentence), model=f"{last_provider}/{last_model}"
            )
            return LLMResponse(last_err.sentence, usage=usage)
        err = f"{first_provider} error (base_url={last_base or 'preset'}): {last_err}"
        usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err), model=f"{last_provider}/{last_model}")
        return LLMResponse(err, usage=usage, error=failure_note(last_provider, last_err))

    async def _acall_ollama(self, messages: list[dict], tools: list[dict] = None, client=None) -> LLMResponse:
        """Async mirror of :meth:`_call_ollama` (same fallbacks/cache)."""
        prompt_tokens = token_counter.count_messages(messages) + token_counter.count_tools(tools)
        if await self._aollama_room_for_compat(prompt_tokens):
            try:
                from .openai_compat import CompatAPIError, achat_completions

                base = config.ollama_base_url.rstrip("/")
                base_v1 = base if base.endswith("/v1") else base + "/v1"
                try:
                    resp = await achat_completions(
                        "ollama",
                        self.model_name,
                        messages,
                        api_key="ollama",
                        base_url=base_v1,
                        tools=tools,
                        timeout=self.request_timeout,
                        client=client,
                    )
                    return _from_compat(resp, "ollama", self.model_name)
                except CompatAPIError:
                    pass
            except Exception:
                pass
        cache_key = make_llm_key(
            "ollama", self.model_name, messages, temperature=self.temperature
        )
        cached = llm_cache.get(cache_key)
        if cached and not tools:
            hit = _clone_llm_response(cached)
            hit.usage = token_counter.estimate_cost(
                prompt_tokens, token_counter.count_text(hit.content), model=f"ollama/{self.model_name}"
            )
            hit.cache_hit = True
            return hit

        url = f"{config.ollama_base_url.rstrip('/')}/api/chat"
        payload = {"model": self.model_name, "messages": messages, "stream": False}
        options = self._ollama_options()
        if options:
            payload["options"] = options
        if tools:
            payload["tools"] = tools
        http = client or get_async_client()
        try:
            resp = await http.post(url, json=payload, timeout=self.request_timeout)
            _raise_model_missing(resp, self.model_name)
            resp.raise_for_status()
            data = resp.json()
            content = data.get("message", {}).get("content", "") or data.get("response", "")
            tool_calls = []
            if "message" in data and "tool_calls" in data["message"]:
                for tc in data["message"]["tool_calls"]:
                    args = tc.get("function", {}).get("arguments", {})
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception:
                            args = {}
                    tool_calls.append(
                        {
                            "name": tc.get("function", {}).get("name"),
                            "arguments": args,
                            "id": tc.get("id", ""),
                        }
                    )
            completion_tokens = token_counter.count_text(content)
            usage = token_counter.estimate_cost(prompt_tokens, completion_tokens, model=f"ollama/{self.model_name}")
            response = LLMResponse(content, tool_calls, usage=usage)
            if not tools:
                llm_cache.set(cache_key, response)
            return response
        except (httpx.ConnectError, _ModelMissingError) as exc:
            # Same two shapes as the sync path: Ollama is down, or it is up
            # without the model that was asked for.
            missing = exc if isinstance(exc, _ModelMissingError) else None
            fb = self._fallback_bundle(require_tools=bool(tools))
            if fb:
                fb_provider = (fb.get("provider") or "custom").lower()
                fb_model = fb.get("default_model") or ""
                ollama_default = get_provider("ollama").get("default_model")
                model = self.model_name
                if not model or model == ollama_default or fb_provider != "ollama":
                    model = fb_model or model
                self.last_fallback = {
                    "from_provider": "ollama",
                    "to_provider": fb_provider,
                    "model": model,
                    "source": fb.get("source") or "stored",
                    "require_tools": bool(tools),
                    "reason": str(missing) if missing else "ollama is not running",
                }
                try:
                    from .multi_key import multi_key_manager
                    from .openai_compat import CompatAPIError, achat_completions  # noqa: F811

                    fallback_tools = self._tools_for_provider(tools, fb_provider)
                    fb_kwargs = {}
                    if self._output_limit():
                        fb_kwargs["max_tokens"] = self._output_limit()
                    resp = await achat_completions(
                        fb_provider,
                        model or "default",
                        messages,
                        api_key=fb.get("key") or "",
                        base_url=fb.get("base_url") or "",
                        tools=fallback_tools,
                        timeout=self.request_timeout,
                        client=client,
                        **fb_kwargs,
                    )
                    try:
                        multi_key_manager.mark_key_success(
                            fb_provider,
                            fb.get("key") or "",
                            tokens=resp.usage.get("total_tokens", 0),
                            latency_ms=resp.latency_ms,
                        )
                    except Exception:
                        pass
                    return _from_compat(resp, fb_provider, model or "default")
                except Exception as e:
                    fb_err = f"Ollama not running and fallback key failed: {e}"
                    usage = token_counter.estimate_cost(
                        prompt_tokens, token_counter.count_text(fb_err), model=f"{fb_provider}/{model}"
                    )
                    return LLMResponse(fb_err, usage=usage, error=failure_note(fb_provider, e))
            if missing is not None:
                # No hosted key to fall back to: say what would fix this one,
                # which is a pull, not a running Ollama.
                content = f"⚠️ {missing}"
                usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(content), model="ollama/mock")
                return LLMResponse(content, usage=usage, error=failure_note("ollama", None))
            return self._ollama_down_response(tools=tools, prompt_tokens=prompt_tokens, messages=messages)
        except Exception as e:
            err_content = f"Ollama error: {e}"
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err_content), model="ollama/mock")
            return LLMResponse(err_content, usage=usage, error=failure_note("ollama", e))

    async def _acall_hf_free(self, messages: list[dict], tools: list[dict] = None, client=None) -> LLMResponse:
        """Async mirror of :meth:`_call_hf_free` (sync HF SDK runs off-loop)."""
        compat = await self._acall_openai_compat(messages, tools=None, client=client, chain=False)
        compat_content = (compat.content or "").strip()
        lowered = compat_content.lower()
        error_like = (
            not compat_content
            or "no api key" in lowered
            or "hf error" in lowered
            or "huggingface error" in lowered
            or lowered.startswith(("error", "huggingface"))
            or lowered[:40].find("error:") >= 0
        )
        if not error_like:
            return compat

        prompt_tokens = token_counter.count_messages(messages) + token_counter.count_tools(tools)
        current_token: str | None = None
        try:
            from .multi_key import multi_key_manager

            token = self.api_key_override or multi_key_manager.get_key("hf") or config.hf_token or os.getenv("HF_TOKEN")
            current_token = token
            from huggingface_hub import InferenceClient

            sdk = InferenceClient(token=token)
            prompt = "\n".join([f"{m['role']}: {m['content']}" for m in messages])
            response = await run_sync(
                sdk.text_generation,
                prompt=prompt,
                model=self.model_name,
                max_new_tokens=512,
                temperature=0.7,
            )
            content = response if isinstance(response, str) else str(response)
            if content.startswith(prompt):
                content = content[len(prompt) :].strip()
            completion_tokens = token_counter.count_text(content)
            try:
                multi_key_manager.mark_key_success("hf", current_token, tokens=completion_tokens)
            except Exception:
                pass
            usage = token_counter.estimate_cost(prompt_tokens, completion_tokens, model=f"hf/{self.model_name}")
            return LLMResponse(content, usage=usage)
        except ImportError:
            err = "huggingface_hub not installed. pip install huggingface_hub or use ollama/"
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err), model="hf/mock")
            return LLMResponse(err, usage=usage)
        except Exception as e:
            try:
                if current_token:
                    from .multi_key import multi_key_manager

                    multi_key_manager.mark_key_failed("hf", current_token, str(e))
            except Exception:
                pass
            if compat and compat.content:
                return compat
            err = f"HF error: {e} - Try ollama/ for free offline"
            usage = token_counter.estimate_cost(prompt_tokens, token_counter.count_text(err), model="hf/mock")
            return LLMResponse(err, usage=usage)

    # ------------------------------------------------------------- streaming
    def _stream_target(self, require_tools: bool = False) -> dict | None:
        """Resolve (provider, model, base_url, api_key) for a streaming request.

        Returns None when the provider needs a key we do not have — the caller
        then degrades to the non-streaming path (still chunked for subscribers).
        """
        preset = get_provider(self.provider)
        bundle = self._resolve_bundle()
        api_key = bundle.get("key") or ""
        base_url = bundle.get("base_url") or ""
        model = self.model_name or bundle.get("default_model")
        if self.provider == "ollama":
            base = (base_url or config.ollama_base_url).rstrip("/")
            if not base.endswith("/v1"):
                base = base + "/v1"
            return {"provider": "ollama", "model": model, "base_url": base, "api_key": api_key or "ollama"}
        if not api_key and not preset.get("no_auth") and not self.base_url_override:
            fb = self._fallback_bundle(require_tools=require_tools)
            if not fb:
                return None
            fb_provider = (fb.get("provider") or self.provider).lower()
            fb_model = fb.get("default_model") or model
            self.last_fallback = {
                "from_provider": self.provider,
                "to_provider": fb_provider,
                "model": fb_model,
                "source": fb.get("source") or "stored",
                "require_tools": require_tools,
            }
            return {
                "provider": fb_provider,
                "model": fb_model,
                "base_url": fb.get("base_url") or base_url,
                "api_key": fb.get("key") or "",
            }
        return {"provider": self.provider, "model": model, "base_url": base_url, "api_key": api_key}

    def stream_chat(
        self,
        messages: list[dict],
        tools: list[dict] = None,
        on_delta: callable | None = None,
    ) -> LLMResponse:
        """Streaming chat: pushes text deltas to ``on_delta`` and returns the full response.

        Providers that accept SSE (OpenAI-compatible endpoints, Ollama /v1) stream
        natively. Anything else — mock, HF, offline — falls back to a single
        request whose text is emitted in small chunks, so downstream consumers
        (SSE, WebSocket, TUI) keep a uniform incremental contract.
        """
        self.last_tools_disabled_reason = None
        self.last_tool_protocol = False
        self.last_fallback = None
        if self.provider == "mock":
            resp = self._call_mock(messages, tools)
            _emit_chunks(resp.content, on_delta)
            return resp

        if self.provider == "ollama" and self._ollama_num_ctx() and self._ollama_native_available():
            # The compatible streaming endpoint cannot be told the context
            # window, and it is the window that keeps a long turn's history in
            # front of the model. The native call carries it, so the answer is
            # chunked for the subscriber instead of streamed token by token.
            resp = self._call_ollama(messages, tools)
            _emit_chunks(resp.content, on_delta)
            return resp

        target = self._stream_target(require_tools=bool(tools))
        if target and model_catalog.is_keyless(target["provider"]):
            waited = self._free_slot(target["provider"], target["model"])
            if waited and waited.get("gave_up"):
                # The queue is longer than a turn should wait, so this rung is
                # skipped and the one below it answers instead.
                target = None
        stream_fit = None
        if target:
            try:
                stream_tools = self._tools_for_provider(tools, target["provider"])
                stream_fit = fit_request(messages, stream_tools, target["provider"])
            except RequestTooLargeError:
                # Falling through to self.chat() turns this into the same
                # one-sentence refusal the non-streaming path returns.
                target = None
            except Exception:
                stream_fit = None
        if target and stream_fit is not None:
            try:
                from .openai_compat import stream_chat_completions

                stream_kwargs = {}
                if self._output_limit():
                    stream_kwargs["max_tokens"] = self._output_limit()
                resp = stream_chat_completions(
                    provider=target["provider"],
                    model=target["model"],
                    messages=stream_fit.messages,
                    api_key=target.get("api_key"),
                    base_url=target.get("base_url"),
                    tools=stream_fit.tools,
                    temperature=self.temperature if self.temperature is not None else 0.7,
                    timeout=self.request_timeout,
                    on_delta=on_delta,
                    **stream_kwargs,
                )
                if model_catalog.is_keyless(target["provider"]):
                    free_tier.mark_up(target["provider"])
                # A text-protocol provider suppresses token deltas (its reply is
                # mostly tool-call JSON), so the subscriber gets the parsed
                # answer once here instead of nothing at all.
                if get_provider(target["provider"]).get("text_tool_protocol"):
                    _emit_chunks(resp.content, on_delta)
                ladder.record_first_answer(
                    ladder.Rung(
                        target["provider"],
                        target["model"],
                        str(target.get("api_key") or ""),
                        str(target.get("base_url") or ""),
                    ),
                    int(getattr(resp, "latency_ms", 0) or 0),
                )
                out = _from_compat(resp, target["provider"], target["model"])
                out.notice = self.last_notice
                self._note_route(target["provider"], target["model"])
                return out
            except Exception as exc:  # noqa: BLE001 - provider rejected streaming → fall back below
                # A refusal that a retry cannot fix is the same measurement the
                # non-streaming chain makes, so the retry below does not spend a
                # request on a credential or a rung already known to refuse.
                from .openai_compat import CompatAPIError

                if isinstance(exc, CompatAPIError):
                    trial = ladder.classify_error(
                        ladder.Rung(
                            target["provider"],
                            target["model"],
                            str(target.get("api_key") or ""),
                            str(target.get("base_url") or ""),
                        ),
                        exc,
                    )
                    if trial.state in (ladder.REJECTED, ladder.BUSY, ladder.GONE):
                        ladder.remember(trial)

        resp = self.chat(messages, tools)
        _emit_chunks(resp.content, on_delta)
        return resp

    def chat_stream(self, messages: list[dict], tools: list[dict] = None) -> Generator[str, None, None]:
        """Generator view of :meth:`stream_chat` — yields deltas as they arrive."""
        import queue
        import threading

        q: queue.Queue = queue.Queue()

        def pump(piece: str) -> None:
            q.put(piece)

        def worker() -> None:
            try:
                resp = self.stream_chat(messages, tools, on_delta=pump)
                q.put(("__done__", resp))
            except Exception as e:  # pragma: no cover - defensive
                q.put(("__error__", str(e)))

        threading.Thread(target=worker, daemon=True).start()
        while True:
            item = q.get()
            if isinstance(item, tuple) and item[0] == "__done__":
                return
            if isinstance(item, tuple) and item[0] == "__error__":
                yield f"[stream error] {item[1]}"
                return
            yield item


def _emit_chunks(text: str, on_delta: callable | None, size: int = 24) -> None:
    """Emit ``text`` in small pieces for subscribers when the provider cannot stream."""
    if not on_delta or not text:
        return
    for i in range(0, len(text), size):
        on_delta(text[i : i + size])


def list_ollama_models(base_url: str | None = None) -> list[str]:
    """Return the model names visible at the local Ollama node (discovery, not generation).

    Kept in the model subsystem so no call outside it issues a request to a model
    backend — the gateway exposes this via :meth:`~ModelGateway.vision_models`.
    """
    base = (base_url or config.ollama_base_url).rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    resp = requests.get(f"{base}/api/tags", timeout=10)
    resp.raise_for_status()
    data = resp.json()
    return [m.get("name", "") for m in data.get("models", []) if m.get("name")]


free_llm = FreeLLM()
