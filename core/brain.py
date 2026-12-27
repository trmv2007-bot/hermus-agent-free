"""Which model answers, where that came from, and the one command that fixes it.

A fresh install used to ship an unexamined default (``ollama/llama3.1:8b``) that
nothing installed, so the first answer a person got was the mock echo. It also
used to need a decision before it could answer at all: install a model, or paste
a key. Neither is a reasonable first five minutes for a free product.

So resolution walks a ladder, in this order:

1. **local** — a model on this machine answering on its own port. No rate limit,
   no allowance spent, and nothing typed by the person leaves the machine;
2. **keyless** — hosted free tiers that answer with no account and no key
   (:data:`core.model_catalog.KEYLESS_PROVIDERS`), so a machine with nothing
   installed still gets a real answer;
3. **keyed** — the free plans a person pastes a key for, used when the key
   exists and the rungs above cannot answer;
4. **stub** — the offline placeholder, named as the stub rather than dressed up
   as an answer.

Each rung that was tried and skipped records *why* in the result's ``skipped``
list, in the same shape the keyed tiers already use, and the whole walk is
returned in ``ladder`` so the first screen can show the decision instead of
only its outcome. Within a rung the strongest candidate wins by
:mod:`core.model_catalog`'s ranking, so arrival order still decides nothing.

Nothing here spends a token on a keyless endpoint (the ladder says what it would
use and the first request proves it), and nothing here installs anything.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from . import free_tier, key_sources, ladder, model_health, model_measurement
from . import model_catalog as catalog
from .providers import POOLED_ENV_KEY, POOLED_MODEL, POOLED_PROVIDER, get_provider, pooled_base_url

# Ollama's own address, or wherever a person runs it: the same idea as
# ``config.ollama_base_url``, readable before the config singleton exists so a
# probe against "nothing is installed" does not need a real port to answer.
OLLAMA_BASE = os.environ.get("ROVER_OLLAMA_BASE_URL") or "http://localhost:11434"
LMSTUDIO_BASE = "http://localhost:1234/v1"
NOLLAMA_BASE = "http://localhost:8010/v1"

# The smallest model that gives a usable first answer on a laptop CPU. 1B keeps
# the download ~0.6 GB and the first token under a second once warm, which is
# what makes the first-run promise ("answer in two seconds") survivable. This is
# what the install *offers to download*, not what answers: that is decided by the
# catalog, and a machine that already holds an 8B answers with the 8B.
#
# Measured on 2026-11-24 before changing it: ``qwen3.5:2b`` exists in the registry
# and is the better tool-caller on paper, but as served by Ollama 0.13 it answers
# a greeting in 145s and does not finish a single one of this repository's 15
# tool tasks (each killed at 200s with zero steps), because its default reasoning
# mode spends the whole budget thinking. With ``think: false`` the same request
# answers in 0.4s — so the swap belongs to the turn path that decides thinking,
# not to this constant. ``llama3.2:1b`` stays until that decision is made.
SMALLEST_LOCAL_MODEL = "llama3.2:1b"

# Free tiers: every one is a no-card free plan whose key the person pastes. The
# model is read from the catalog, never written here, so there is one ranked list
# per provider and no second copy to drift.
_FREE_KEYS = (
    ("mistral", "MISTRAL_API_KEY", "https://console.mistral.ai/api-keys"),
    ("groq", "GROQ_API_KEY", "https://console.groq.com/keys"),
    ("openrouter", "OPENROUTER_API_KEY", "https://openrouter.ai/keys"),
    ("gemini", "GEMINI_API_KEY", "https://aistudio.google.com/apikey"),
)
FREE_TIER = tuple((provider, env_key, catalog.default_model(provider) or "", url) for provider, env_key, url in _FREE_KEYS)

STUB_MODEL = "mock/mock"

#: What the local-first order is worth, measured rather than argued. Two sibling
#: threads ran this repository's own 15-task tool set through the real turn path on
#: this PC, one isolated home per task (``tests/eval/thinking_bench.py``, 2026-11-24):
#: a local 8B passed 11/15 in 317s, a local 1B passed 7/15 in 397s, and the hosted
#: free tier passed 8/15 in 1031s because the provider refused 10 of the 15 tasks
#: with HTTP 429. So local first is not a preference in taste, it is the better
#: answer on this machine — and a hosted answer is a trade a person is owed.
MEASURED_LOCAL = "measured better and faster than the free tier on this machine (11/15 tasks in 317s against 8/15 in 1031s)"
MEASURED_HOSTED = (
    "this trades speed and quality for an endpoint that answers at all: the same tasks measured 8/15 in 1031s hosted "
    "against 11/15 in 317s on this machine"
)

# What the repository ships with before anyone has chosen. These are the values
# ``apply_resolved_default`` is allowed to replace; anything else is a decision
# somebody made, and is left alone.
SHIPPED_DEFAULTS = ("", "ollama/llama3.1:8b", "ollama/llama3.2:1b", "pooled/pooled-model")

#: what the ladder says when the local rung exists but is not being used
LOCAL_SET_ASIDE = "local models are set aside on this machine (set ROVER_ALLOW_LOCAL_MODELS=1 to use one)"


def _http_json(url: str, timeout: float = 1.0) -> Any:
    """GET one JSON document. Returns None on any failure — detection only."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed localhost URLs
            return json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None


def ollama_serving(base: str | None = None) -> bool:
    return _http_json(f"{(base or OLLAMA_BASE).rstrip('/')}/api/tags", timeout=0.8) is not None


def ollama_models(base: str | None = None) -> list[str]:
    data = _http_json(f"{(base or OLLAMA_BASE).rstrip('/')}/api/tags", timeout=1.5)
    if not isinstance(data, dict):
        return []
    return [str(m.get("name") or "").strip() for m in data.get("models") or [] if m.get("name")]


def ollama_installed() -> bool:
    """Is the Ollama binary on PATH (or in its default Windows install dir)?"""
    if shutil.which("ollama"):
        return True
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        return os.path.isfile(os.path.join(local, "Programs", "Ollama", "ollama.exe"))
    return False


def lmstudio_installed() -> bool:
    """Is LM Studio present (its ``lms`` CLI, or the app itself)?"""
    if shutil.which("lms"):
        return True
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or ""
    candidates = [os.path.join(home, ".lmstudio"), os.path.join(home, ".cache", "lm-studio")]
    if local:
        candidates += [
            os.path.join(local, "Programs", "LM Studio"),
            os.path.join(local, "LM-Studio"),
        ]
    if sys.platform == "darwin":
        candidates.append("/Applications/LM Studio.app")
    return any(os.path.exists(path) for path in candidates)


