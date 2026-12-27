"""
Universal OpenAI-compatible HTTP client.
Works with: OpenAI, Groq, OpenRouter, Together, Fireworks, DeepSeek, Mistral,
Gemini OpenAI mode, Cerebras, SambaNova, HF router, GitHub Models, Azure,
Ollama /v1, LM Studio, vLLM, and any custom base_url.
"""

from __future__ import annotations

import gzip
import json
import time
import uuid
import zlib
from typing import Any

import requests

from .aio import get_async_client, run_sync
from .errors import RoverError
from .providers import (
    build_auth_headers,
    get_provider,
    resolve_endpoint,
)
from .token_counter import token_counter


def _looks_gzipped(body: bytes) -> bool:
    """A gzip body without a Content-Encoding header.

    The loopback pool forwards a provider's compressed SSE bytes without the
    header, so ``requests`` hands them over undecoded. A 200 whose body starts
    with the gzip magic is unambiguously gzip; the old code parsed it as zero
    events and the room rendered "(No response generated)".
    """
    return body[:2] == b"\x1f\x8b"


def _decode_response_text(resp) -> str:
    """Response text, un-gzipping a body the server failed to label."""
    content_encoding = str((resp.headers or {}).get("Content-Encoding") or "").lower()
    if "gzip" in content_encoding:
        return resp.text  # requests already decoded it
    raw = resp.content or b""
    if _looks_gzipped(raw):
        try:
            return gzip.decompress(raw).decode("utf-8", "replace")
        except (OSError, EOFError, zlib.error):
            return resp.text
    return resp.text


def _iter_stream_lines(resp):
    """SSE lines from a response body, transparently un-gzipping it.

    Yields decoded ``str`` lines without the newline. Works chunk by chunk, so
    tokens still reach the caller while the answer is being written.
    """
    decoder = None
    decided = False
    buf = b""

    for chunk in resp.iter_content(chunk_size=1024):
        if not chunk:
            continue
        if not decided:
            buf += chunk
            if len(buf) < 2:
                continue
            decided = True
            if _looks_gzipped(buf):
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            chunk, buf = buf, b""
        if decoder is not None:
            try:
                chunk = decoder.decompress(chunk)
            except zlib.error as exc:
                raise CompatAPIError(f"gzip stream could not be decoded: {exc}", status_code=0) from exc
        if not chunk:
            continue
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            yield line.decode("utf-8", "replace")
    if decoder is not None:
        tail = decoder.flush()
        if tail:
            buf += tail
    if buf:
        yield buf.decode("utf-8", "replace")


class CompatResponse:
    def __init__(
        self,
        content: str,
        tool_calls: list[dict] | None = None,
        usage: dict | None = None,
        raw: dict | None = None,
        model: str = "",
        latency_ms: int = 0,
        headers: dict | None = None,
        finish_reason: str = "",
    ):
        self.content = content or ""
        self.tool_calls = tool_calls or []
        self.usage = usage or {}
        self.raw = raw or {}
        self.model = model
        self.latency_ms = latency_ms
        self.headers = headers or {}
        #: "stop" | "tool_calls" | "length" (cut off at the output limit) | ...
        self.finish_reason = str(finish_reason or "")


def _provider_tool_calls(tool_calls: list[dict]) -> list[dict]:
    """The internal flat tool-call shape, written the way a provider accepts.

    This repo's loops carry a call as ``{"name", "arguments", "id"}`` (what
    :func:`_parse_tool_calls` returns). OpenAI-compatible providers expect the
    nested ``function`` object, and some of them validate it: Mistral answers a
    flat call with HTTP 422 ``missing body.messages.N.assistant.tool_calls.0
    .function``. Ollama is lenient, so a local-only install never sees it — the
    second round of *every* tool-using turn fails on the strict provider.
    """
    out = []
    # A caller that hands over something that is not a list of calls gets an empty
    # list, which providers reject cleanly; iterating it here would crash the turn
    # inside the client instead.
    for call in tool_calls if isinstance(tool_calls, (list, tuple)) else []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = function.get("name") or call.get("name") or ""
        arguments = function.get("arguments", call.get("arguments", {}))
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments if arguments is not None else {})
        out.append(
            {
                "id": call.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }
        )
    return out


def _normalize_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        # Drop empty assistant tool_calls-only for strict APIs if no content
        entry = {"role": role, "content": content if content is not None else ""}
        # A call goes out nested, whichever shape the loop handed us.
        if m.get("tool_calls"):
            entry["tool_calls"] = _provider_tool_calls(m["tool_calls"])
        if m.get("name"):
            entry["name"] = m["name"]
        if m.get("tool_call_id"):
            entry["tool_call_id"] = m["tool_call_id"]
        out.append(entry)
    return out


def _normalize_tools(tools: list[dict] = None) -> list[dict] | None:
    if not tools:
        return None
    # Already OpenAI style
    return tools


