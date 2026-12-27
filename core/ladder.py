"""The hosted rungs, judged by the request that asks them.

:mod:`core.brain` says which rung *should* answer from what is configured. That
is a plan, not a measurement: a key can be wrong while the provider is fine, a
free endpoint can be out of allowance for this address while a second one is
idle, and both look identical to an authored order. So the turn is sent down a
chain of candidates and the first rung that actually returns an answer wins —
whatever position the ladder put it in.

Three outcomes are deliberately separate, because confusing them is how a
working free endpoint got skipped while a dead end was reported to the person:

``answered``
    HTTP 2xx with text. The rung wins and is named.
``rejected``
    HTTP 401/403 with a credential attached: *this key is wrong*. It is skipped
    for the rest of the run — not one retry per turn — and it never counts as
    the provider being down.
``busy``
    HTTP 429, or a free-tier limit (402/403) that says to come back later. The
    rung exists and the key may be fine; it is only capacity. The chain moves
    on, and the rung is offered again after the wait it stated.
``gone``/``down``
    The name is no longer served, or the provider did not answer at all. These
    are remembered for a shorter window and are not evidence about a credential.

Only the request that produces the answer is used as the measurement: a keyless
endpoint can allow one reply every 45 seconds, so probing first and answering
second would spend the allowance and fail the person's first question.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from . import free_tier
from . import model_catalog as catalog
from .atomic_io import atomic_write_json, read_json
from .config import config
from .providers import POOLED_PROVIDER, get_provider

ANSWERED = "answered"
REJECTED = "rejected"
BUSY = "busy"
GONE = "gone"
DOWN = "down"

#: how long a busy rung is skipped when the endpoint states no wait
BUSY_TTL = 120.0
#: the endpoint's own wait is honoured, but a month of silence is worse than a
#: request a day, so the window is capped exactly like free_tier.MAX_DOWN
MAX_BUSY_TTL = free_tier.MAX_DOWN
#: a name the provider dropped, and an unreachable provider
GONE_TTL = 3_600.0
DOWN_TTL = free_tier.DOWN_TTL
#: how long a rung that answered stays the first candidate of this run
ANSWERED_TTL = 600.0

STATE_FILE = "ladder.json"

#: the live route (what answered most recently, and whether it was a backup),
#: kept apart from "the first answer" so that record stays a first answer
ROUTE_FILE = "route.json"

#: a loopback gateway costs one refused connection to re-ask, not a rate-limit
#: slot, so a failed pool is retried long before a remote provider would be
POOLED_DOWN_TTL = 30.0

#: display order for configured credentials that are not free-tier presets
_KEYED_ORDER = (
    "mistral",
    "groq",
    "openrouter",
    "gemini",
    "cerebras",
    "together",
    "openai",
    "anthropic",
    "azure",
    "deepseek",
    "nvidia",
    "fireworks",
    "sambanova",
    "codestral",
    "huggingface",
    "github",
)


@dataclass(frozen=True)
class Rung:
    """One hosted candidate: provider, model, and the credential that would ask it."""

    provider: str
    model: str
    #: never in a repr: a rung travels through logs and tracebacks
    key: str = field(default="", repr=False)
    base_url: str = ""
    source: str = ""

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model}"

    @property
    def tier(self) -> str:
        return catalog.tier_of(self.ref)

    def to_dict(self) -> dict[str, Any]:
        """Never includes the key: these dicts go into payloads and the run log."""
        return {
            "ref": self.ref,
            "provider": self.provider,
            "model": self.model,
            "tier": self.tier,
            "source": self.source,
        }


@dataclass(frozen=True)
class Trial:
    """What one candidate did when it was asked, and why."""

    rung: Rung
    state: str
    detail: str = ""
    latency_ms: int = 0
    retry_after: float | None = None
    content: str = ""
    response: Any = None
    at: float = 0.0

    @property
    def answered(self) -> bool:
        return self.state == ANSWERED

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.rung.ref,
            "provider": self.rung.provider,
            "model": self.rung.model,
            "tier": self.rung.tier,
            "state": self.state,
            "why": self.detail,
            "latency_ms": self.latency_ms,
            "at": self.at,
        }


@dataclass(frozen=True)
class Verdict:
    """A remembered measurement about one rung or one credential."""

    state: str
    detail: str
    at: float
    until: float = 0.0  # 0.0 means "for the rest of the run"

    @property
    def expired(self) -> bool:
        return bool(self.until) and self.until <= time.time()


@dataclass
class Result:
    """One walk down the chain: the answer (if any) and every step in order."""

    answer: Trial | None
    steps: list[dict[str, Any]]

    @property
    def ref(self) -> str:
        return self.answer.rung.ref if self.answer else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "answer": self.answer.to_dict() if self.answer else None,
            "steps": list(self.steps),
        }


#: how long the discovered candidate set is reused. Credentials change rarely;
#: a chat loop can call this many times a second, and it reads the key store.
PLAN_TTL = 30.0

_lock = threading.RLock()
_plan_cache: dict[bool, tuple[float, list[Rung]]] = {}
_verdicts: dict[str, Verdict] = {}
#: provider -> the 401 that refused its configured credential, for views that
#: only hold a ``provider/model`` reference and no key
_rejected_providers: dict[str, Verdict] = {}
_last_answer: Trial | None = None
_last_answer_steps: list[dict[str, Any]] = []
_answer_recorded = False
_current_route: dict[str, Any] | None = None


def reset(*, clear_file: bool = False) -> None:
    """Forget every measurement. Tests call this; production never has to."""
    global _last_answer, _last_answer_steps, _answer_recorded, _current_route
    with _lock:
        _plan_cache.clear()
        _verdicts.clear()
        _rejected_providers.clear()
        _last_answer = None
        _last_answer_steps = []
        _answer_recorded = False
        _current_route = None
    if clear_file:
        for path in (state_path, route_path):
            try:
                path().unlink()
            except OSError:
                pass
            except AttributeError:  # pragma: no cover - patched config without a data dir
                pass


def state_path():
    """Where the last measured first answer lives, inside the isolated data dir."""
    return config.data_dir / STATE_FILE


def route_path():
    """Where the most recent answer route lives, inside the isolated data dir."""
    return config.data_dir / ROUTE_FILE


def credential_id(provider: str, key: str) -> str:
    digest = hashlib.sha256(str(key or "").encode("utf-8")).hexdigest()[:16]
    return f"key:{str(provider or '').lower()}:{digest}"


def _clip(text: str, limit: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text[:limit]


def _retry_after(rate_limit: Any, text: str) -> float | None:
    """The endpoint's own wait, from a header dict or the sentence it replied with."""
    raw = None
    if isinstance(rate_limit, dict):
        raw = rate_limit.get("retry_after") or rate_limit.get("reset_requests")
    if raw is not None:
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            pass
    match = re.search(r"retry\s+(?:after|in)\s+(\d+(?:\.\d+)?)\s*s", text or "", re.IGNORECASE)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return None