def _openai_models(base: str) -> list[str]:
    data = _http_json(f"{base.rstrip('/')}/models", timeout=0.45)
    if not isinstance(data, dict):
        return []
    return [str(m.get("id")) for m in data.get("data") or [] if m.get("id")]


_status_cache: tuple[float, dict[str, Any]] | None = None
STATUS_TTL_SECONDS = 4.0


def local_status(force: bool = False) -> dict[str, Any]:
    """Everything the installers and the welcome screen need to decide, one probe.

    Cached for a few seconds and probed concurrently: the first screen must not
    wait on three localhost sockets that nothing is listening on (Windows takes
    about a second per refused connect), so worst case is one timeout, not three.
    """
    global _status_cache
    now = time.monotonic()
    if not force and _status_cache is not None and now - _status_cache[0] < STATUS_TTL_SECONDS:
        return _status_cache[1]

    from concurrent.futures import ThreadPoolExecutor

    def probe_ollama() -> tuple[bool, list[str]]:
        data = _http_json(f"{OLLAMA_BASE.rstrip('/')}/api/tags", timeout=0.8)
        if not isinstance(data, dict):
            return False, []
        models = [str(m.get("name") or "").strip() for m in data.get("models") or [] if m.get("name")]
        return True, models

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="rover-brain-probe") as pool:
        ollama_job = pool.submit(probe_ollama)
        installed_job = pool.submit(ollama_installed)
        lm_installed_job = pool.submit(lmstudio_installed)
        lm_job = pool.submit(_openai_models, LMSTUDIO_BASE)
        nollama_job = pool.submit(_openai_models, NOLLAMA_BASE)
        ollama_up, models = ollama_job.result()
        installed = installed_job.result()
        lm_installed = lm_installed_job.result()
        lm_models = lm_job.result()
        nollama_models = nollama_job.result()

    status = {
        "ollama": {
            "installed": installed,
            "serving": ollama_up,
            "models": models,
        },
        "lmstudio": {"installed": lm_installed, "serving": bool(lm_models), "models": lm_models},
        "nollama": {"serving": bool(nollama_models), "models": nollama_models},
    }
    _status_cache = (now, status)
    return status


def free_key_status() -> dict[str, bool]:
    """Which free tiers have a key configured, from any of the places one can live."""
    return {provider: key_sources.available(provider) for provider, _env_key, _url in _FREE_KEYS}


def free_key_options() -> list[dict[str, Any]]:
    """The free tiers a person can paste a key for, in the one ranked order.

    One row per provider, so a surface offering the choice never keeps a second
    copy of the list, the model or the page where the key is made: all three
    come from :data:`FREE_TIER`, and ``configured`` says whether one is already
    in place. The label is the provider's own short name, because "Mistral /
    Devstral" is a model family, not a place to get a key.
    """
    configured = free_key_status()
    rows: list[dict[str, Any]] = []
    for provider, env_key, model, url in FREE_TIER:
        name = str(get_provider(provider).get("name") or provider)
        rows.append(
            {
                "provider": provider,
                "label": name.split(" / ")[0].split(" (")[0].strip() or provider,
                "model": model,
                "env_key": env_key,
                "url": url,
                "configured": bool(configured.get(provider)),
            }
        )
    return rows


def _pick_pulled(models: list[str]) -> str | None:
    """Choose from already-pulled models by capability, never by arrival order.

    The old rule took the smallest model it recognised, which is how a machine
    holding an 8B answered with a 1B. Ranking lives in the catalog so this and
    the cross-provider comparison can never disagree.
    """
    if not models:
        return None
    picked = catalog.best_of([f"ollama/{name}" for name in models])
    return picked.choice.name if picked.choice else None


def local_brain(model: str, source: str, provider: str = "ollama", *, reason: str = "") -> dict[str, Any]:
    """A local model as the brain. ``model`` is the runtime's own name verbatim.

    Namespaced pulls (``SparkLLM/Spark-X2.6-4B``) keep their namespace: the old
    code stripped everything before the first slash and produced a reference the
    runtime could not answer for.
    """
    return {
        "kind": "local",
        "provider": provider,
        "name": model,
        "model": f"{provider}/{model}",
        "source": source,
        "reason": reason,
        "reachable": True,
        "present": None,
        "leaves_machine": False,
        "privacy": "",
    }


def free_brain(provider: str, model: str, env_key: str, *, reason: str = "") -> dict[str, Any]:
    return {
        "kind": "freekey",
        "provider": provider,
        "name": model,
        "model": f"{provider}/{model}",
        "source": f"{provider} free tier — key from your .env ({env_key})",
        "reason": reason,
        "reachable": True,
        "present": None,
        "leaves_machine": True,
        "privacy": privacy_line(provider),
    }


def pooled_credential() -> tuple[str, str]:
    """The key this machine uses for its pooled gateway, and where it came from.

    ``("", "")`` means no pool is configured here, which is a different fact from
    a pool that refused the key: the first skips the rung, the second is a
    ``rejected`` measurement the ladder remembers.
    """
    rows = key_sources.sources(POOLED_PROVIDER)
    return rows[0] if rows else ("", "")


def pooled_brain(model: str, *, source: str = "", reason: str = "") -> dict[str, Any]:
    """The person's own pooled gateway as the brain.

    It is named as a gateway, not as a model: the endpoint on this machine is
    what the person configured, and the model behind it is the gateway's own
    routing decision (``pooled-model`` is an alias, not a checkpoint). It leaves
    the machine all the same — the pool's upstream is hosted — so the privacy
    line travels with it instead of being dropped for looking local.
    """
    return {
        "kind": "pooled",
        "provider": POOLED_PROVIDER,
        "name": model,
        "model": f"{POOLED_PROVIDER}/{model}",
        "base_url": pooled_base_url(),
        "source": source or f"your pooled gateway at {pooled_base_url()}",
        "reason": reason or f"{model} answers from your pooled gateway at {pooled_base_url()}",
        "reachable": True,
        "present": None,
        "leaves_machine": True,
        "privacy": privacy_line(POOLED_PROVIDER),
        "tools": True,
    }