def _decode_argument_objects(raw: Any) -> list[dict]:
    """Parse a tool call's argument JSON, tolerating several glued objects.

    Some small/pooled models emit two calls' arguments back-to-back in one
    string (`{"command": "a"}{"command": "b"}`) or a JSON array of objects
    instead of two separate tool calls. Each object is one call; returns an
    empty list when the text is not valid JSON so callers keep the old `raw`
    fallback for genuinely malformed arguments.
    """
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list) and all(isinstance(item, dict) for item in raw):
        return list(raw)
    text = str(raw or "").strip()
    if not text:
        return [{}]
    decoder = json.JSONDecoder()
    objects: list[dict] = []
    pos = 0
    while pos < len(text):
        while pos < len(text) and text[pos] in " \t\r\n":
            pos += 1
        if pos >= len(text):
            break
        try:
            obj, end = decoder.raw_decode(text, pos)
        except Exception:
            return []
        if isinstance(obj, dict):
            objects.append(obj)
        elif isinstance(obj, list) and all(isinstance(item, dict) for item in obj):
            objects.extend(obj)
        else:
            return []
        pos = end
    return objects


def _parse_tool_calls(msg: dict) -> list[dict]:
    tool_calls = []
    raw_tcs = msg.get("tool_calls") or []
    for tc in raw_tcs:
        fn = tc.get("function") or {}
        args = fn.get("arguments", {})
        parsed_list = _decode_argument_objects(args) if isinstance(args, (str, list, dict)) else []
        if not parsed_list:
            parsed_list = [{"raw": args}]
        base_id = tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"
        for n, parsed in enumerate(parsed_list):
            tool_calls.append(
                {
                    "name": fn.get("name"),
                    "arguments": parsed,
                    "id": base_id if n == 0 else f"{base_id}_{n}",
                }
            )
    return tool_calls


def _extract_rate_headers(headers: dict) -> dict[str, Any]:
    """Parse common rate-limit headers from providers."""
    h = {k.lower(): v for k, v in (headers or {}).items()}

    def pick(*keys):
        for k in keys:
            if k in h:
                return h[k]
        return None

    out = {
        "limit_requests": pick(
            "x-ratelimit-limit-requests",
            "x-ratelimit-limit",
            "ratelimit-limit",
        ),
        "remaining_requests": pick(
            "x-ratelimit-remaining-requests",
            "x-ratelimit-remaining",
            "ratelimit-remaining",
        ),
        "reset_requests": pick(
            "x-ratelimit-reset-requests",
            "x-ratelimit-reset",
            "ratelimit-reset",
        ),
        "limit_tokens": pick(
            "x-ratelimit-limit-tokens",
            "x-ratelimit-limit-tokens-minute",
        ),
        "remaining_tokens": pick(
            "x-ratelimit-remaining-tokens",
            "x-ratelimit-remaining-tokens-minute",
        ),
        "reset_tokens": pick("x-ratelimit-reset-tokens"),
        "retry_after": pick("retry-after"),
    }
    # Coerce numbers
    for k, v in list(out.items()):
        if v is None:
            continue
        try:
            if isinstance(v, str) and v.isdigit():
                out[k] = int(v)
            elif isinstance(v, str):
                try:
                    out[k] = float(v)
                except Exception:
                    pass
        except Exception:
            pass
    return {k: v for k, v in out.items() if v is not None}


def _build_chat_request(
    provider: str,
    model: str,
    messages: list[dict],
    api_key: str = None,
    base_url: str = None,
    tools: list[dict] = None,
    temperature: float = 0.7,
    max_tokens: int = None,
    extra_headers: dict = None,
    extra_body: dict = None,
) -> tuple[dict, str, dict, dict]:
    """Pure request builder shared by the sync and async chat paths."""
    preset = get_provider(provider)
    url = resolve_endpoint(provider, base_url=base_url, path_key="chat_path")
    headers = build_auth_headers(provider, api_key, extra=extra_headers)
    text_protocol = bool(preset.get("text_tool_protocol"))
    if text_protocol:
        from .request_budget import wire_messages

        out_messages = wire_messages(messages, provider)
    else:
        out_messages = _normalize_messages(messages)
    body: dict[str, Any] = {
        "model": model,
        "messages": out_messages,
        "temperature": temperature,
    }
    if max_tokens:
        body["max_tokens"] = max_tokens
    norm_tools = _normalize_tools(tools)
    # A text-protocol provider describes its tools inside the prompt; sending
    # schemas it ignores spends the request budget for nothing.
    if norm_tools and preset.get("supports_tools", True) and not text_protocol:
        body["tools"] = norm_tools
        body["tool_choice"] = "auto"
    if extra_body:
        body.update(extra_body)
    return preset, url, headers, body


def _text_tool_call(name: str, arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments) if arguments.strip() else {}
        except Exception:
            arguments = {"raw": arguments}
    if not isinstance(arguments, dict):
        arguments = {"value": arguments}
    return {"name": name, "arguments": arguments, "id": f"call_{uuid.uuid4().hex[:8]}"}