def _looks_like_free_limit(status: int, lowered: str) -> bool:
    if status not in (402, 403):
        return False
    return any(
        phrase in lowered
        for phrase in ("free limit", "limit reached", "quota", "allowance", "too many requests", "rate limit", "retry after")
    )


def _safe_text(rung: Rung, text: str) -> str:
    """A provider's error sentence with anything that looks like a key removed."""
    cleaned = str(text or "")
    if rung.key:
        cleaned = cleaned.replace(rung.key, "***")
    cleaned = re.sub(r"(key=)[^&\s]+", r"key=***", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"Bearer ***", cleaned, flags=re.IGNORECASE)
    # Providers echo the credential back partially masked in their 401 body
    # ("sk-live****************V5nq"), which would hand the screen its last
    # characters. Anything built around a masked run is a credential, and so
    # is a bare key-shaped token; neither belongs in a reason a person reads.
    cleaned = re.sub(r"\S*\*{3,}\S*", "***", cleaned)
    cleaned = re.sub(r"\b(?:sk|pk|thk|gsk|xai|AIza)[-_][A-Za-z0-9_\-]{4,}", "***", cleaned)
    # The pooled gateway's keys are ``kp_`` + 54 characters, a family the list
    # above does not name: a gateway echoing one back in a body would otherwise
    # put a working credential in a reason a person reads.
    cleaned = re.sub(r"\bkp_[A-Za-z0-9_\-]{8,}", "***", cleaned)
    return cleaned


