"""Which council voices can answer for free right now, and the sentence for the rest.

A council is many model calls behind one question: proposals from every debater,
a round of deliberation, a vote, a plan, a synthesis. When one of those voices
sits on a provider that is down, out of allowance, or behind a key the provider
already refused, the room does not get a worse answer — it gets a long silence,
and the turn behind it waits for every queued rung. Worse, a member whose own
provider has no credential is the case where the transport falls back to
whatever key the machine carries, which is how a free product can spend a paid
one.

So before the room talks, each voice is checked against what the product has
already measured:

* the **local** runtime is serving, and the model is actually pulled;
* a **keyless** tier is not marked down, and the next request would not sit in
  its published allowance longer than a voice may wait;
* a **keyed free tier** has a credential the provider has not refused;
* the **pooled** gateway has not already failed while a backup answered;
* anything else is not a free tier, so it is not a voice.

Nothing here sends a request, and nothing here sleeps. The check reads the
ladder's verdicts, the free-tier board, the local probe's cached status and the
persisted route, so a preflight cannot itself spend the allowance it is asking
about. A voice that cannot answer is skipped with one plain sentence the
transcript keeps; when no voice can answer, the session refuses in one sentence
instead of spending a turn to discover it.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.log import get_logger

from .. import free_tier, ladder, model_catalog as catalog

logger = get_logger(__name__)

#: the longest a voice may be told to wait for a free slot before it is skipped
DEFAULT_MAX_WAIT = free_tier.MAX_WAIT_ONE_WAIT


@dataclass(frozen=True)
class Quota:
    """Whether one voice can answer for free now, and the sentence when it cannot."""

    available: bool
    reason: str = ""
    tier: str = ""
    provider: str = ""
    model: str = ""
    wait_seconds: float = 0.0

    def to_dict(self) -> dict:
        return {
            "available": self.available,
            "reason": self.reason,
            "tier": self.tier,
            "provider": self.provider,
            "model": self.model,
            "wait_seconds": round(self.wait_seconds, 1),
        }


def _quota(available: bool, ref: str, *, tier: str = "", reason: str = "", wait: float = 0.0) -> Quota:
    return Quota(
        available=available,
        reason=reason,
        tier=tier,
        provider=catalog.provider_of(ref),
        model=catalog.name_of(ref),
        wait_seconds=wait,
    )


# ------------------------------------------------------------------ local


def _serves(models: list[str], wanted: str) -> bool:
    """Whether a runtime's model list carries the one a voice asked for.

    Same rule as the agent's own backend check: Ollama resolves a bare name to
    ``:latest``, so ``llama3.1`` matches ``llama3.1:latest``; anything with a tag
    must match exactly, namespace included. A model that was never pulled is not
    a voice, and saying so is cheaper than a 404 per call.
    """
    tags = {str(m).strip().lower() for m in models if str(m).strip()}
    name = str(wanted or "").strip().lower()
    if not name:
        return False
    if name in tags:
        return True
    if ":" not in name.rsplit("/", 1)[-1]:
        return f"{name}:latest" in tags
    return False


def _local_quota(provider: str, model: str, ref: str) -> Quota:
    from .. import brain

    status = (brain.local_status() or {}).get(provider) or {}
    if not status.get("installed") and not status.get("serving"):
        return _quota(False, ref, tier="local", reason=f"{provider} is not installed on this machine")
    if not status.get("serving"):
        fix = "`ollama serve`" if provider == "ollama" else f"start {provider}"
        return _quota(False, ref, tier="local", reason=f"{provider} is not serving — {fix}")
    models = [str(m) for m in (status.get("models") or [])]
    if not _serves(models, model):
        fix = f"`ollama pull {model}`" if provider == "ollama" else f"load {model} in {provider}"
        return _quota(False, ref, tier="local", reason=f"{model} is not pulled — {fix}")
    return _quota(True, ref, tier="local")


# ---------------------------------------------------------------- keyless


def _next_wait(provider: str, model: str) -> float:
    """Seconds until this tier would take the next request, without taking it.

    ``Board.reserve`` would consume the token the admitted voice then needs, and
    on a one-a-minute tier that means the preflight causes the very wait it is
    asking about. So the bucket is read under its own lock with the same
    arithmetic ``TokenBucket.reserve`` uses, and nothing is mutated.
    """
    try:
        bucket = free_tier.board.bucket(provider, model)
        if bucket is None:
            return 0.0
        with bucket._lock:
            now = bucket._clock()
            tokens = bucket._tokens
            if bucket._stamp is not None:
                tokens = min(bucket.capacity, tokens + max(0.0, now - bucket._stamp) * bucket.rate)
            missing = 1.0 - tokens
        return max(0.0, missing / bucket.rate) if missing > 0 else 0.0
    except Exception:  # noqa: BLE001 - an unreadable bucket is not evidence of a wait
        return 0.0


def _keyless_quota(provider: str, model: str, ref: str, max_wait: float) -> Quota:
    down = free_tier.down_reason(provider)
    if down:
        return _quota(False, ref, tier="keyless", reason=f"the free {provider} endpoint is being skipped: {down}")
    busy = ladder.reason_for(ref)
    if busy:
        return _quota(False, ref, tier="keyless", reason=f"the free {provider} endpoint was busy: {busy}")
    budget = free_tier.budget_for(provider)
    if budget is None:
        return _quota(True, ref, tier="keyless")
    wait = _next_wait(provider, model)
    if wait > max_wait:
        return _quota(
            False,
            ref,
            tier="keyless",
            reason=(
                f"{budget.sentence} — the next free slot is {free_tier.describe_wait(wait)} away, "
                "longer than a council voice may wait"
            ),
        )
    return _quota(True, ref, tier="keyless", wait=wait)


# ------------------------------------------------------------------ keyed


def _configured_keys(provider: str) -> list[str]:
    try:
        from .. import key_sources

        return [str(key) for key, _label in key_sources.sources(provider) if key]
    except Exception:  # noqa: BLE001 - no store is "no key"
        return []


def _keyed_quota(provider: str, model: str, ref: str, key: str, *, pinned: bool) -> Quota:
    env_key = catalog.FREE_KEYS.get(provider, "")
    if not env_key and not pinned:
        # A key for an unrelated provider (an OpenAI key exported for work) is a
        # credential this machine carries, not a free tier. The council does not
        # spend it: a paid key behind a free product's automatic call is exactly
        # what the free-first rule exists to prevent.
        return _quota(
            False,
            ref,
            tier="keyed",
            reason=f"{provider} is not a free tier — the council will not spend a paid key on it",
        )
    keys = [key] if key else _configured_keys(provider)
    if not keys:
        return _quota(
            False,
            ref,
            tier="keyed",
            reason=f"no {provider} key is configured — add {env_key} or paste one in the app",
        )
    refused = ""
    for candidate in keys:
        refused = ladder.credential_rejected(provider, candidate)
        if not refused:
            return _quota(True, ref, tier="keyed")
    return _quota(False, ref, tier="keyed", reason=f"{provider} refused the configured key ({refused})")


def _pooled_quota(provider: str, model: str, ref: str, key: str) -> Quota:
    keys = [key] if key else _configured_keys(provider)
    if not keys:
        return _quota(False, ref, tier="pooled", reason="no pooled gateway key is configured")
    for candidate in keys:
        if not ladder.credential_rejected(provider, candidate):
            return _quota(True, ref, tier="pooled")
    return _quota(False, ref, tier="pooled", reason="the pooled gateway refused its key")


# --------------------------------------------------------------- the check


def check(ref: str, *, key: str = "", pinned: bool = False, max_wait: float = DEFAULT_MAX_WAIT) -> Quota:
    """Whether ``ref`` can answer for free right now, and the sentence when it cannot.

    ``pinned`` means the caller named this exact model, so the free-tier
    membership rule does not apply (a person who asks for a paid model gets it);
    every measured refusal still does.
    """
    ref = str(ref or "").strip()
    if not ref:
        return _quota(False, ref, reason="no model was assigned to this voice")
    tier = catalog.tier_of(ref)
    provider = catalog.provider_of(ref)
    model = catalog.name_of(ref)

    if tier == "stub":
        return _quota(True, ref, tier="stub")

    # The persisted route is the one measurement that survives a restart: when the
    # room's configured rung failed and a backup answered, that rung is not a
    # voice this session should lean on.
    try:
        downgrade = ladder.current_downgrade()
        failed = downgrade.get("failed") or {}
        if downgrade.get("active") and failed.get("ref") == ref:
            plain = str(failed.get("plain") or "did not answer")
            fix = str(downgrade.get("fix") or "fix it and it comes back")
            return _quota(False, ref, tier=tier, reason=f"{plain} — {fix}")
    except Exception:  # noqa: BLE001 - a stale route file is not a verdict
        pass

    if tier == "local":
        return _local_quota(provider, model, ref)
    if tier == "keyless":
        return _keyless_quota(provider, model, ref, max_wait)
    if tier == "pooled":
        return _pooled_quota(provider, model, ref, key)
    if tier == "keyed":
        return _keyed_quota(provider, model, ref, key, pinned=pinned)
    return _quota(
        False,
        ref,
        tier=tier,
        reason=f"{provider} is not a provider the council knows how to reach for free",
    )


def gate(
    members: list,
    *,
    pinned_ref: str | None = None,
    max_wait: float = DEFAULT_MAX_WAIT,
) -> tuple[list, list[dict]]:
    """Split a roster into the voices that can answer now and the ones that cannot.

    Returns ``(allowed_members, skipped)`` where each skipped row is
    ``{"name", "role", "model", "reason"}`` — the transcript and the summary carry
    it, so a smaller council is reported as a smaller council rather than as a
    failure. A voice is never dropped because the check itself broke: an
    unreadable measurement is not evidence, so the member stays.
    """
    allowed: list = []
    skipped: list[dict] = []
    claimed_keyless: set[str] = set()
    for member in members:
        model = str(getattr(member, "model", "") or "")
        try:
            verdict = check(
                model,
                key=str(getattr(member, "api_key", "") or ""),
                pinned=bool(pinned_ref) and model == pinned_ref,
                max_wait=max_wait,
            )
            reason = verdict.reason
            if verdict.available and verdict.tier == "keyless":
                provider = verdict.provider
                if provider in claimed_keyless:
                    budget = free_tier.budget_for(provider)
                    spoken = budget.sentence if budget else "one request a minute"
                    reason = f"{spoken} — one council voice may use it at a time"
                else:
                    claimed_keyless.add(provider)
        except Exception as exc:  # noqa: BLE001 - fail open, never drop a working voice
            logger.warning(f"[⚖️ Counsel] quota check failed for {model} ({exc}); keeping the voice")
            verdict, reason = None, ""
        if verdict is not None and not verdict.available:
            skipped.append(
                {
                    "name": str(getattr(member, "name", "") or ""),
                    "role": str(getattr(member, "role", "") or ""),
                    "model": model,
                    "reason": reason,
                }
            )
            continue
        allowed.append(member)
    return allowed, skipped


def fallback_ref(*, need_tools: bool = True, max_wait: float = DEFAULT_MAX_WAIT) -> str:
    """The first free rung that can answer now, for a roster with no usable voice.

    An unpinned council that discovered only a paid key and a broken gateway is
    not out of options: the ladder already knows which free rung answers on this
    machine. Re-pointing the roster at that rung is the difference between a
    refusal and a council that works.
    """
    try:
        rungs = ladder.plan(need_tools=need_tools)
    except Exception:  # noqa: BLE001 - discovery is best-effort
        return ""
    for rung in rungs:
        if rung.tier not in ("pooled", "keyless", "keyed", "local"):
            continue
        try:
            if check(rung.ref, key=rung.key, max_wait=max_wait).available:
                return rung.ref
        except Exception:  # noqa: BLE001 - keep walking
            continue
    return ""


def refusal_sentence(skipped: list[dict]) -> str:
    """One plain sentence saying the council did not run, and why.

    The reasons are the ones each voice was skipped for, capped so the sentence
    stays a sentence. It ends with the guarantee the person cares about: nothing
    was sent to a paid provider.
    """
    reasons = []
    for row in skipped[:3]:
        reason = str(row.get("reason") or "").strip()
        if reason:
            reasons.append(f"{row.get('name') or row.get('model')}: {reason}")
    detail = "; ".join(reasons) if reasons else "no free model is reachable"
    return (
        f"The council did not run: no member has free quota right now ({detail}). "
        "Nothing was sent to a paid provider."
    )