def keyless_brain(provider: str, model: str, *, reason: str = "", note: str = "") -> dict[str, Any]:
    """A hosted free tier that answers with no key at all.

    It is a real answer and it is not a local one, so the two facts travel
    together: the person is told which endpoint answered and that the text of
    their turn left the machine, in the same breath as the good news.
    """
    entry = catalog.find(f"{provider}/{model}")
    why = f"; {note}" if note else ""
    return {
        "kind": "keyless",
        "provider": provider,
        "name": model,
        "model": f"{provider}/{model}",
        # The room shows ``pickup · source`` under every answer, so the source of
        # a hosted model is the sentence a local-first product owes the person.
        "source": privacy_line(provider),
        "reason": reason or f"{model} answers on {tier_label(provider)} with no key{why}",
        "reachable": True,
        "present": None,
        "leaves_machine": True,
        "privacy": privacy_line(provider),
        "tools": bool(entry.tools) if entry else None,
    }


def tier_label(provider: str) -> str:
    """How a keyless endpoint is named to a person, never which company owns it."""
    if str(provider or "").lower() == POOLED_PROVIDER:
        return "your pooled gateway"
    preset = get_provider(provider)
    name = str(preset.get("name") or provider)
    return name.split(" (")[0]


def privacy_line(provider: str) -> str:
    """One sentence for the moment a turn stops being local.

    The product promises local-first, so a hosted answer is not something to
    leave implicit: the words of the turn, and anything the tools hand the model,
    travel to that endpoint.
    """
    if str(provider or "").lower() == POOLED_PROVIDER:
        # The pool listens on loopback, which looks local and is not: it forwards
        # to hosted providers with the person's own keys.
        return "your words leave this machine through your pooled gateway — it forwards to a hosted model, not one on this PC"
    return f"your words leave this machine for {tier_label(provider)} — install Ollama to keep them local"


def privacy_tag(provider: str) -> str:
    """The same fact as :func:`privacy_line`, in a phrase that fits one line.

    The room's footer is one quiet line under the input, so a hosted model gets
    a complete short sentence there and the full one in Systems. A local model
    gets nothing: there is no fact to confess.
    """
    key = str(provider or "").strip().lower()
    if not key or key in ("ollama", "lmstudio", "nollama", "mock", "stub"):
        return ""
    if key == POOLED_PROVIDER:
        return "words leave this machine through your pooled gateway"
    return f"words leave this machine for {tier_label(key)}"


def speed_hint(brain: dict[str, Any]) -> str:
    """The health line under a model row, in the route the resolver chose.

    The install, the room's Systems sheet and the Doctor all print this one
    sentence, so they cannot disagree about where the answer comes from. It used
    to answer "what would be better" before saying what was already answering: a
    pooled install was told to install Ollama on a machine where Ollama was
    already serving six models. The sentence now follows the route — pooled,
    local, or nothing answering — and only the route with nothing answering
    carries an install instruction.
    """
    kind = str(brain.get("kind") or "")
    if kind == "local":
        return "answering on this machine — nothing leaves it"
    if kind == "pooled":
        return "answering through your pooled gateway — your words leave this machine"
    if kind in ("keyless", "freekey"):
        provider = str(brain.get("provider") or "")
        where = f"the {tier_label(provider)} free tier" if provider else "a hosted free tier"
        return f"answering from {where} — your words leave this machine"
    return (
        f"nothing is answering yet — install Ollama (free, no account) and pull {SMALLEST_LOCAL_MODEL}, or paste a free-tier key"
    )


def stub_brain(reason: str) -> dict[str, Any]:
    return {
        "kind": "stub",
        "provider": "mock",
        "name": "stub",
        "model": STUB_MODEL,
        "source": "offline stub — no model installed",
        "reachable": False,
        "present": None,
        "reason": reason,
        "skipped": [],
        "leaves_machine": False,
        "privacy": "",
    }


def _credential_for(provider: str) -> tuple[str, str]:
    """The first credential this machine carries for a hosted provider, and its path.

    A named model can belong to a provider outside the free-tier presets (a key
    exported for unrelated work). ``_probe_named`` used to answer "needs an API
    key" for those even when one existed, which made a wrong key look like a
    missing one.
    """
    if provider in catalog.FREE_KEYS or get_provider(provider).get("env_key"):
        rows = key_sources.sources(provider)
        return rows[0] if rows else ("", "")
    try:
        from .provider_resolver import discover_runtime_bundles

        for bundle in discover_runtime_bundles(include_local=False):
            if (bundle.get("provider") or "").lower() == provider and bundle.get("key"):
                return str(bundle["key"]), str(bundle.get("source") or "")
    except Exception:  # noqa: BLE001 - discovery is best-effort
        pass
    return "", ""


def served_brain(provider: str, model: str, *, status: dict[str, Any] | None = None, reason: str = "") -> dict[str, Any]:
    """The brain dict for the rung that actually answered a turn.

    A route names the provider and model that produced the text, which can
    differ from the model resolution planned: the planned keyless rung was
    busy, or the pinned key was refused, and a lower rung answered. The first
    screen is owed the name of the endpoint that really answered, not the one
    that was intended to.
    """
    provider = str(provider or "").lower()
    if provider in ("ollama", "lmstudio", "nollama"):
        return local_brain(model, local_origin(provider, status or local_status()), provider=provider, reason=reason)
    if provider in catalog.KEYLESS_PROVIDERS:
        return keyless_brain(provider, model, reason=reason)
    return free_brain(provider, model, catalog.FREE_KEYS.get(provider, ""), reason=reason)


def _probe_named(model: str) -> dict[str, Any]:
    """Honour a named model, reporting reachability instead of assuming it."""
    provider = model.split("/", 1)[0].lower() if "/" in model else "ollama"
    name = model.split("/", 1)[1] if "/" in model else model
    reachable = False
    present = None
    reason = ""
    if provider == "ollama":
        if ollama_serving():
            pulled = ollama_models()
            present = name in pulled or any(p.split(":")[0] == name.split(":")[0] for p in pulled)
            reachable = bool(present)
            if not present:
                reason = f"'{name}' is not pulled (run: ollama pull {name})"
        else:
            reason = "Ollama is not running (run: ollama serve)"
    elif provider in ("lmstudio", "nollama"):
        base = LMSTUDIO_BASE if provider == "lmstudio" else NOLLAMA_BASE
        reachable = bool(_openai_models(base))
        if not reachable:
            reason = f"{provider} is not serving on {base}"
    elif provider == "mock":
        reachable, present = True, True
    elif catalog.is_keyless(provider):
        down = free_tier.down_reason(provider)
        measured = ladder.reason_for(model)
        reachable = not (down or measured)
        reason = measured or down
    else:
        credential, _where = _credential_for(provider)
        measured = ladder.reason_for(model)
        reachable = bool(credential) and not measured
        if measured:
            reason = measured
        elif not reachable:
            env_key = next((k for p, k, _, _ in FREE_TIER if p == provider), None)
            reason = f"{provider} needs {env_key or 'an API key'} in your environment"
    kind = (
        "local" if provider in ("ollama", "lmstudio", "nollama") else ("keyless" if catalog.is_keyless(provider) else "freekey")
    )
    if provider == POOLED_PROVIDER:
        kind = "pooled"
    if provider == "mock":
        kind = "stub"
    return {
        "kind": kind,
        "provider": provider,
        "name": name,
        "model": model,
        "base_url": pooled_base_url() if provider == POOLED_PROVIDER else "",
        "source": "set by you (ROVER_MODEL)",
        "reachable": bool(reachable),
        "present": present,
        "reason": reason,
        "leaves_machine": not catalog.is_local(model),
        "privacy": "" if catalog.is_local(model) else privacy_line(provider),
    }