def classify_error(rung: Rung, error: Exception) -> Trial:
    """Turn a provider refusal into the state that tells the chain what to do.

    ``rejected`` is only ever a credential fact. A keyless endpoint has no
    credential to reject, so a 401 there is the endpoint refusing anonymous
    access — a provider fact, not a key the person can fix.
    """
    status = int(getattr(error, "status_code", 0) or 0)
    text = _safe_text(rung, str(getattr(error, "message", "") or error or ""))
    lowered = text.lower()
    retry = _retry_after(getattr(error, "rate_limit", None), text)
    auth = bool(getattr(error, "is_auth_error", False)) or status in (401, 403)
    rate = bool(getattr(error, "is_rate_limit", False)) or status == 429 or _looks_like_free_limit(status, lowered)
    latency = int(getattr(error, "latency_ms", 0) or 0)
    if auth and not _looks_like_free_limit(status, lowered):
        if rung.key:
            return Trial(rung, REJECTED, f"HTTP {status or 401} — this credential is wrong ({_clip(text)})", latency)
        return Trial(rung, DOWN, f"HTTP {status or 401} — the endpoint refused anonymous access ({_clip(text)})", latency)
    if rate:
        wait = f" — it says to come back in {free_tier.describe_wait(retry)}" if retry else ""
        return Trial(rung, BUSY, f"HTTP {status or 429} — this rung is busy{wait} ({_clip(text)})", latency, retry)
    if status == 404 or (status == 400 and ("model" in lowered or "not found" in lowered)):
        return Trial(rung, GONE, f"HTTP {status} — this rung no longer serves the model ({_clip(text)})", latency)
    return Trial(rung, DOWN, f"HTTP {status or 'no response'} — the provider did not answer ({_clip(text)})", latency)


def classify_exception(rung: Rung, error: Exception) -> Trial:
    """Generic failures (timeouts, sockets, an empty answer) are provider facts."""
    if hasattr(error, "status_code") or hasattr(error, "is_rate_limit"):
        return classify_error(rung, error)
    status = int(getattr(error, "status_code", 0) or 0)
    return Trial(rung, DOWN, f"HTTP {status or 'no response'} — {type(error).__name__}: {_clip(_safe_text(rung, str(error)))}", 0)


def attempt(rung: Rung, messages: list[dict], *, tools: list[dict] | None = None, timeout: float = 60.0) -> Trial:
    """Ask one candidate the real question. The answer is the measurement."""
    from .openai_compat import CompatAPIError, chat_completions

    preset = get_provider(rung.provider)
    payload_tools = tools
    if payload_tools and preset.get("supports_tools") is False:
        payload_tools = None
    elif payload_tools and preset.get("max_tools"):
        payload_tools = payload_tools[: int(preset["max_tools"])]
    started = time.monotonic()
    try:
        response = chat_completions(
            provider=rung.provider,
            model=rung.model,
            messages=messages,
            api_key=rung.key or None,
            base_url=rung.base_url or preset.get("base_url") or None,
            tools=payload_tools,
            timeout=timeout,
        )
    except CompatAPIError as exc:
        return _stamped(classify_error(rung, exc), started)
    except Exception as exc:  # noqa: BLE001 - every failure is a state, not a crash
        return _stamped(classify_exception(rung, exc), started)
    content = str(getattr(response, "content", "") or "").strip()
    if not content and not getattr(response, "tool_calls", None):
        return _stamped(Trial(rung, DOWN, "the provider answered with nothing"), started)
    latency = int(getattr(response, "latency_ms", 0) or (time.monotonic() - started) * 1000)
    return Trial(rung, ANSWERED, "", latency, None, content, response, time.time())


def _stamped(trial: Trial, started: float) -> Trial:
    latency = trial.latency_ms or int((time.monotonic() - started) * 1000)
    return Trial(trial.rung, trial.state, trial.detail, latency, trial.retry_after, trial.content, trial.response, time.time())