def _parse_text_tool_calls(content: str) -> tuple[str, list[dict]]:
    """Pull JSON tool calls out of a chat-only provider's prose.

    A provider that ignores ``tools`` can still act if the prompt asks for one
    object per reply. This accepts the first run of consecutive objects that
    look like calls (``tool``/``name`` plus ``arguments``/``args``), leaves any
    prose around them as content, and ignores a JSON object that is an answer
    rather than a call.
    """
    text = str(content or "")
    if not text.strip():
        return text, []
    decoder = json.JSONDecoder()
    calls: list[dict] = []
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        start = text.find("{", pos)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except Exception:
            pos = start + 1
            continue
        if not isinstance(obj, dict):
            pos = start + 1
            continue
        name = obj.get("tool") or obj.get("name")
        arguments = obj.get("arguments", obj.get("args"))
        if not isinstance(name, str) or not name.strip() or arguments is None:
            pos = start + 1
            continue
        calls.append(_text_tool_call(name.strip(), arguments))
        spans.append((start, end))
        pos = end
    if not calls:
        return text, []
    remaining = []
    cursor = 0
    for start, end in spans:
        remaining.append(text[cursor:start])
        cursor = end
    remaining.append(text[cursor:])
    return "".join(remaining).strip(), calls


def _parse_chat_response(
    provider: str,
    model: str,
    messages: list[dict],
    *,
    status_code: int,
    headers: dict,
    text: str,
    data: dict,
    latency_ms: int,
    text_protocol: bool = False,
) -> CompatResponse:
    """Pure response parser shared by the sync and async chat paths."""
    rate = _extract_rate_headers(headers)
    if status_code >= 400:
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            msg = err.get("message") or err.get("code") or str(err)
        else:
            msg = str(err or text)[:800]
        usage = token_counter.estimate_cost(
            token_counter.count_messages(messages),
            0,
            model=f"{provider}/{model}",
        )
        usage["error"] = msg
        usage["status_code"] = status_code
        usage["rate_limit"] = rate
        raise CompatAPIError(
            msg,
            status_code=status_code,
            rate_limit=rate,
            body=data,
            latency_ms=latency_ms,
        )

    # Parse success
    choice = (data.get("choices") or [{}])[0]
    finish_reason = str(choice.get("finish_reason") or "")
    msg = choice.get("message") or {}
    content = msg.get("content") or choice.get("text") or ""
    # Some providers put reasoning separately
    if not content and msg.get("reasoning_content"):
        content = msg.get("reasoning_content")
    tool_calls = _parse_tool_calls(msg)
    if text_protocol and not tool_calls:
        content, tool_calls = _parse_text_tool_calls(content)

    usage_raw = data.get("usage") or {}
    pt = usage_raw.get("prompt_tokens") or usage_raw.get("input_tokens") or token_counter.count_messages(messages)
    ct = usage_raw.get("completion_tokens") or usage_raw.get("output_tokens") or token_counter.count_text(content or "")
    usage = token_counter.estimate_cost(pt, ct, model=f"{provider}/{model}")
    usage["rate_limit"] = rate
    usage["latency_ms"] = latency_ms

    return CompatResponse(
        content=content or "",
        tool_calls=tool_calls,
        usage=usage,
        raw=data,
        model=data.get("model") or model,
        latency_ms=latency_ms,
        headers=rate,
        finish_reason=finish_reason,
    )


def chat_completions(
    provider: str,
    model: str,
    messages: list[dict],
    api_key: str = None,
    base_url: str = None,
    tools: list[dict] = None,
    temperature: float = 0.7,
    max_tokens: int = None,
    timeout: int = 120,
    extra_headers: dict = None,
    extra_body: dict = None,
) -> CompatResponse:
    """
    POST {base}/chat/completions — OpenAI-compatible.
    Also handles Anthropic native if provider=anthropic and path is /messages.
    """
    preset = get_provider(provider)
    start = time.time()

    # Anthropic native path
    if preset.get("native_anthropic") and (not base_url or "anthropic.com" in (base_url or preset.get("base_url") or "")):
        return _anthropic_messages(
            model=model,
            messages=messages,
            api_key=api_key,
            base_url=base_url or preset.get("base_url"),
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens or 2048,
            timeout=timeout,
        )

    _, url, headers, body = _build_chat_request(
        provider,
        model,
        messages,
        api_key,
        base_url,
        tools,
        temperature,
        max_tokens,
        extra_headers,
        extra_body,
    )

    try:
        resp = requests.post(url, headers=headers, json=body, timeout=timeout)
        latency_ms = int((time.time() - start) * 1000)
        text = _decode_response_text(resp)
        try:
            data = resp.json()
        except Exception:
            data = {"raw_text": text[:2000]}
        return _parse_chat_response(
            provider,
            model,
            messages,
            status_code=resp.status_code,
            headers=dict(resp.headers),
            text=text,
            data=data,
            latency_ms=latency_ms,
            text_protocol=bool(preset.get("text_tool_protocol")),
        )
    except CompatAPIError:
        raise
    except requests.exceptions.Timeout as e:
        raise CompatAPIError("Request timeout", status_code=408, latency_ms=int((time.time() - start) * 1000)) from e
    except requests.exceptions.ConnectionError as e:
        raise CompatAPIError(f"Connection error: {e}", status_code=0, latency_ms=int((time.time() - start) * 1000)) from e
    except Exception as e:
        raise CompatAPIError(str(e), status_code=0, latency_ms=int((time.time() - start) * 1000)) from e