def _local_refs(st: dict[str, Any]) -> list[str]:
    """Every model each serving local runtime holds, as provider/name references."""
    refs: list[str] = []
    for provider in ("ollama", "lmstudio", "nollama"):
        info = st.get(provider) or {}
        if not info.get("serving"):
            continue
        refs.extend(f"{provider}/{name}" for name in info.get("models") or [] if name)
    return refs


def _hosted_refs(need_tools: bool = True) -> tuple[list[str], list[dict[str, Any]]]:
    """Each keyed free tier's best candidate *this key can reach*, plus the refusals.

    The catalog says which model would be strongest; the probe says which ones
    answer, and which of the person's keys answers. A model refused with HTTP 429
    is recorded as capacity — it is not gone, and it is not a reason to migrate
    anything — and the next candidate down the ranking is offered instead. Every
    refusal names the key's path, so a dead key is one edit away from working.
    """
    refs: list[str] = []
    refused: list[dict[str, Any]] = []
    for provider, _env_key, _url in _FREE_KEYS:
        resolution = key_sources.resolve(provider, need_tools=need_tools)
        if resolution.usable:
            refs.append(resolution.ref)
        refused.extend(resolution.refusals)
    return refs, refused


def local_origin(provider: str, st: dict[str, Any]) -> str:
    """The plain-language origin of a local model, as the room shows it."""
    if provider == "ollama":
        return f"Ollama on your machine ({len((st.get('ollama') or {}).get('models') or [])} model(s) pulled)"
    if provider == "lmstudio":
        return "LM Studio on your machine"
    return "NoLlama on your GPU/NPU"


def _step(rung: str, state: str, *, ref: str = "", why: str = "", provider: str = "") -> dict[str, Any]:
    """One rung of the ladder: what it offered, or why it was passed over."""
    return {"rung": rung, "state": state, "ref": ref, "provider": provider, "why": why}


def _local_absence(st: dict[str, Any]) -> str:
    """Why no model on this machine can answer, in the words its fix needs."""
    if st["ollama"]["serving"]:
        return "Ollama is answering but has no model pulled"
    if st.get("lmstudio", {}).get("serving") or st.get("nollama", {}).get("serving"):
        return "a local runtime is serving but lists no model"
    if st["ollama"]["installed"]:
        return "Ollama is installed but not running"
    return "no local runtime is installed on this machine"


def _measured_pick(refs: list[str], *, need_tools: bool, recorded: str = "") -> tuple[catalog.Pick, dict[str, Any]]:
    """The strongest of these by measurement, or by the catalog when nothing was measured.

    The model already recorded for this person is the incumbent: a challenger has
    to beat it by more than noise before this moves them onto it. The incumbent is
    passed in by whoever resolved it — onboarding's own record at startup, or the
    role-preference store otherwise — because those are two different places and
    reading only the second one would apply the margin to nobody. A reference that
    is not in ``refs`` is not a candidate, so it cannot hold the choice hostage.
    """
    incumbent = str(recorded or "")
    if not incumbent:
        try:
            from .models.model_preferences import model_preferences

            incumbent = str(model_preferences.get("default") or "")
        except Exception:  # noqa: BLE001 - no store is no incumbent
            incumbent = ""
    if incumbent and incumbent not in refs:
        incumbent = ""
    picked, decision = model_measurement.pick(refs, need_tools=need_tools, incumbent=incumbent)
    return picked, decision.to_dict()