def _ttl_for(trial: Trial) -> float:
    if trial.state == BUSY:
        return min(trial.retry_after or BUSY_TTL, MAX_BUSY_TTL)
    if trial.state == GONE:
        return GONE_TTL
    if trial.state == DOWN:
        if trial.rung.tier == "pooled" and _is_loopback(trial.rung.base_url):
            return POOLED_DOWN_TTL
        return DOWN_TTL
    return ANSWERED_TTL


def remember(trial: Trial) -> Trial:
    """Record what one request measured, with a window that matches its meaning."""
    global _last_answer
    now = trial.at or time.time()
    with _lock:
        if trial.state == ANSWERED:
            _last_answer = trial
            _verdicts[trial.rung.ref] = Verdict(ANSWERED, "", now, now + ANSWERED_TTL)
            if trial.rung.key:
                _rejected_providers.pop(trial.rung.provider, None)
        elif trial.state == REJECTED:
            _verdicts[credential_id(trial.rung.provider, trial.rung.key)] = Verdict(REJECTED, trial.detail, now, 0.0)
            _rejected_providers[trial.rung.provider] = Verdict(REJECTED, trial.detail, now, 0.0)
        else:
            _verdicts[trial.rung.ref] = Verdict(trial.state, trial.detail, now, now + _ttl_for(trial))
            # A hard keyless failure is also the old free-tier health fact; a
            # busy one deliberately is not, because capacity is not a dead end.
            if trial.rung.tier == "keyless" and trial.state in (GONE, DOWN):
                free_tier.mark_down(trial.rung.provider, trial.detail)
    return trial


def remember_answer(rung: Rung, latency_ms: int = 0) -> Trial:
    return remember(Trial(rung, ANSWERED, "", latency_ms, at=time.time()))


def remember_busy(rung: Rung, why: str, retry_after: float | None = None) -> Trial:
    return remember(Trial(rung, BUSY, why, 0, retry_after, at=time.time()))


def remember_error(rung: Rung, error: Exception) -> Trial:
    return remember(_stamped(classify_exception(rung, error), time.monotonic()))


def verdict_for(rung: Rung) -> Verdict | None:
    now = time.time()
    keys = [rung.ref]
    if rung.key:
        keys.insert(0, credential_id(rung.provider, rung.key))
    with _lock:
        for key in keys:
            verdict = _verdicts.get(key)
            if verdict is None:
                continue
            if verdict.expired:
                _verdicts.pop(key, None)
                if verdict.state == REJECTED:
                    _rejected_providers.pop(rung.provider, None)
                continue
            return verdict
    return None


def blocked(rung: Rung) -> str:
    """Why this candidate must not be asked again, or '' when it may be."""
    verdict = verdict_for(rung)
    if verdict is None or verdict.state == ANSWERED:
        return ""
    return verdict.detail or verdict.state


def reason_for(ref: str) -> str:
    """The measured reason a ``provider/model`` is being skipped, for a view.

    Views only hold a reference, not the key, so a refused credential is
    reported at provider level: one wrong key is enough to explain why the
    recorded model is not being asked, and a later success with another key
    clears it.
    """
    provider = catalog.provider_of(ref)
    model = catalog.name_of(ref)
    with _lock:
        verdict = _verdicts.get(f"{provider}/{model}")
        if verdict is not None and not verdict.expired and verdict.state != ANSWERED:
            return verdict.detail or verdict.state
        rejected = _rejected_providers.get(provider)
        if rejected is not None and not rejected.expired:
            return rejected.detail or rejected.state
    return ""


def credential_rejected(provider: str, key: str) -> str:
    """The 401 that refused this exact credential in this run, or ''."""
    with _lock:
        verdict = _verdicts.get(credential_id(provider, key))
        if verdict is None or verdict.expired:
            return ""
        return verdict.detail if verdict.state == REJECTED else ""