async def achat_completions(
    provider: str,
    model: str,
    messages: list[dict],
    api_key: str = None,
    base_url: str = None,
    tools: list[dict] = None,
    temperature: float = 0.7,
    max_tokens: int = None,
    timeout: int = 120,
    extra_headers: dict = None,
    extra_body: dict = None,
    client=None,
) -> CompatResponse:
    """Async mirror of :func:`chat_completions` (httpx, pooled connections).

    ``client`` defaults to the shared :mod:`core.aio` client; tests inject a
    ``MockTransport`` client. The Anthropic native path stays sync (thin
    adapter) and runs in a worker thread.
    """
    import httpx

    preset = get_provider(provider)
    start = time.time()

    # Anthropic native path (sync adapter — honest thread hop)
    if preset.get("native_anthropic") and (not base_url or "anthropic.com" in (base_url or preset.get("base_url") or "")):
        return await run_sync(
            _anthropic_messages,
            model=model,
            messages=messages,
            api_key=api_key,
            base_url=base_url or preset.get("base_url"),
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens or 2048,
            timeout=timeout,
        )

    _, url, headers, body = _build_chat_request(
        provider,
        model,
        messages,
        api_key,
        base_url,
        tools,
        temperature,
        max_tokens,
        extra_headers,
        extra_body,
    )

    http = client or get_async_client()
    try:
        resp = await http.post(url, headers=headers, json=body, timeout=timeout)
        latency_ms = int((time.time() - start) * 1000)
        text = resp.text
        raw = getattr(resp, "content", b"") or b""
        if "gzip" not in str((resp.headers or {}).get("Content-Encoding") or "").lower() and _looks_gzipped(raw):
            try:
                text = gzip.decompress(raw).decode("utf-8", "replace")
            except (OSError, EOFError, zlib.error):
                pass
        try:
            data = json.loads(text)
        except Exception:
            data = {"raw_text": text[:2000]}
        return _parse_chat_response(
            provider,
            model,
            messages,
            status_code=resp.status_code,
            headers=dict(resp.headers),
            text=text,
            data=data,
            latency_ms=latency_ms,
            text_protocol=bool(preset.get("text_tool_protocol")),
        )
    except CompatAPIError:
        raise
    except httpx.TimeoutException as e:
        raise CompatAPIError("Request timeout", status_code=408, latency_ms=int((time.time() - start) * 1000)) from e
    except httpx.ConnectError as e:
        raise CompatAPIError(f"Connection error: {e}", status_code=0, latency_ms=int((time.time() - start) * 1000)) from e
    except httpx.HTTPError as e:
        raise CompatAPIError(str(e), status_code=0, latency_ms=int((time.time() - start) * 1000)) from e
    except Exception as e:
        raise CompatAPIError(str(e), status_code=0, latency_ms=int((time.time() - start) * 1000)) from e