def _pooled_rung(*, steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Rung 0: the person's own pooled gateway on this machine.

    It is first because the person who runs this PC said so, and because it
    answers with a model larger than this machine can run. Nothing is probed
    here: the free-tier rule is the same one that applies to every rung — the
    turn that produces the answer is the measurement, so a resolve does not
    spend a request deciding what to send. A rung the ladder already measured as
    refused or unreachable this run is skipped with that measurement, which is
    what stops a dead endpoint from being asked on every turn.
    """
    model = POOLED_MODEL
    key, where = pooled_credential()
    if not key:
        steps.append(
            _step(
                "pooled",
                "skipped",
                why=f"no pooled gateway key is configured ({POOLED_ENV_KEY}); your own gateway is the default model when it has one",
            )
        )
        return None
    ref = f"{POOLED_PROVIDER}/{model}"
    measured = ladder.reason_for(ref)
    if measured:
        steps.append(_step("pooled", "skipped", ref=ref, provider=POOLED_PROVIDER, why=measured))
        return None
    source = f"your pooled gateway at {pooled_base_url()}" + (f" (key from {where})" if where else "")
    brain = pooled_brain(model, source=source)
    steps.append(
        _step(
            "pooled",
            "chose",
            ref=ref,
            provider=POOLED_PROVIDER,
            why=f"{model} answers from your pooled gateway at {pooled_base_url()}; {brain['privacy']}",
        )
    )
    return brain


def _local_rung(
    st: dict[str, Any], *, need_tools: bool, steps: list[dict[str, Any]], recorded: str = ""
) -> dict[str, Any] | None:
    """Rung 1: a model on this machine, the one that measured best first.

    Reached only when :func:`resolve_brain` has decided local models are wanted:
    ``ROVER_ALLOW_LOCAL_MODELS`` is the switch, and the reason it was passed over
    is recorded there so a person reading the ladder sees the local path exists
    rather than inferring it was deleted.
    """
    refs = _local_refs(st)
    if not refs:
        steps.append(_step("local", "skipped", why=_local_absence(st)))
        return None
    picked, decision = _measured_pick(refs, need_tools=need_tools, recorded=recorded)
    for entry, why in picked.skipped:
        steps.append(_step("local", "skipped", ref=entry.ref, provider=catalog.provider_of(entry.ref), why=why))
    entry = picked.choice
    if entry is None or (need_tools and not entry.tools):
        # A model that answers prose cannot drive this product's tools, so this
        # rung offers nothing for a tool-driven turn and the next one gets it.
        if entry is not None:
            steps.append(
                _step(
                    "local",
                    "skipped",
                    ref=entry.ref,
                    provider=entry.provider,
                    why=f"no function calling, and a hosted free tier below can call tools instead ({entry.name})",
                )
            )
        else:
            steps.append(_step("local", "skipped", why="nothing pulled on this machine can call tools"))
        return None
    if decision.get("basis") == "measured":
        reason = str(decision.get("reason") or "")
    else:
        reason = catalog.comparison_reason(entry, list(picked.runners))
        if picked.note:
            reason = f"{reason}; {picked.note}"
    brain = local_brain(entry.name, local_origin(entry.provider, st), provider=entry.provider, reason=reason)
    brain["source"] = f"{brain['source']}; {catalog.short_reason(entry, list(picked.runners))}"
    brain["evidence"] = MEASURED_LOCAL
    brain["measurement"] = decision
    brain["weak_at_tools"] = bool(decision.get("weak_at_tools"))
    steps.append(
        _step(
            "local",
            "chose",
            ref=entry.ref,
            provider=entry.provider,
            why=f"answering locally: {reason}; {MEASURED_LOCAL}",
        )
    )
    return brain


def _keyless_rung(*, need_tools: bool, steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Rung 2: a hosted free tier that answers with no key at all.

    Nothing is spent to decide this rung, because a probe would cost one of two
    requests a minute, so the rung's own measured verdict decides instead: a tier
    that answered is preferred, one that refused the last request is skipped with
    that refusal carried into the reason, and a rate limit is reported as busy
    rather than as a provider that is gone.
    """
    for provider in catalog.KEYLESS_PROVIDERS:
        down = free_tier.down_reason(provider)
        if down:
            steps.append(_step("keyless", "skipped", ref=provider, provider=provider, why=down))
            continue
        picked = catalog.pick(provider, need_tools=need_tools)
        entry = picked.choice
        if entry is None:
            steps.append(_step("keyless", "skipped", ref=provider, provider=provider, why=picked.note or "no model is listed"))
            continue
        measured = ladder.reason_for(entry.ref)
        if measured:
            steps.append(_step("keyless", "skipped", ref=entry.ref, provider=provider, why=measured))
            continue
        for skipped_entry, why in picked.skipped:
            steps.append(_step("keyless", "skipped", ref=skipped_entry.ref, provider=provider, why=why))
        brain = keyless_brain(provider, entry.name, note=picked.note)
        brain["evidence"] = MEASURED_HOSTED
        steps.append(_step("keyless", "chose", ref=entry.ref, provider=provider, why=f"{brain['reason']}; {MEASURED_HOSTED}"))
        return brain
    return None


def _keyed_rung(
    *, need_tools: bool, steps: list[dict[str, Any]], recorded: str = ""
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Rung 3: a free plan the person pasted a key for, probed per candidate."""
    hosted, refused = _hosted_refs(need_tools=need_tools)
    if not hosted:
        missing = ", ".join(env for _provider, env, _url in _FREE_KEYS)
        steps.append(_step("keyed", "skipped", why=f"no free-tier key is configured anywhere this app reads keys ({missing})"))
        return None, refused
    picked, decision = _measured_pick(hosted, need_tools=need_tools, recorded=recorded)
    entry = picked.choice
    if entry is None:
        steps.append(_step("keyed", "skipped", why="no keyed model answered when it was tried"))
        return None, refused
    if decision.get("basis") == "measured":
        reason = str(decision.get("reason") or "")
    else:
        reason = catalog.comparison_reason(entry, list(picked.runners))
        if picked.note:
            reason = f"{reason}; {picked.note}"
    brain = free_brain(entry.provider, entry.name, catalog.FREE_KEYS[entry.provider], reason=reason)
    brain["source"] = f"{brain['source']}; {catalog.short_reason(entry, list(picked.runners))}"
    brain["measurement"] = decision
    brain["weak_at_tools"] = bool(decision.get("weak_at_tools"))
    steps.append(_step("keyed", "chose", ref=entry.ref, provider=entry.provider, why=reason))
    for skipped_entry, why in picked.skipped:
        steps.append(_step("keyed", "skipped", ref=skipped_entry.ref, provider=entry.provider, why=why))
    return brain, refused


def resolve_brain(
    preferred: str | None = None,
    *,
    status: dict[str, Any] | None = None,
    need_tools: bool = True,
    incumbent: str | None = None,
    chosen: bool = False,
    allow_local: bool | None = None,
    only_local: bool = False,
) -> dict[str, Any]:
    """Resolve once down the ladder: pooled, local, keyless, keyed, then the honest stub.

    A named model (``ROVER_MODEL``, or the one onboarding recorded) is honoured
    as named and probed for reachability instead, because a person who pinned a
    model is not asking to have it reconsidered.

    ``chosen`` says whether a person picked that recorded model or an installer
    resolved it on its own. The second case is not a decision and is never named
    as one: the surface says what this install found, not what "you chose".

    The local rung exists and is skipped unless ``ROVER_ALLOW_LOCAL_MODELS`` is
    on; the reason it was skipped is in the ladder like any other. Nothing here
    is a silent fallback: every rung that was passed over says why, and the rung
    that answered says what it is.

    ``allow_local`` overrides that switch for one call. The environment variable
    is a decision about the *unasked* default — a ladder that would otherwise
    reach for a model nobody asked for — so a person who clicks "use a model on
    this machine" is not overruled by it. ``only_local`` goes further and runs
    the local rung alone, because a click that asks for a local model must not
    be answered by the pooled gateway above it: that would report success for a
    question nobody asked.
    """
    named = (preferred or os.environ.get("ROVER_MODEL") or "").strip()
    pinned_step: dict[str, Any] | None = None
    if named:
        tier = catalog.tier_of(named)
        if tier != "local":
            # A pin is honoured until this run has measured it failing. A 401,
            # a 429 or an unreachable endpoint is a fact about the rung, not a
            # reason to keep sending a question into it; the ladder below then
            # names what actually answers.
            measured = ladder.reason_for(named)
            if measured:
                pinned_step = _step(tier, "skipped", ref=named, provider=catalog.provider_of(named), why=measured)
                named = ""
        if named:
            probed = _probe_named(named)
            # A recorded model is not a pin. Calling it one in the install
            # output names a decision nobody made, and hides that this run will
            # measure it before trusting it.
            if (os.environ.get("ROVER_MODEL") or "").strip() != named:
                probed["source"] = "the model you chose earlier" if chosen else "the model this install found"
            probed["tier"] = tier
            probed["ladder"] = [
                _step(
                    tier,
                    "chose" if probed["kind"] != "stub" else "skipped",
                    ref=named,
                    why=probed.get("reason")
                    or ("chosen by you" if chosen else "recorded during install, when nothing was asked"),
                )
            ]
            return probed

    st = status or local_status()
    steps: list[dict[str, Any]] = [pinned_step] if pinned_step else []
    refused: list[dict[str, Any]] = []

    if not only_local:
        brain = _pooled_rung(steps=steps)
    else:
        brain = None
        steps.append(
            _step("pooled", "skipped", why="a local model was asked for by name, so the gateway above it is not used")
        )
    # Local models are kept and set aside: the path is intact and one environment
    # variable away, but the person who runs this machine asked for it not to be
    # used, and a ladder that quietly used it anyway would answer a different
    # question than the one they asked. The step is recorded even when the pooled
    # rung answers, so the rung is visibly skipped rather than invisible. An
    # explicit local choice passes ``allow_local=True`` and is not overruled.
    from .config import config

    local_wanted = bool(config.allow_local_models) if allow_local is None else bool(allow_local)
    if not local_wanted:
        steps.append(_step("local", "skipped", why=LOCAL_SET_ASIDE))
    if brain is None and local_wanted:
        brain = _local_rung(st, need_tools=need_tools, steps=steps, recorded=str(incumbent or ""))
    if not only_local:
        if brain is None:
            if config.allow_keyless_backup:
                brain = _keyless_rung(need_tools=need_tools, steps=steps)
            else:
                steps.append(
                    _step(
                        "keyless",
                        "skipped",
                        why="the keyless backup rung is turned off (ROVER_ALLOW_KEYLESS_BACKUP=0)",
                    )
                )
        if brain is None:
            brain, refused = _keyed_rung(need_tools=need_tools, steps=steps, recorded=str(incumbent or ""))
    if brain is None:
        fell_through = "; ".join(f"{step['rung']}: {step['why']}" for step in steps if step["why"]) or "nothing was reachable"
        if only_local:
            brain = stub_brain(f"no model on this machine answered ({fell_through})")
        else:
            brain = stub_brain(f"no model on this machine, no pooled gateway and no free-tier key answered ({fell_through})")

    brain["ladder"] = steps
    brain["tier"] = catalog.tier_of(brain["model"]) if brain["kind"] != "stub" else "stub"
    skips = [{"ref": step["ref"], "why": step["why"]} for step in steps if step["state"] == "skipped" and step["ref"]]
    brain["skipped"] = refused + skips
    return brain


def _recorded_gone(recorded: str, st: dict[str, Any]) -> str:
    """Why a recorded model cannot answer any more, or '' when it still can.

    For a hosted model the answer comes from the provider, not from the catalog: a
    429 is capacity (the model stays), and only a 404 or a key that no longer
    exists counts as gone. Treating a rate limit as a retirement would migrate a
    person off a model that works the next minute.
    """
    provider, name = catalog.provider_of(recorded), catalog.name_of(recorded)
    if provider == "ollama":
        info = st.get("ollama") or {}
        if not info.get("serving"):
            return "Ollama is not running"
        pulled = info.get("models") or []
        if name not in pulled:
            return f"it is no longer pulled ({len(pulled)} other model(s) are)"
        return ""
    if provider in ("lmstudio", "nollama"):
        info = st.get(provider) or {}
        if not info.get("serving"):
            return f"{provider} is not serving"
        return "" if name in (info.get("models") or []) else "the runtime no longer lists it"
    if provider not in catalog.FREE_KEYS:
        return ""
    resolution = key_sources.resolve(provider)
    if not resolution.key:
        # No key, and no attempt either: nothing is configured. A key that exists
        # but answered nothing is a different story, and only a refusal (401/403 or
        # 404) counts as disappearance — a 429 means come back in a minute.
        if not resolution.refusals:
            return f"{catalog.FREE_KEYS[provider]} is not configured anywhere this app reads keys"
        states = {str(row.get("state") or "") for row in resolution.refusals}
        if model_health.GONE in states:
            first = next(row for row in resolution.refusals if row.get("state") == model_health.GONE)
            return str(first.get("why") or "")
        return ""
    state = model_health.probe(provider, resolution.key, name)
    where = f" (key from {resolution.source})" if resolution.source else ""
    if state.state == model_health.GONE:
        return f"{state.detail or 'the provider does not serve it to this key'}{where}"
    return ""


def _recorded_blocked(recorded: str, st: dict[str, Any]) -> str:
    """Why the recorded model cannot answer this minute, without calling it gone.

    A refused credential and a spent allowance are two different facts, and
    neither is a retirement: the model is still there, the key or the capacity
    is not. Migrating on either would turn "fix your key" into "we moved you".
    """
    measured = ladder.reason_for(recorded)
    if measured:
        return measured
    provider = catalog.provider_of(recorded)
    if catalog.tier_of(recorded) == "local" or provider not in catalog.FREE_KEYS:
        return ""
    resolution = key_sources.resolve(provider)
    where = f" (key from {resolution.source})" if resolution.source else ""
    for row in resolution.refusals:
        if row.get("ref") == recorded and row.get("state") in (model_health.BUSY, model_health.DENIED):
            return f"{row.get('why') or row.get('state')}{where}"
    if resolution.key:
        state = model_health.probe(provider, resolution.key, catalog.name_of(recorded))
        if state.state in (model_health.BUSY, model_health.DENIED):
            return f"{state.detail or state.state}{where}"
    return ""


def upgrade_offer(
    *,
    recorded: str | None = None,
    status: dict[str, Any] | None = None,
    need_tools: bool = True,
    allow_local: bool | None = None,
) -> dict[str, Any]:
    """The recorded model against the strongest one reachable now.

    A model whose key or runtime no longer serves it, one the provider answers with
    HTTP 404, and one that is simply weaker than something reachable all count as
    below best. A 429 does not: that is capacity, and the model stays. This decides
    and explains; :func:`apply_resolved_default` performs the change at startup.

    ``allow_local`` is passed to the comparison for the same reason
    :func:`resolve_brain` takes it: comparing a model someone chose on this
    machine against a ladder that cannot see any local model would always find
    it "below best" and offer to move them off a decision they made.
    """
    st = status or local_status()
    best = None
    if allow_local is True and recorded and catalog.is_local(str(recorded)):
        # Comparing a local model someone asked for against a ladder that lets
        # the pooled gateway run first would always find the pool "above" it.
        # Stay on the local rung for the comparison; only if nothing local can
        # answer any more does the full ladder get to offer a replacement.
        best = resolve_brain(status=st, need_tools=need_tools, incumbent=recorded, allow_local=True, only_local=True)
        if best["kind"] == "stub":
            best = None
    if best is None:
        best = resolve_brain(status=st, need_tools=need_tools, incumbent=recorded, allow_local=allow_local)
    if best["kind"] == "stub":
        return {
            "needed": False,
            "from": recorded,
            "to": None,
            "gone": "",
            "blocked": "",
            "reason": f"nothing better is reachable: {best['reason']}",
            "best": best,
        }
    if not recorded:
        return {
            "needed": True,
            "from": None,
            "to": best["model"],
            "gone": "",
            "blocked": "",
            "reason": f"no model is recorded; {best['model']} is the strongest reachable one",
            "best": best,
        }

    old = catalog.describe(recorded)
    new = catalog.describe(best["model"])
    gone = _recorded_gone(recorded, st)
    blocked = "" if gone else _recorded_blocked(recorded, st)
    weaker = catalog.strength(new) > catalog.strength(old)
    # A measured choice is evidence where the ranking is a proxy: if this machine
    # has tool-use numbers and they picked another model, the recorded model
    # gives way even when it is larger. The measurement's own margin rule has
    # already kept a recorded model that still works.
    decided = best.get("measurement") or {}
    measured = decided.get("basis") == "measured" and bool(best["model"]) and best["model"] != recorded
    # A recorded hosted model gives way to a model on this machine even when the
    # hosted one is larger: the ladder puts local first for reasons the ranking
    # does not price — nothing leaves the machine, and there is no allowance to
    # run out of.
    old_tier, new_tier = catalog.tier_of(recorded), catalog.tier_of(best["model"])
    nearer = catalog.TIERS.index(new_tier) < catalog.TIERS.index(old_tier)
    # Local-first is a decision about the rung, not about a credential, so a
    # healthy local model still wins while a hosted key is refused or busy.
    nearer_local = nearer and new_tier == "local"
    if gone:
        reason = f"{recorded} cannot answer any more ({gone}); {best['model']} is the strongest reachable"
    elif nearer_local:
        reason = f"{recorded} answers on {old_tier} and {best['model']} answers on {new_tier}, which the ladder puts first"
    elif blocked:
        reason = f"{recorded} is not being asked ({blocked}); the model is not gone, so it stays recorded"
    elif measured:
        reason = f"measured on this machine, {decided.get('reason') or best['model'] + ' is the better tool-caller'}"
    elif nearer:
        reason = f"{recorded} answers on {old_tier} and {best['model']} answers on {new_tier}, which the ladder puts first"
    elif weaker:
        reason = catalog.upgrade_reason(old, new, gone=gone)
    else:
        reason = f"{recorded} is still at least as strong as {best['model']}, so it stays"
    move = bool(gone or measured or nearer_local or ((weaker or nearer) and not blocked))
    return {
        "needed": move,
        "from": recorded,
        "to": best["model"] if move else recorded,
        "gone": gone,
        "blocked": blocked,
        "reason": reason,
        "from_strength": round(catalog.strength(old), 2),
        "to_strength": round(catalog.strength(new), 2),
        "best": best,
    }


def pickup_line(brain: dict[str, Any]) -> str:
    """The one sentence first run says out loud, never a silent default.

    A keyless answer names its endpoint in the same sentence, because "it worked"
    and "it worked by sending your words to a stranger's machine" are different
    facts and the person is owed both at once.
    """
    if brain["kind"] == "pooled":
        return (
            f"answering with {brain['name']} from your pooled gateway at "
            f"{brain.get('base_url') or pooled_base_url()} — it forwards to a hosted model"
        )
    if brain["kind"] == "local":
        return f"answering with {brain['name']} on your machine"
    if brain["kind"] == "keyless":
        return f"answering with {brain['name']} from the {tier_label(brain['provider'])} free tier — no key, no account"
    if brain["kind"] == "freekey":
        return f"answering with {brain['name']} from the {brain['provider']} free tier"
    return "answering with the offline stub — no model installed"


def model_summary(*, status: dict[str, Any] | None = None, resolved: dict[str, Any] | None = None) -> dict[str, Any]:
    """What answers, where it lives, and the key redacted — one shape for every surface.

    The CLI, the onboarding payload and the tests all read this, so they cannot
    disagree about the endpoint or about which model is answering. The key is
    never in the result: ``kp_…bQ`` proves one exists and is useless to a reader.
    """
    from .config import config

    brain = resolved if isinstance(resolved, dict) and resolved else resolve_brain(status=status)
    provider = str(brain.get("provider") or "")
    pooled_key, where = pooled_credential()
    endpoint = str(brain.get("base_url") or "")
    if not endpoint and provider == POOLED_PROVIDER:
        endpoint = pooled_base_url()
    key = pooled_key if provider == POOLED_PROVIDER or POOLED_PROVIDER in str(brain.get("model") or "") else ""
    return {
        "model": brain.get("model") or "",
        "kind": brain.get("kind") or "",
        "tier": brain.get("tier") or "",
        "provider": provider,
        "endpoint": endpoint,
        "key": key_sources.mask(key),
        "key_source": where if key else "",
        "key_env": POOLED_ENV_KEY if pooled_key else "",
        "reason": brain.get("reason") or "",
        "privacy": brain.get("privacy") or "",
        "ladder": brain.get("ladder") or [],
        "skipped": brain.get("skipped") or [],
        "local_models": "on" if config.allow_local_models else "set aside",
        "resolved": brain,
    }


def fix_command(brain: dict[str, Any] | None = None, *, status: dict[str, Any] | None = None) -> str:
    """The one command that turns this brain into a real one."""
    st = status or local_status()
    if brain and brain.get("kind") == "freekey":
        return f"add {brain['provider'].upper()}_API_KEY to .env and restart the gateway"
    if brain and brain.get("kind") == "pooled":
        return f"start your pooled gateway at {brain.get('base_url') or pooled_base_url()} and restart the gateway"
    if not st["ollama"]["serving"]:
        if st["ollama"]["installed"]:
            return "ollama serve"
        if st.get("lmstudio", {}).get("installed"):
            return "open LM Studio, load a model and start its local server (Developer → Start Server)"
        return "install Ollama from https://ollama.com/download, then run: ollama pull " + SMALLEST_LOCAL_MODEL
    return f"ollama pull {SMALLEST_LOCAL_MODEL}"


def configured_brain(model: str, *, source: str = "") -> dict[str, Any]:
    """The brain record for a model this install is configured to call.

    Only the fields the onboarding record keeps. Used when the configuration
    moves outside onboarding — an installer, a restored file, a hand edit — and
    the record has to follow it instead of naming the model from the last
    picker. It never invents a reason or a decision: ``chosen`` stays absent, so
    a surface cannot say the person picked this one.
    """
    tier = catalog.tier_of(model)
    kind = {"pooled": "pooled", "local": "local", "keyless": "keyless", "stub": "stub"}.get(tier, "freekey")
    return {
        "kind": kind,
        "provider": catalog.provider_of(model),
        "name": catalog.name_of(model),
        "model": model,
        "source": source or "the model configured for this install",
    }


def record_configured(model: str, *, reason: str = "") -> bool:
    """Make the onboarding record name what this install is configured to call.

    ``apply_resolved_default`` reconciled the record only when it also changed
    the configuration. A config that already equalled its target returned early
    and left the record naming whatever the last picker chose, so the state
    endpoint and the router disagreed — and a config written outside onboarding
    (an installer, a restored file, a hand edit) never reconciled at all.

    Onboarding does not run again: the name and permission choice stay, the run
    stays usable, and the configured model is not called proven until it answers
    once. Returns whether the record changed.
    """
    from . import onboarding

    model = str(model or "").strip()
    if not model or catalog.tier_of(model) == "stub":
        return False
    state = onboarding.load()
    stored = (state.get("brain") or {}).get("model")
    if model == stored:
        return False
    if not stored and model in SHIPPED_DEFAULTS and not onboarding.install_has_history():
        # A genuine first run: nothing has been decided, so nothing is recorded.
        return False
    onboarding.record_upgrade(
        state,
        configured_brain(model),
        previous=stored or None,
        reason=reason or f"this install is configured to use {model}",
    )
    return True


def apply_resolved_default(*, status: dict[str, Any] | None = None) -> dict[str, Any]:
    """Point ``config.model`` at the strongest free model, without overriding a person.

    Called once at gateway startup, and it handles two cases:

    * the configured model is still the untouched shipment default (or empty) —
      adopt the strongest reachable model;
    * the configured model is the one onboarding recorded and it is now below the
      strongest reachable one — its runtime lost it, the provider no longer serves
      it to this key, or a stronger free model answered when probed.

    Either way the choice is written into the onboarding state, because a model
    the gateway is using but the state does not know about reads as an unfinished
    install on the first screen. Onboarding does not run again and the person's
    name and permission choice are untouched.

    A model pinned with ``ROVER_MODEL``, and one that is already the best
    available, are left alone.
    """
    from . import onboarding
    from .config import config

    current = str(getattr(config, "model", "") or "").strip()
    stored = (onboarding.load().get("brain") or {}).get("model")
    pinned = (os.environ.get("ROVER_MODEL") or "").strip()
    if pinned and pinned != stored:
        record_configured(pinned, reason=f"ROVER_MODEL pins {pinned}")
        return {"applied": False, "model": current, "reason": "ROVER_MODEL pins this model"}

    replacing_shipped = not current or current in SHIPPED_DEFAULTS
    replacing_recorded = bool(stored) and current == stored
    if not (replacing_shipped or replacing_recorded):
        # The configuration names a model onboarding did not write. The router
        # calls the configuration, so the record has to name it too.
        record_configured(current)
        return {"applied": False, "model": current, "reason": "a model is already chosen"}

    offer = upgrade_offer(recorded=stored, status=status)
    best = offer.get("best") or {}
    if best.get("kind") == "stub":
        record_configured(current)
        return {"applied": False, "model": current, "reason": best.get("reason") or "no free model is reachable"}
    # The offer says where the model should live: a recorded brain the ladder
    # still trusts (or cannot ask right now) stays, and only a real move to a
    # stronger rung takes over. Adopting the static "best" here would walk a
    # person off a model that answers onto a weaker one at every startup.
    target = str(offer.get("to") or best["model"])
    if current == target:
        # A model that stays because the ladder is not asking it right now says
        # that; one that is simply the best reachable says it is.
        reason = offer.get("reason") if offer.get("blocked") else "already the strongest reachable free model"
        # The reported defect: the config already equals its target, so nothing
        # was written, and a stale record kept naming the model it replaced.
        record_configured(current, reason=offer.get("reason") or reason)
        return {"applied": False, "model": current, "reason": reason}

    config.model = target
    if catalog.is_local(target):
        # Only a local target is an Ollama model name; writing a hosted ref here
        # would send accelerator and doctor code looking for it in Ollama.
        config.ollama_default_model = catalog.name_of(target)
    recorded_brain = onboarding.load().get("brain") or {}
    picked = {
        "applied": True,
        "model": target,
        "from": stored or current or None,
        "source": (recorded_brain.get("source") if target == stored else None) or best["source"],
        "reason": offer.get("reason") or best["reason"],
        "model_reason": best["reason"],
        "upgraded": bool(offer.get("needed")),
    }
    # Record the choice when there is something to record against: a model the
    # person already had, or a workspace that has been used before. A genuine
    # first run records nothing here; the startup measurement decides what answers.
    # Only a real move is recorded: adopting the model already recorded is not
    # an upgrade, and writing one would tell the person their model changed.
    if offer.get("needed") and (stored or onboarding.install_has_history()):
        if onboarding.record_upgrade(onboarding.load(), best, previous=stored, reason=picked["reason"]):
            picked["recorded"] = True
    return picked


def warm(model: str, *, timeout: float = 120.0) -> dict[str, Any]:
    """Load the model into memory so the person's first keystroke is not the wait.

    Free and local: an empty-prompt generation, which Ollama answers by loading
    the weights. Never fatal — a cold start only makes the next call slower.
    """
    provider = model.split("/", 1)[0].lower() if "/" in model else "ollama"
    name = model.split("/", 1)[1] if "/" in model else model
    if provider != "ollama":
        return {"warmed": False, "reason": f"warm-up only applies to Ollama (got {provider})"}
    started = time.time()
    body = json.dumps({"model": name, "prompt": "", "keep_alive": "30m"}).encode()
    req = urllib.request.Request(f"{OLLAMA_BASE}/api/generate", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed localhost URL
            resp.read()
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return {"warmed": False, "reason": f"{type(exc).__name__}: {exc}"}
    return {"warmed": True, "seconds": round(time.time() - started, 2)}