def last_answer() -> dict[str, Any]:
    """The first answer this run measured, from memory or from the data dir."""
    with _lock:
        if _last_answer is not None:
            payload = _last_answer.to_dict()
            payload["steps"] = list(_last_answer_steps)
            return payload
    try:
        payload = read_json(state_path(), default=None)
    except OSError:
        return {}
    if not isinstance(payload, dict) or not payload.get("ref"):
        return {}
    return payload


def record_last_answer(trial: Trial, steps: list[dict[str, Any]]) -> None:
    """Persist the first answer of this run, with the walk that produced it.

    Later answers do not replace it: the question the install screen and the
    state endpoint ask is which provider produced the *first* answer, and why
    the rungs above it were skipped. A later turn that goes straight to the
    answering rung has no skips to add.
    """
    global _last_answer_steps, _answer_recorded
    with _lock:
        if _answer_recorded:
            return
        _answer_recorded = True
        _last_answer_steps = list(steps)
    payload = trial.to_dict()
    payload["steps"] = list(steps)
    payload["version"] = 1
    try:
        atomic_write_json(state_path(), payload)
    except OSError:
        pass  # a report is not worth failing the answer over


def record_first_answer(rung: Rung, latency_ms: int = 0, detail: str = "") -> Trial:
    """Measure a one-rung answer (the streaming path) and keep it as the first."""
    trial = remember_answer(rung, latency_ms)
    steps = [step(ANSWERED, trial, detail, latency_ms)]
    record_last_answer(trial, steps)
    record_route(trial, steps, configured=rung.ref)
    return trial


# ------------------------------------------------------- the live route

_PLAIN_FAILURE = {
    REJECTED: "refused the key",
    BUSY: "was busy",
    GONE: "no longer serves the model",
    DOWN: "did not answer",
}


def _endpoint_host(base_url: str) -> str:
    return re.sub(r"^[a-z]+://", "", str(base_url or "")).rstrip("/").split("/")[0]


def _is_loopback(base_url: str) -> bool:
    host = _endpoint_host(base_url).split(":")[0].strip("[]")
    return host in ("127.0.0.1", "localhost", "::1")


def _plain_name(ref: str, provider: str = "") -> str:
    """A model a person recognises, not a ``provider/model`` reference."""
    provider = str(provider or catalog.provider_of(ref)).lower()
    name = catalog.name_of(ref) or ref
    if provider == POOLED_PROVIDER:
        from .providers import pooled_base_url

        return f"{name} from your pooled gateway at {_endpoint_host(pooled_base_url())}"
    preset_name = str(get_provider(provider).get("name") or provider).split(" (")[0]
    return f"{name} from {preset_name}"


def _fix_for_failure(provider: str, state: str) -> str:
    """The one action that puts the failed rung back, in the words it needs."""
    if state == BUSY:
        return "Wait a minute"
    if state == REJECTED:
        env_key = get_provider(provider).get("env_key")
        if provider == POOLED_PROVIDER:
            return "Fix the key for your pooled gateway" + (f" ({env_key})" if env_key else "")
        return f"add {env_key} to .env" if env_key else f"fix the {provider} key"
    if provider == POOLED_PROVIDER:
        return "Start KeyPool"
    if provider == "ollama":
        return "ollama serve"
    if provider in ("lmstudio", "nollama"):
        return f"start {provider}"
    return f"restart {provider}"


def _failure_step(steps: list[dict[str, Any]], configured: str) -> dict[str, Any] | None:
    for entry in steps:
        if not isinstance(entry, dict):
            continue
        if entry.get("ref") == configured and entry.get("outcome") in (REJECTED, BUSY, GONE, DOWN):
            return entry
    return None


def _route_signature(route: dict[str, Any]) -> tuple[Any, ...]:
    downgrade = route.get("downgrade")
    if not isinstance(downgrade, dict):
        downgrade = {}
    answering = route.get("answering")
    answering_ref = answering.get("ref") if isinstance(answering, dict) else ""
    # The configured and answering refs belong in the signature even when no
    # downgrade is active: otherwise switching to a healthy model never rewrites
    # route.json, and a restart reads the model that answered before the switch.
    configured = str(route.get("configured") or "")
    if not downgrade.get("active"):
        return (False, configured, str(answering_ref or ""))
    failed = downgrade.get("failed") if isinstance(downgrade.get("failed"), dict) else {}
    backup = downgrade.get("answering") if isinstance(downgrade.get("answering"), dict) else {}
    return (
        True,
        configured,
        str(answering_ref or ""),
        failed.get("ref"),
        backup.get("ref"),
        bool(downgrade.get("notice_pending")),
    )