def stream_chat_completions(
    provider: str,
    model: str,
    messages: list[dict],
    api_key: str = None,
    base_url: str = None,
    tools: list[dict] = None,
    temperature: float = 0.7,
    max_tokens: int = None,
    timeout: int = 120,
    extra_headers: dict = None,
    on_delta: callable | None = None,
) -> CompatResponse:
    """Streaming (SSE) variant of :func:`chat_completions`.

    Yields text deltas to ``on_delta(str)`` while accumulating the full message,
    so a ReAct loop can stream tokens *and* still receive complete tool calls.
    Returns the same ``CompatResponse`` shape as the non-streaming path, so
    callers can treat both identically. Raises ``CompatAPIError`` on any failure
    (including "provider does not support streaming"), which callers can use to
    fall back to the plain request.
    """
    preset = get_provider(provider)
    if preset.get("native_anthropic"):
        raise CompatAPIError("anthropic native path does not support streaming here", status_code=0)

    url = resolve_endpoint(provider, base_url=base_url, path_key="chat_path")
    headers = build_auth_headers(provider, api_key, extra=extra_headers)
    headers["Accept"] = "text/event-stream"
    text_protocol = bool(preset.get("text_tool_protocol"))
    if text_protocol:
        from .request_budget import wire_messages

        out_messages = wire_messages(messages, provider)
    else:
        out_messages = _normalize_messages(messages)
    body: dict[str, Any] = {
        "model": model,
        "messages": out_messages,
        "temperature": temperature,
        "stream": True,
        # Ask for a final usage chunk (OpenAI >= 1.1, Groq, OpenRouter, Ollama /v1).
        "stream_options": {"include_usage": True},
    }
    if max_tokens:
        body["max_tokens"] = max_tokens
    norm_tools = _normalize_tools(tools)
    if norm_tools and preset.get("supports_tools", True) and not text_protocol:
        body["tools"] = norm_tools
        body["tool_choice"] = "auto"

    content_parts: list[str] = []
    pending_calls: dict[int, dict[str, Any]] = {}
    usage_raw: dict[str, Any] = {}
    finish_reason = ""
    stream_model = ""
    started = time.time()
    try:
        with requests.post(url, headers=headers, json=body, timeout=timeout, stream=True) as resp:
            if resp.status_code >= 400:
                rate = _extract_rate_headers(dict(resp.headers))
                raise CompatAPIError(
                    f"streaming HTTP {resp.status_code}: {resp.text[:400]}",
                    status_code=resp.status_code,
                    rate_limit=rate,
                )
            for raw_line in _iter_stream_lines(resp):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if line.startswith(":"):  # SSE comment / keep-alive
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line in ("[DONE]", ""):
                    if line == "[DONE]":
                        break
                    continue
                try:
                    chunk = json.loads(line)
                except Exception:
                    continue
                if isinstance(chunk.get("usage"), dict):
                    usage_raw = chunk["usage"]
                if chunk.get("model"):
                    stream_model = str(chunk.get("model") or "")
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0] or {}
                finish_reason = choice.get("finish_reason") or finish_reason
                delta = choice.get("delta") or choice.get("message") or {}
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    content_parts.append(piece)
                    # A text-protocol reply is mostly tool-call JSON; streaming
                    # it would put machine syntax in front of the person. The
                    # complete reply is returned below instead.
                    if on_delta and not text_protocol:
                        try:
                            on_delta(piece)
                        except Exception:
                            pass  # a broken subscriber must not kill the model call
                elif isinstance(piece, list):  # content-part arrays (some gateways)
                    for part in piece:
                        if isinstance(part, dict) and part.get("text"):
                            content_parts.append(part["text"])
                            if on_delta and not text_protocol:
                                try:
                                    on_delta(part["text"])
                                except Exception:
                                    pass
                if delta.get("reasoning_content"):
                    # expose chain-of-thought as deltas too (some providers)
                    pass
                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index") or 0)
                    slot = pending_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] = fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        slot["arguments"] += fn["arguments"]

        tool_calls: list[dict] = []
        for idx in sorted(pending_calls):
            slot = pending_calls[idx]
            if not slot.get("name"):
                continue
            args = slot.get("arguments") or "{}"
            parsed_list = _decode_argument_objects(args) or [{"raw": args}]
            base_id = slot.get("id") or f"call_{uuid.uuid4().hex[:8]}"
            for n, parsed in enumerate(parsed_list):
                tool_calls.append(
                    {
                        "name": slot["name"],
                        "arguments": parsed,
                        "id": base_id if n == 0 else f"{base_id}_{n}",
                    }
                )
        content = "".join(content_parts)
        if text_protocol and not tool_calls:
            content, tool_calls = _parse_text_tool_calls(content)
        latency_ms = int((time.time() - started) * 1000)
        pt = usage_raw.get("prompt_tokens") or usage_raw.get("input_tokens") or token_counter.count_messages(messages)
        ct = usage_raw.get("completion_tokens") or usage_raw.get("output_tokens") or token_counter.count_text(content)
        usage = token_counter.estimate_cost(pt, ct, model=f"{provider}/{model}")
        usage["latency_ms"] = latency_ms
        usage["streamed"] = True
        usage["finish_reason"] = finish_reason
        return CompatResponse(
            content=content,
            tool_calls=tool_calls,
            usage=usage,
            raw={"stream": True, "finish_reason": finish_reason},
            model=stream_model or model,
            latency_ms=latency_ms,
            finish_reason=finish_reason,
        )
    except CompatAPIError:
        raise
    except requests.exceptions.Timeout as e:
        raise CompatAPIError("Stream timeout", status_code=408, latency_ms=int((time.time() - started) * 1000)) from e
    except requests.exceptions.ConnectionError as e:
        raise CompatAPIError(f"Connection error: {e}", status_code=0, latency_ms=int((time.time() - started) * 1000)) from e
    except Exception as e:
        raise CompatAPIError(str(e), status_code=0, latency_ms=int((time.time() - started) * 1000)) from e