def current_route() -> dict[str, Any]:
    """The most recent answer route, from memory or the data dir."""
    global _current_route
    with _lock:
        if _current_route is not None:
            return dict(_current_route)
    try:
        payload = read_json(route_path(), default=None)
    except OSError:
        return {}
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return {}
    with _lock:
        if _current_route is None:
            _current_route = payload
        return dict(_current_route)


def current_downgrade() -> dict[str, Any]:
    """Whether the room is on a backup model, and what it owes the person.

    ``route.json`` is a file on disk, so it is validated like one: a truncated or
    hand-edited record must not turn every answer or the state endpoint into an
    AttributeError. Unknown shapes read as "no downgrade", and the two nested
    objects are always dicts.
    """
    downgrade = current_route().get("downgrade") or {}
    if not isinstance(downgrade, dict) or not downgrade.get("active"):
        return {"active": False}
    clean = dict(downgrade)
    for key in ("answering", "failed"):
        if not isinstance(clean.get(key), dict):
            clean[key] = {}
    answering, failed = clean["answering"], clean["failed"]
    if not (answering.get("provider") and answering.get("model") and failed.get("ref")):
        return {"active": False}
    return clean


def consume_notice() -> str:
    """The one sentence this downgrade owes the person, once; '' afterwards.

    The room stays visibly degraded for as long as the backup answers, but one
    paragraph is a notice and every turn is a nag. The flag is persisted, so a
    gateway restart does not repeat a sentence the person already read.
    """
    global _current_route
    with _lock:
        if _current_route is not None:
            route = dict(_current_route)
        else:
            try:
                payload = read_json(route_path(), default=None)
            except OSError:
                return ""
            route = dict(payload) if isinstance(payload, dict) and payload.get("version") == 1 else {}
        downgrade = route.get("downgrade") or {}
        if not downgrade.get("active") or not downgrade.get("notice_pending"):
            return ""
        notice = str(downgrade.get("notice") or "")
        route["downgrade"] = {**downgrade, "notice_pending": False}
        _current_route = route
    try:
        atomic_write_json(route_path(), route)
    except OSError:
        pass
    return notice


def record_route(trial: Trial, steps: list[dict[str, Any]], *, configured: str = "") -> dict[str, Any]:
    """Remember what answered this walk, and whether it was a backup.

    ``configured`` is the model the room intended to use. When that rung is in
    ``steps`` and failed while another one answered, the room is on a backup:
    the payload carries the plain sentence the answer owes the person, the
    status line, and the one action that fixes it. The sentence is armed once
    per downgrade, not on every turn.
    """
    global _current_route
    configured = str(configured or "").strip()
    previous = current_route()
    previous_downgrade = previous.get("downgrade") or {}
    answered = trial.to_dict()
    now = trial.at or time.time()
    failed = _failure_step(steps, configured) if configured and configured != answered["ref"] else None
    downgrade: dict[str, Any] = {"active": False}
    if failed is not None:
        failed_provider = str(failed.get("provider") or catalog.provider_of(configured))
        failed_state = str(failed.get("outcome") or "")
        plain = _PLAIN_FAILURE.get(failed_state, "did not answer")
        fix = _fix_for_failure(failed_provider, failed_state)
        failed_name = _plain_name(configured, failed_provider)
        answered_name = _plain_name(str(answered["ref"]), str(answered["provider"]))
        same = bool(previous_downgrade.get("active") and (previous_downgrade.get("failed") or {}).get("ref") == configured)
        pending = bool(previous_downgrade.get("notice_pending")) if same else True
        downgrade = {
            "active": True,
            "failed": {
                "ref": configured,
                "provider": failed_provider,
                "tier": failed.get("rung") or catalog.tier_of(configured),
                "outcome": failed_state,
                "why": failed.get("why") or "",
                "plain": plain,
            },
            "answering": {
                "ref": answered["ref"],
                "provider": answered["provider"],
                "model": answered["model"],
                "tier": answered["tier"],
                "name": catalog.name_of(str(answered["ref"])),
            },
            "tier": answered["tier"],
            "from_tier": failed.get("rung") or catalog.tier_of(configured),
            "fix": fix,
            "notice": (
                f"Running on a backup model: {failed_name} {plain}, so {answered_name} answered instead. "
                f"{fix} to bring {catalog.name_of(configured) or configured} back."
            ),
            "notice_pending": pending,
            "since": previous_downgrade.get("since") if same else now,
            "status_line": (
                f"answering with {catalog.name_of(str(answered['ref']))} · degraded — "
                f"{catalog.name_of(configured) or configured} {plain}"
            ),
        }
    route = {
        "version": 1,
        "at": now,
        "configured": configured,
        "answering": answered,
        "steps": list(steps),
        "downgrade": downgrade,
    }
    with _lock:
        _current_route = route
    if _route_signature(previous) != _route_signature(route):
        try:
            atomic_write_json(route_path(), route)
        except OSError:
            pass  # a status line is not worth failing the answer over
    return downgrade


# ---------------------------------------------------------------- the plan


def _display_source(source: str) -> str:
    return {"env": "your environment", "stored": "the key store in the app"}.get(str(source or ""), str(source or ""))


def _pooled_rungs(*, need_tools: bool) -> list[Rung]:
    """This machine's pooled gateway, first in the chain, when it has a key.

    It goes above the free tiers because it is the person's own endpoint: the
    keys behind it are theirs, the model is larger than this machine can run, and
    the person who runs this PC asked for it to be the default. A rung with no
    key is not a rung — without one the gateway answers 401, and spending a
    request to learn that on every turn is exactly the mistake this module
    exists to avoid.
    """
    from . import key_sources
    from .providers import POOLED_MODEL, POOLED_PROVIDER, pooled_base_url

    rows = key_sources.sources(POOLED_PROVIDER)
    if not rows:
        return []
    base = pooled_base_url()
    return [Rung(POOLED_PROVIDER, POOLED_MODEL, key, base, _display_source(label)) for key, label in rows]


def _free_key_rungs(provider: str, *, need_tools: bool) -> list[Rung]:
    from . import key_sources

    picked = catalog.pick(provider, need_tools=need_tools)
    model = picked.choice.name if picked.choice else catalog.default_model(provider)
    if not model:
        return []
    preset = get_provider(provider)
    return [
        Rung(provider, model, key, preset.get("base_url") or "", _display_source(label))
        for key, label in key_sources.sources(provider)
    ]


def _configured_rungs(*, need_tools: bool) -> list[Rung]:
    """Every credential the product can read, including ones outside the free tiers.

    A key a person exported for unrelated work (``OPENAI_API_KEY``) is still a
    credential this machine carries. The chain may end up trying it; when it is
    wrong, it is refused once and skipped for the rest of the run instead of
    being treated as a provider outage.
    """
    try:
        from .provider_resolver import discover_runtime_bundles

        bundles = discover_runtime_bundles(include_local=False)
    except Exception:  # noqa: BLE001 - discovery is best-effort; the free rungs still exist
        return []
    out: list[Rung] = []
    seen: set[str] = set()
    for bundle in bundles:
        provider = str(bundle.get("provider") or "").lower()
        if not provider or provider in seen:
            continue
        if provider in catalog.FREE_KEYS or provider in catalog.KEYLESS_PROVIDERS:
            continue
        if provider in catalog.LOCAL_PROVIDERS or bundle.get("retired"):
            continue
        key = str(bundle.get("key") or "")
        if not key:
            continue
        seen.add(provider)
        model = str(
            bundle.get("default_model") or catalog.default_model(provider) or get_provider(provider).get("default_model") or ""
        )
        if not model:
            continue
        out.append(
            Rung(
                provider,
                model,
                key,
                str(bundle.get("base_url") or get_provider(provider).get("base_url") or ""),
                _display_source(str(bundle.get("source") or "")),
            )
        )
    out.sort(key=lambda rung: _KEYED_ORDER.index(rung.provider) if rung.provider in _KEYED_ORDER else len(_KEYED_ORDER))
    return out