class CompatAPIError(RoverError):
    """An OpenAI-compatible provider call failed.

    Re-based onto :class:`RoverError`. ``status_code`` is the *upstream*
    provider status (0 when no HTTP response was received); the gateway
    envelope uses :attr:`status`, which falls back to 502 in that case.
    """

    code = "provider_error"
    status = 502

    def __init__(
        self,
        message: str,
        status_code: int = 0,
        rate_limit: dict = None,
        body: Any = None,
        latency_ms: int = 0,
    ):
        self.status_code = status_code
        self.rate_limit = rate_limit or {}
        self.body = body
        self.latency_ms = latency_ms
        gateway_status = status_code if 100 <= status_code <= 599 else 502
        super().__init__(
            message,
            code="provider_rate_limited" if status_code == 429 else "provider_error",
            status=gateway_status,
            retryable=status_code in (408, 429, 502, 503, 504) or status_code == 0,
            details={"provider_status": status_code, "latency_ms": latency_ms} if status_code or latency_ms else None,
        )

    @property
    def is_rate_limit(self) -> bool:
        if self.status_code == 429:
            return True
        msg = (self.message or "").lower()
        return "rate limit" in msg or "too many requests" in msg or "quota" in msg

    @property
    def is_auth_error(self) -> bool:
        if self.status_code in (401, 403):
            return True
        msg = (self.message or "").lower()
        return "invalid api key" in msg or "unauthorized" in msg or "authentication" in msg


# NVIDIA's /models catalog also contains downloadable-only and non-chat NIMs.
# These are the hosted chat models marked "Free Endpoint" in the NVIDIA API
# Catalog. Keep this allowlist deliberately strict: an unknown/new model is not
# exposed until it is confirmed as a free hosted endpoint.
# Catalog: https://build.nvidia.com/models?filters=free_api
NVIDIA_FREE_CHAT_MODELS = frozenset(
    {
        "deepseek-ai/deepseek-v4-flash",
        "deepseek-ai/deepseek-v4-pro",
        "meta/llama-3.1-70b-instruct",
        "meta/llama-3.2-11b-vision-instruct",
        "meta/llama-3.2-1b-instruct",
        "meta/llama-3.2-3b-instruct",
        "meta/llama-guard-4-12b",
        "minimaxai/minimax-m2.7",
        "mistralai/mistral-large-2-instruct",
        "moonshotai/kimi-k2.6",
        "nvidia/llama-3.1-nemotron-ultra-253b-v1",
        "nvidia/llama-3.3-nemotron-super-49b-v1.5",
        "qwen/qwen3.5-122b-a10b",
        "qwen/qwen3.5-397b-a17b",
        "stepfun-ai/step-3.5-flash",
        "z-ai/glm-5.1",
    }
)


def _is_nvidia_catalog(provider: str, base_url: str = None) -> bool:
    return (provider or "").lower() == "nvidia" or "integrate.api.nvidia.com" in (base_url or "").lower()


def _filter_nvidia_free_chat_models(models: list[dict]) -> list[dict]:
    """Keep only NVIDIA API Catalog models with hosted free chat endpoints."""
    return [m for m in models if (m.get("id") or "").lower() in NVIDIA_FREE_CHAT_MODELS]


def list_models(
    provider: str,
    api_key: str = None,
    base_url: str = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """GET {base}/models — discover what this key can run."""
    preset = get_provider(provider)
    start = time.time()

    # Ollama native tags fallback if openai path fails
    try:
        url = resolve_endpoint(provider, base_url=base_url, path_key="models_path")
    except ValueError as e:
        return {"success": False, "error": str(e), "models": []}

    headers = build_auth_headers(provider, api_key)
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        latency_ms = int((time.time() - start) * 1000)
        rate = _extract_rate_headers(dict(resp.headers))
        try:
            data = resp.json()
        except Exception:
            data = {}

        if resp.status_code >= 400:
            # Ollama native fallback
            if provider == "ollama":
                return _ollama_native_tags(base_url, latency_ms)
            return {
                "success": False,
                "status_code": resp.status_code,
                "error": str(data.get("error") or resp.text)[:500],
                "models": [],
                "rate_limit": rate,
                "latency_ms": latency_ms,
            }

        models = _normalize_models_list(data, provider)
        nvidia_free_only = _is_nvidia_catalog(provider, base_url or preset.get("base_url"))
        catalog_count = len(models)
        if nvidia_free_only:
            models = _filter_nvidia_free_chat_models(models)
        return {
            "success": True,
            "provider": provider,
            "base_url": (base_url or preset.get("base_url")),
            "models": models,
            "count": len(models),
            "catalog_count": catalog_count,
            "filter": "nvidia_free_chat_endpoints" if nvidia_free_only else None,
            "rate_limit": rate,
            "latency_ms": latency_ms,
            "default_model": preset.get("default_model"),
        }
    except Exception as e:
        if provider == "ollama":
            return _ollama_native_tags(base_url, int((time.time() - start) * 1000))
        return {"success": False, "error": str(e), "models": []}


def _normalize_models_list(data: Any, provider: str) -> list[dict]:
    items = []
    if isinstance(data, dict):
        raw = data.get("data") or data.get("models") or data.get("items") or []
    elif isinstance(data, list):
        raw = data
    else:
        raw = []

    for m in raw:
        if isinstance(m, str):
            items.append({"id": m, "owned_by": "", "provider": provider})
            continue
        if not isinstance(m, dict):
            continue
        mid = m.get("id") or m.get("name") or m.get("model") or ""
        if not mid:
            continue
        items.append(
            {
                "id": mid,
                "owned_by": m.get("owned_by") or m.get("organization") or "",
                "created": m.get("created"),
                "context_length": m.get("context_length")
                or m.get("context_window")
                or (m.get("top_provider") or {}).get("context_length"),
                "pricing": m.get("pricing"),
                "provider": provider,
                "raw_keys": list(m.keys())[:12],
            }
        )

    # Sort chat-likely first
    def score(x):
        i = (x.get("id") or "").lower()
        if any(k in i for k in ("embed", "whisper", "tts", "moderation", "dall-e", "tts")):
            return 2
        return 0

    items.sort(key=lambda x: (score(x), x.get("id") or ""))
    return items


def _ollama_native_tags(base_url: str = None, latency_ms: int = 0) -> dict:
    root = (base_url or "http://localhost:11434").replace("/v1", "").rstrip("/")
    try:
        resp = requests.get(f"{root}/api/tags", timeout=10)
        data = resp.json()
        models = []
        for m in data.get("models") or []:
            models.append(
                {
                    "id": m.get("name") or m.get("model"),
                    "owned_by": "ollama",
                    "size": m.get("size"),
                    "provider": "ollama",
                }
            )
        return {
            "success": True,
            "provider": "ollama",
            "models": models,
            "count": len(models),
            "latency_ms": latency_ms,
            "source": "ollama_native_tags",
        }
    except Exception as e:
        return {"success": False, "error": str(e), "models": [], "provider": "ollama"}


def _anthropic_messages(
    model: str,
    messages: list[dict],
    api_key: str,
    base_url: str,
    tools: list[dict] = None,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    timeout: int = 120,
) -> CompatResponse:
    """Minimal Anthropic Messages API support."""
    start = time.time()
    url = (base_url or "https://api.anthropic.com/v1").rstrip("/") + "/messages"
    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key or "",
        "anthropic-version": "2023-06-01",
    }
    system = ""
    conv = []
    for m in messages:
        if m.get("role") == "system":
            system += (m.get("content") or "") + "\n"
        else:
            role = m.get("role") if m.get("role") in ("user", "assistant") else "user"
            conv.append({"role": role, "content": m.get("content") or ""})
    body = {
        "model": model,
        "messages": conv or [{"role": "user", "content": "hi"}],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if system.strip():
        body["system"] = system.strip()
    resp = requests.post(url, headers=headers, json=body, timeout=timeout)
    latency_ms = int((time.time() - start) * 1000)
    rate = _extract_rate_headers(dict(resp.headers))
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code >= 400:
        err = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("error") or resp.text
        raise CompatAPIError(str(err)[:800], status_code=resp.status_code, rate_limit=rate, body=data, latency_ms=latency_ms)
    content_blocks = data.get("content") or []
    texts = []
    for b in content_blocks:
        if isinstance(b, dict) and b.get("type") == "text":
            texts.append(b.get("text") or "")
    content = "\n".join(texts)
    usage_raw = data.get("usage") or {}
    pt = usage_raw.get("input_tokens") or 0
    ct = usage_raw.get("output_tokens") or 0
    usage = token_counter.estimate_cost(pt, ct, model=f"anthropic/{model}")
    usage["rate_limit"] = rate
    usage["latency_ms"] = latency_ms
    return CompatResponse(content=content, usage=usage, raw=data, model=model, latency_ms=latency_ms, headers=rate)


def _is_model_error(msg: str, status_code: int) -> bool:
    """Detect model-not-found / deprecated model errors."""
    if status_code == 404:
        return True
    m = (msg or "").lower()
    return any(
        phrase in m
        for phrase in (
            "model not found",
            "model does not exist",
            "model has been deprecated",
            "deprecated",
            "invalid model",
            "unknown model",
            "no such model",
            "not support this model",
        )
    )


def _rank_chat_models(model_ids: list[str]) -> list[str]:
    """Rank discovered IDs by likelihood of supporting chat completions.

    Some catalogs (notably NVIDIA NIM) mix chat, embedding, reranking,
    vision, speech, and image models.  Trying the first catalog entries can
    therefore report a healthy key as ``model_not_found`` even when usable
    chat models are present later in the list.
    """
    excluded = (
        "embed",
        "embedding",
        "bge",
        "rerank",
        "retriev",
        "whisper",
        "tts",
        "speech",
        "moderation",
        "dall",
        "diffusion",
        "stable-diffusion",
        "image",
        "clip",
        "fuyu",
        "ocr",
    )
    chat_markers = (
        "instruct",
        "chat",
        "llama",
        "qwen",
        "mistral",
        "mixtral",
        "gemma",
        "deepseek",
        "nemotron",
        "command-r",
        "jamba",
    )
    preferred_families = (
        "nemotron",
        "llama-3",
        "llama3",
        "qwen2",
        "qwen3",
        "mistral",
        "mixtral",
        "deepseek",
        "gemma",
    )

    ranked = []
    for index, model_id in enumerate(model_ids):
        low = model_id.lower()
        if any(marker in low for marker in excluded):
            continue
        score = 0
        if any(marker in low for marker in chat_markers):
            score += 10
        if any(marker in low for marker in preferred_families):
            score += 5
        if "instruct" in low or "chat" in low:
            score += 3
        ranked.append((-score, index, model_id))
    ranked.sort()
    return [model_id for _, _, model_id in ranked]


def health_ping(
    provider: str,
    api_key: str = None,
    base_url: str = None,
    model: str = None,
    timeout: int = 25,
) -> dict[str, Any]:
    """
    Lightweight health check:
    1) list models if possible
    2) tiny chat completion (with fallback to other discovered models)
    Returns health, latency, rate limits, usable models sample.
    """
    preset = get_provider(provider)
    original_model = model or preset.get("default_model") or "gpt-3.5-turbo"
    model = original_model
    result: dict[str, Any] = {
        "provider": provider,
        "base_url": base_url or preset.get("base_url"),
        "model_tested": model,
        "success": False,
        "healthy": False,
        "timestamp": time.time(),
    }

    models_info = list_models(provider, api_key=api_key, base_url=base_url, timeout=min(timeout, 20))
    result["models_probe"] = {
        "success": models_info.get("success"),
        "count": models_info.get("count", 0),
        "catalog_count": models_info.get("catalog_count"),
        "filter": models_info.get("filter"),
        "error": models_info.get("error"),
        "sample": [m.get("id") for m in (models_info.get("models") or [])[:15]],
        "rate_limit": models_info.get("rate_limit"),
    }

    # Build a candidate model list: preferred model first, then chat-like models from discovery
    candidate_models = [model]
    if models_info.get("success") and models_info.get("models"):
        ids = [m["id"] for m in models_info["models"] if m.get("id")]
        # If preferred model missing from catalog, prepend discovered chat-like models
        chat_like = _rank_chat_models(ids)
        # Move likely chat models to the front when the preset model isn't in
        # the list. Catalog ordering is not a capability signal.
        if model not in ids and chat_like:
            candidate_models = chat_like + candidate_models
        else:
            # Still append other chat-like models as fallbacks
            for mid in chat_like:
                if mid not in candidate_models:
                    candidate_models.append(mid)

    last_error = None
    for try_model in candidate_models[:5]:
        model = try_model
        result["model_tested"] = model
        try:
            resp = chat_completions(
                provider=provider,
                model=model,
                messages=[{"role": "user", "content": "Reply with exactly: OK"}],
                api_key=api_key,
                base_url=base_url,
                tools=None,
                temperature=0,
                max_tokens=16,
                timeout=timeout,
            )
            result["success"] = True
            result["healthy"] = True
            result["latency_ms"] = resp.latency_ms
            result["response_preview"] = (resp.content or "")[:120]
            result["usage"] = resp.usage
            result["rate_limit"] = resp.headers or resp.usage.get("rate_limit")
            result["status"] = "ok"
            if try_model != original_model:
                result["note"] = f"Default model '{original_model}' unavailable; used fallback '{try_model}'"
            return result
        except CompatAPIError as e:
            last_error = e
            # If it's a model error, try next candidate
            if _is_model_error(e.message, e.status_code):
                continue
            # Otherwise record and stop
            result["success"] = False
            result["healthy"] = False
            result["latency_ms"] = e.latency_ms
            result["error"] = e.message
            result["status_code"] = e.status_code
            result["rate_limit"] = e.rate_limit
            result["is_rate_limit"] = e.is_rate_limit
            result["is_auth_error"] = e.is_auth_error
            if e.is_auth_error:
                result["status"] = "auth_failed"
            elif e.is_rate_limit:
                result["status"] = "rate_limited"
            else:
                result["status"] = "error"
            # Models list alone can still be useful
            if models_info.get("success") and not e.is_auth_error:
                result["partial"] = True
                result["note"] = "Models listable but chat failed — check default model id"
            return result
        except Exception as e:
            last_error = e
            result["error"] = str(e)
            result["status"] = "error"
            return result

    # All candidates exhausted — most likely model-not-found for every candidate
    if last_error and isinstance(last_error, CompatAPIError):
        result["latency_ms"] = last_error.latency_ms
        result["error"] = last_error.message
        result["status_code"] = last_error.status_code
        result["rate_limit"] = last_error.rate_limit
        if _is_model_error(last_error.message, last_error.status_code):
            result["status"] = "model_not_found"
            result["note"] = (
                f"Tried {len(candidate_models[:5])} models including '{original_model}'; all returned model-not-found. The provider may have deprecated this model."
            )
        elif last_error.is_auth_error:
            result["status"] = "auth_failed"
        elif last_error.is_rate_limit:
            result["status"] = "rate_limited"
        else:
            result["status"] = "error"
    else:
        result["error"] = str(last_error) if last_error else "All model candidates failed"
        result["status"] = "error"

    return result