def plan(first: Rung | None = None, *, need_tools: bool = True) -> list[Rung]:
    """Every hosted candidate, in ladder order, with the requested one first.

    The plan is not a ranking of capability; it is the order the chain will
    *ask* in. A rung that answered in this run is asked first for the rest of
    the window, so the room does not re-pay a rate limit on every turn.
    """
    now = time.time()
    with _lock:
        cached = _plan_cache.get(bool(need_tools))
    if cached is not None and now - cached[0] < PLAN_TTL:
        rungs = list(cached[1])
    else:
        rungs = []
        seen: set[tuple[str, str, str]] = set()

        def add(rung: Rung) -> None:
            identity = (rung.provider, rung.model, rung.key)
            if identity in seen:
                return
            seen.add(identity)
            rungs.append(rung)

        for rung in _pooled_rungs(need_tools=need_tools):
            add(rung)

        if config.allow_keyless_backup:
            for provider in catalog.KEYLESS_PROVIDERS:
                picked = catalog.pick(provider, need_tools=need_tools)
                model = picked.choice.name if picked.choice else catalog.default_model(provider)
                if model:
                    add(Rung(provider, model, "", get_provider(provider).get("base_url") or "", "anonymous"))

        for provider in catalog.FREE_KEYS:
            for rung in _free_key_rungs(provider, need_tools=need_tools):
                add(rung)

        for rung in _configured_rungs(need_tools=need_tools):
            add(rung)
        with _lock:
            _plan_cache[bool(need_tools)] = (now, list(rungs))

    ordered = rungs
    if first is not None:
        identity = (first.provider, first.model, first.key)
        ordered = [first] + [rung for rung in rungs if (rung.provider, rung.model, rung.key) != identity]
    # While the room is on a backup, the configured rung keeps its place at the
    # front: a recovered pool must be asked again, not wait ten minutes behind
    # the rung that answered while it was down.
    downgraded = bool(current_downgrade().get("active"))
    with _lock:
        answered = _last_answer
    if answered is not None and not downgraded and not Verdict(ANSWERED, "", answered.at, answered.at + ANSWERED_TTL).expired:
        preferred = answered.rung
        ordered = [rung for rung in ordered if rung.provider == preferred.provider and rung.model == preferred.model] + [
            rung for rung in ordered if not (rung.provider == preferred.provider and rung.model == preferred.model)
        ]
    return ordered


def step(state: str, trial_or_rung: Trial | Rung, why: str = "", latency_ms: int = 0) -> dict[str, Any]:
    rung = trial_or_rung.rung if isinstance(trial_or_rung, Trial) else trial_or_rung
    return {
        "rung": rung.tier,
        "state": "chose" if state == ANSWERED else "skipped",
        "outcome": state,
        "ref": rung.ref,
        "provider": rung.provider,
        "why": why,
        "latency_ms": latency_ms,
    }


def run(
    rungs: list[Rung],
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    timeout: float = 60.0,
    before=None,
) -> Result:
    """Ask candidates in order and return the first answer, with every step.

    ``before`` is the caller's last chance to skip a rung without spending a
    request (the free-tier queue). It returns a sentence when the rung should be
    parked, or '' to send.
    """
    steps: list[dict[str, Any]] = []
    for rung in rungs:
        why = blocked(rung)
        if why:
            steps.append(step("skipped", rung, why))
            continue
        if before is not None:
            park = before(rung)
            if park:
                trial = remember_busy(rung, park)
                steps.append(step(trial.state, trial, trial.detail))
                continue
        trial = attempt(rung, messages, tools=tools, timeout=timeout)
        remember(trial)
        steps.append(step(trial.state, trial, trial.detail, trial.latency_ms))
        if trial.answered:
            record_last_answer(trial, steps)
            return Result(trial, steps)
    return Result(None, steps)
