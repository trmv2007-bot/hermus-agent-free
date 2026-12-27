"""First run: the room, the model that answers, and the proof it does.

Everything here is reachable without the control-plane token, exactly like
``/control`` and its assets: a person who has just installed ROVER has no
token yet, and the first screen they are supposed to see cannot be behind one.

The contract this router implements:

* ``/`` always sends a person to ``/control``, the full dashboard. The chat
  room stays at ``/companion``. There is no questionnaire.
* ``/welcome`` is a redirect for an old bookmark, not a second first screen.
* The name and the safe permission policy are applied at startup, and the
  model is resolved by measurement. A model the install found is never named
  as a decision nobody made.
* The state machine still records whether a real answer came back; that record
  is what the room and the installer tell the truth from.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from core import brain as brain_mod
from core import first_look as first_look_mod
from core import free_tier, home_migration, ladder, model_catalog, onboarding

router = APIRouter(tags=["onboarding"])

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"

# Background preparation (start Ollama, pull the smallest model) reports here so
# the prepare endpoint can show progress without blocking on a 640 MB download.
_prepare_lock = threading.Lock()
_prepare: dict[str, Any] = {"phase": "idle", "detail": "", "done": False, "ok": False, "log": []}


def _html(name: str) -> HTMLResponse:
    path = STATIC / name
    if not path.exists():
        return HTMLResponse(f"{name} is missing from this install", status_code=500)
    return HTMLResponse(path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store, max-age=0"})


def _asset(name: str, media_type: str) -> Response:
    path = STATIC / name
    if not path.exists():
        return Response(f"{name} not found", status_code=404, media_type="text/plain")
    return Response(path.read_text(encoding="utf-8"), media_type=media_type, headers={"Cache-Control": "no-store, max-age=0"})


def redirect_target() -> str:
    """Where ``/`` goes: the full dashboard, always.

    There is no setup questionnaire to send a person through first. The
    dashboard already carries the command line and every panel (goals, jobs,
    approvals, helpers, computer, memory, capabilities, safety, diagnostics),
    so it is the landing screen; the quieter chat room lives at ``/companion``
    behind the Room link and the Ctrl+P palette.
    """
    return "/control"


def preferred_model(state: dict[str, Any] | None = None) -> tuple[str, bool]:
    """The model turns try first, and whether a person chose it.

    The dashboard's ``default`` role preference is authoritative: ``Agent`` and
    the model gateway resolve it for every turn, so the state endpoint has to
    resolve the same ref or the Room names a different model than the control
    room. The onboarding record is the fallback for installs that never used
    the Models card.
    """
    from core.models.model_preferences import model_preferences

    pref = model_preferences.get("default")
    if pref:
        return str(pref), True
    recorded = (state if state is not None else onboarding.load()).get("brain") or {}
    return str(recorded.get("model") or ""), bool(recorded.get("chosen"))


def _configured_payload(preferred: str, chosen: bool, resolved: dict[str, Any]) -> dict[str, Any]:
    """The configured model as a surface names it, independent of any backup."""
    ref = str(preferred or resolved.get("model") or "")
    if preferred:
        brain = brain_mod.configured_brain(preferred)
        name = str(brain.get("name") or model_catalog.name_of(preferred))
        provider = str(brain.get("provider") or model_catalog.provider_of(preferred))
        kind = str(brain.get("kind") or "")
    else:
        name = str(resolved.get("name") or "")
        provider = str(resolved.get("provider") or "")
        kind = str(resolved.get("kind") or "")
    return {"ref": ref, "name": name, "provider": provider, "kind": kind, "chosen": bool(chosen)}


def state_payload() -> dict[str, Any]:
    state = onboarding.load()
    status = brain_mod.local_status()
    recorded = state.get("brain") or {}
    stored = recorded.get("model")
    preferred, chosen = preferred_model(state)
    resolved = brain_mod.resolve_brain(preferred=preferred or None, status=status, chosen=chosen)
    # A local model someone picked in the room is a decision about the rung, and
    # the machine-wide set-aside is about the unasked default. Comparing their
    # model against a ladder that structurally cannot see a local one would
    # always find it below best and offer to move them off what they chose, so
    # the comparison runs with local allowed in that one case.
    compare_local = True if (preferred and model_catalog.is_local(str(preferred)) and chosen) else None
    upgrade = brain_mod.upgrade_offer(recorded=preferred or stored, status=status, allow_local=compare_local)
    # The resolver plans what *should* answer; the ladder measured what did. A
    # dead pool is not a reason to keep naming it, so when the measured route is
    # a backup, the endpoint names the model that actually answered and the
    # status is marked degraded until the configured rung answers again.
    route = ladder.current_route()
    downgrade = ladder.current_downgrade()
    steps = route.get("steps") if isinstance(route.get("steps"), list) else []
    steps = [step for step in steps if isinstance(step, dict)]
    if downgrade.get("active"):
        serving = downgrade.get("answering") or {}
        failed = downgrade.get("failed") or {}
        served = brain_mod.served_brain(
            str(serving.get("provider") or ""),
            str(serving.get("model") or ""),
            status=status,
            reason=f"{failed.get('ref') or 'the configured model'} {failed.get('plain') or 'did not answer'}",
        )
        served["tier"] = serving.get("tier") or model_catalog.tier_of(str(serving.get("ref") or ""))
        served["ladder"] = steps
        served["skipped"] = [
            {"ref": step.get("ref"), "why": step.get("why")}
            for step in steps
            if step.get("state") == "skipped" and step.get("ref")
        ]
        served["degraded"] = True
        served["degraded_from"] = failed.get("ref") or ""
        served["fix"] = downgrade.get("fix") or ""
        resolved = served
    fix = (downgrade.get("fix") if downgrade.get("active") else "") or brain_mod.fix_command(resolved, status=status)
    return {
        "complete": onboarding.is_usable(state),
        "upgrade_pending": onboarding.upgrade_pending(state),
        # ``upgrade`` is the migration that happened, so the change and its reason
        # stay visible after it lands; ``upgrade_offer`` is the live comparison
        # for one that has not.
        "upgrade": state.get("upgrade"),
        "upgrade_offer": {key: value for key, value in upgrade.items() if key != "best"},
        # A recorded model resolves as itself and has no comparison to make, so the
        # reason it was recorded with is the one worth showing.
        "model_reason": resolved.get("reason") or (state.get("brain") or {}).get("reason") or "",
        "skipped": resolved.get("skipped") or [],
        "catalog": model_catalog.catalog_payload(),
        "reason": onboarding.incomplete_reason(state),
        "name": state.get("name") or onboarding.DEFAULT_NAME,
        "permissions": state.get("permissions") or onboarding.DEFAULT_PROFILE,
        "brain": state.get("brain"),
        "resolved": resolved,
        "pickup": brain_mod.pickup_line(resolved),
        # What is answering and where: the endpoint, the model, and the key
        # redacted to its family and last two characters. A surface that names
        # the model but not the endpoint leaves the person guessing which of
        # several gateways their words went through.
        "answer": {
            k: v
            for k, v in brain_mod.model_summary(status=status, resolved=resolved).items()
            if k not in ("resolved", "ladder", "skipped")
        },
        # What the person is owed beside the answer: that a keyless answer leaves
        # the machine, what would make it faster, and the walk that decided it.
        "privacy": resolved.get("privacy") or "",
        # The same fact in a phrase that fits the room's one-line footer.
        "privacy_tag": brain_mod.privacy_tag(str(resolved.get("provider") or "")),
        "speed": brain_mod.speed_hint(resolved),
        "ladder": resolved.get("ladder") or [],
        # What the first real request measured: which rung answered, how long it
        # took, and why the rungs above it were passed over.
        "first_answer": ladder.last_answer(),
        # The live route: when the configured model is down and another one is
        # answering, this carries the plain notice, the status line and the one
        # action that ends the downgrade. ``active`` is false when they agree.
        "degraded": downgrade,
        # The one field a surface should read for "which model answered": it is
        # the measured route, never the configured plan.
        "answering": {
            "ref": resolved.get("model") or "",
            "model": resolved.get("name") or "",
            "tier": resolved.get("tier") or "",
            "degraded": bool(downgrade.get("active")),
        },
        # What the person configured (the dashboard default turns try first, or
        # the onboarding record), so a surface can still name the chosen model
        # while a backup answers for it.
        "configured": _configured_payload(preferred, chosen, resolved),
        "keyless": list(model_catalog.KEYLESS_PROVIDERS),
        "wait_notice": (free_tier.recent_notices(1) or [""])[0],
        "fix": fix,
        "check": state.get("check"),
        "profiles": {
            key: {"label": value["label"], "sentence": value["sentence"], "detail": value["detail"]}
            for key, value in onboarding.PROFILES.items()
        },
        "defaults": {"name": onboarding.DEFAULT_NAME, "permissions": onboarding.DEFAULT_PROFILE},
        "detection": status,
        # A home that could not take the older data is not a fresh install: the
        # room repeats the migration's sentence instead of starting blank.
        "home_migration": home_migration.status_payload(),
        "free_keys": brain_mod.free_key_status(),
        "free_key_options": brain_mod.free_key_options(),
        "smallest_model": brain_mod.SMALLEST_LOCAL_MODEL,
        "prepare": dict(_prepare),
    }


def effective_model_payload() -> dict[str, Any]:
    """One summary of configured versus answering for every model surface.

    The control room (``/models/selected``) and the Room
    (``/api/v1/onboarding/state``) read the same numbers from here, so the two
    cannot name different models while the ladder is on a backup.
    """
    payload = state_payload()
    resolved = payload.get("resolved") or {}
    return {
        "configured": payload.get("configured") or {},
        "resolved": {
            key: resolved[key]
            for key in ("kind", "provider", "name", "model", "tier", "degraded", "degraded_from", "reason")
            if key in resolved
        },
        "answering": payload.get("answering") or {},
        "degraded": payload.get("degraded") or {"active": False},
        "fix": payload.get("fix") or "",
    }


def remember_default_model(model: str) -> None:
    """Keep the dashboard ``default`` in step with a model chosen in the Room.

    Every turn resolves the dashboard default first, so a Room choice that never
    lands there is shown and then ignored — and the control room keeps naming
    the previous model.
    """
    ref = str(model or "").strip()
    if not ref or "/" not in ref:
        return
    try:
        from core.models.model_preferences import model_preferences

        model_preferences.set("default", ref, validate=False)
    except Exception:  # noqa: BLE001 - a preference write must not fail the choice
        pass


def forget_default_model() -> None:
    """Clear the dashboard default when the Room declines every model."""
    try:
        from core.models.model_preferences import model_preferences

        if model_preferences.get("default"):
            model_preferences.set("default", "auto", validate=False)
    except Exception:  # noqa: BLE001
        pass


def mirror_default_selection(model: str) -> None:
    """Keep the Room's recorded brain in step with the dashboard default role."""
    value = str(model or "").strip()
    try:
        if value and value.lower() != "auto":
            brain_mod.record_configured(value, reason="chosen in the dashboard")
        else:
            state = onboarding.load()
            if state.get("brain"):
                state["brain"] = None
                onboarding.save(state)
    except Exception:  # noqa: BLE001 - the preference itself is already saved
        pass


# -- the first answer --------------------------------------------------------


@router.get("/api/v1/room/first-look")
async def room_first_look():
    """The short, measured answer to "what can you help me with?".

    Four rows: what answers, what it remembers, whether it can use this PC, and
    whether it can hear. The privacy sentence is the resolver's own sentence —
    the same fact the room's footer follows — so a pooled gateway is named as a
    pooled gateway instead of being described as local by a model.

    Each fact is fetched from the same handler Systems reads. A handler that
    fails leaves its row "unknown" rather than inventing an answer; the first
    screen must never be the one place a claim is not backed.
    """
    state = await asyncio.to_thread(state_payload)
    voice = computer = memory = None
    try:
        from .routes_voice_live import voice_live_status

        voice = await voice_live_status()
    except Exception:  # noqa: BLE001 - an unavailable row is the honest answer
        voice = None
    try:
        from .routes_computer import computer_status

        computer = await computer_status()
    except Exception:  # noqa: BLE001
        computer = None
    try:
        from .realtime import memory_stats

        memory = await memory_stats()
    except Exception:  # noqa: BLE001
        memory = None
    resolved = state.get("resolved") or {}
    kind = str(resolved.get("kind") or "")
    return {
        "lead": first_look_mod.LEAD,
        "privacy": first_look_mod.privacy_sentence(str(state.get("privacy") or ""), kind),
        "privacy_tag": state.get("privacy_tag") or first_look_mod.privacy_tag(kind),
        "rows": first_look_mod.rows(
            resolved,
            fix=str(state.get("fix") or ""),
            voice=voice,
            computer=computer,
            memory=memory,
        ),
        "model": {"name": resolved.get("name") or "", "kind": kind},
    }


@router.get("/api/v1/room/capabilities")
async def room_capabilities():
    """Every capability family, proved available or refused with its one fix.

    Loaded only when a person opens "Everything" on the first answer, because
    the probe is the expensive part and the first screen must not wait on it.
    """
    return await asyncio.to_thread(first_look_mod.capability_list)


# -- pages ------------------------------------------------------------------


@router.get("/welcome")
async def welcome_page():
    """An old bookmark to the questionnaire lands on the dashboard instead."""
    return RedirectResponse("/control", status_code=307)


@router.get("/companion", response_class=HTMLResponse)
async def companion_page():
    return _html("companion.html")


@router.get("/static/companion.css")
async def companion_css():
    return _asset("companion.css", "text/css; charset=utf-8")


@router.get("/static/companion.js")
async def companion_js():
    return _asset("companion.js", "application/javascript; charset=utf-8")


# -- state ------------------------------------------------------------------


@router.get("/api/v1/onboarding/state")
async def onboarding_state():
    # Building this payload probes three local runtimes; on the event loop it
    # stalled every other request for the length of a refused connect (measured
    # 1.3-3.9 s), which is what a companion must never do. It runs in a worker
    # thread and stays fresh: the probes carry their own caches.
    return await asyncio.to_thread(state_payload)


@router.post("/api/v1/onboarding/name")
async def set_name(payload: dict[str, Any] | None = None):
    name = str((payload or {}).get("name") or "").strip() or onboarding.DEFAULT_NAME
    name = name[:40]
    state = onboarding.load()
    state["name"] = name
    onboarding.save(state)
    return {"ok": True, "name": name, "complete": onboarding.is_complete(state)}


@router.post("/api/v1/onboarding/permissions")
async def set_permissions(payload: dict[str, Any] | None = None):
    profile = str((payload or {}).get("profile") or onboarding.DEFAULT_PROFILE)
    try:
        applied = onboarding.apply_profile(profile, source="POST /api/v1/onboarding/permissions")
    except onboarding.ProfileError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    state = onboarding.load()
    state["permissions"] = applied["profile"]
    state["permissions_policy"] = applied["policy"]
    onboarding.save(state)
    return {"ok": True, **applied, "complete": onboarding.is_complete(state)}


@router.post("/api/v1/onboarding/brain")
async def set_brain(payload: dict[str, Any] | None = None):
    """Record the chosen brain. ``choice=local`` may also prepare Ollama for real."""
    payload = payload or {}
    choice = str(payload.get("choice") or "").strip().lower()

    if choice == "stub":
        state = onboarding.load()
        onboarding.record_brain(state, brain_mod.stub_brain("declined every free option"), chosen=True)
        state["declined_all"] = True
        onboarding.save(state)
        forget_default_model()
        return {
            "ok": True,
            "brain": state["brain"],
            "pickup": "answering with the offline stub — no model installed",
            "complete": False,
            "reason": onboarding.incomplete_reason(state),
        }

    if choice == "freekey":
        provider = str(payload.get("provider") or "").strip().lower()
        key = str(payload.get("key") or "").strip()
        known = {p: (env, model) for p, env, model, _ in brain_mod.FREE_TIER}
        if provider not in known:
            return JSONResponse(
                {"ok": False, "error": f"pick one of: {', '.join(known)}", "providers": list(known)}, status_code=400
            )
        if not key:
            return JSONResponse({"ok": False, "error": "paste the key, or choose Watch only and skip"}, status_code=400)
        env_key, model = known[provider]
        stored = _store_key(env_key, key)
        if not stored.get("ok"):
            return JSONResponse({"ok": False, **stored}, status_code=500)
        chosen = brain_mod.free_brain(provider, model, env_key)
        state = onboarding.load()
        onboarding.record_brain(state, chosen, chosen=True)
        state.pop("declined_all", None)
        onboarding.save(state)
        remember_default_model(str(chosen.get("model") or ""))
        return {
            "ok": True,
            "brain": state["brain"],
            "pickup": brain_mod.pickup_line(chosen),
            "complete": False,
            "reason": onboarding.incomplete_reason(state),
        }

    if choice != "local":
        return JSONResponse({"ok": False, "error": "choice must be local, freekey or stub"}, status_code=400)

    status = brain_mod.local_status()
    if not status["ollama"]["serving"] and not payload.get("allow_install"):
        return {
            "ok": False,
            "needs_install": not status["ollama"]["installed"],
            "installed": status["ollama"]["installed"],
            "error": "Ollama is not answering yet",
            "fix": brain_mod.fix_command(status=status),
            "smallest_model": brain_mod.SMALLEST_LOCAL_MODEL,
        }

    if payload.get("allow_install"):
        _start_prepare()

    fresh = brain_mod.local_status(force=True)
    # An explicit "use a model on this machine" is honoured: ``only_local`` keeps
    # the pooled gateway above the local rung out of the answer, so a click that
    # asked for a local model can never come back "ok" on a hosted one.
    resolved = brain_mod.resolve_brain(status=fresh, allow_local=True, only_local=True)
    state = onboarding.load()
    if resolved["kind"] == "local":
        onboarding.record_brain(state, resolved, chosen=True)
        state.pop("declined_all", None)
        onboarding.save(state)
        remember_default_model(str(resolved.get("model") or ""))
        _warm_later(resolved["model"])
    return {
        "ok": resolved["kind"] == "local",
        "brain": state["brain"],
        "pickup": brain_mod.pickup_line(resolved),
        "error": "" if resolved["kind"] == "local" else "no local model answered yet",
        "fix": brain_mod.fix_command(resolved, status=fresh),
        "smallest_model": brain_mod.SMALLEST_LOCAL_MODEL,
        "complete": False,
        "reason": onboarding.incomplete_reason(state),
        "prepare": dict(_prepare),
    }


@router.post("/api/v1/onboarding/prepare")
async def prepare_local():
    """Offer, on one click: start Ollama if it is installed, pull the small model."""
    _start_prepare()
    return {"ok": True, "prepare": dict(_prepare)}


@router.get("/api/v1/onboarding/prepare/status")
async def prepare_status():
    return dict(_prepare)


@router.post("/api/v1/onboarding/finish")
async def finish():
    state = onboarding.load()
    if not onboarding.is_complete(state):
        return JSONResponse(
            {"ok": False, "reason": onboarding.incomplete_reason(state), "complete": False},
            status_code=409,
        )
    return {"ok": True, "complete": True, "next": "/control", "name": state.get("name")}


# -- the real round trip -----------------------------------------------------


FIRST_PROMPT = "What can you do?"
SYSTEM = (
    "You are {name}, a free, local-first desktop companion running on the person's own computer. "
    "Answer in at most three short sentences, plainly, with no preamble."
)


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _answer_stream(text: str):
    """A sync generator: Starlette runs it in a thread, so streaming never blocks the loop."""
    state = onboarding.load()
    name = state.get("name") or onboarding.DEFAULT_NAME
    chosen = state.get("brain") or {}
    model = chosen.get("model")
    if model:
        resolved = brain_mod.resolve_brain(preferred=model, chosen=bool(chosen.get("chosen")))
    else:
        # Nothing was ever chosen — a clean home, no key, nothing pulled. The
        # ladder answers anyway, and the choice is recorded so the next screen
        # knows what is talking. A stub here is a real "nothing can answer", and
        # it says what the fix is instead of pretending to be a welcome.
        resolved = brain_mod.resolve_brain()
        if resolved["kind"] == "stub":
            yield _sse(
                "error",
                {
                    "message": "No model is set up yet, so there is nothing to answer with.",
                    "fix": brain_mod.fix_command(resolved),
                },
            )
            onboarding.save(onboarding.record_check(state, ok=False, model=None, reason="no model chosen"))
            yield _sse("done", {"ok": False, "reason": "no model chosen"})
            return
        onboarding.save(onboarding.record_brain(state, resolved))
        state = onboarding.load()
        model = resolved["model"]
    if resolved["kind"] == "stub":
        reason = resolved.get("reason") or "no model is installed"
        fix = brain_mod.fix_command(resolved)
        yield _sse("error", {"message": f"No model can answer yet — {reason}.", "fix": fix, "model": model})
        onboarding.save(onboarding.record_check(state, ok=False, model=model, reason=reason))
        yield _sse("done", {"ok": False, "reason": reason})
        return
    if resolved.get("reachable") is False:
        reason = resolved.get("reason") or "the model is not reachable"
        yield _sse("error", {"message": f"{reason}.", "fix": brain_mod.fix_command(resolved), "model": model})
        onboarding.save(onboarding.record_check(state, ok=False, model=model, reason=reason))
        yield _sse("done", {"ok": False, "reason": reason})
        return

    yield _sse(
        "status",
        {
            "state": "loading",
            "model": resolved["name"],
            "pickup": brain_mod.pickup_line(resolved),
            "privacy": resolved.get("privacy") or "",
            "speed": brain_mod.speed_hint(resolved),
        },
    )

    messages = [
        {"role": "system", "content": SYSTEM.format(name=name)},
        {"role": "user", "content": text or FIRST_PROMPT},
    ]
    started = time.time()
    first_at: float | None = None
    parts: list[str] = []
    failure = ""
    try:
        from core.models import get_model_gateway

        llm = get_model_gateway().llm(model=resolved["model"])
        for delta in llm.chat_stream(messages):
            if not delta:
                continue
            if first_at is None:
                first_at = time.time()
                yield _sse("status", {"state": "streaming", "first_token_ms": int((first_at - started) * 1000)})
            parts.append(delta)
            yield _sse("token", {"text": delta})
    except Exception as exc:  # noqa: BLE001 - the person gets the reason, not a traceback
        failure = f"{type(exc).__name__}: {exc}"

    answer = "".join(parts).strip()
    if failure and not answer:
        yield _sse("error", {"message": f"The model did not answer — {failure}", "fix": brain_mod.fix_command(resolved)})
        onboarding.save(onboarding.record_check(state, ok=False, model=resolved["name"], reason=failure))
        yield _sse("done", {"ok": False, "reason": failure})
        return
    if not answer:
        reason = "the model returned nothing"
        yield _sse("error", {"message": f"No answer came back — {reason}.", "fix": brain_mod.fix_command(resolved)})
        onboarding.save(onboarding.record_check(state, ok=False, model=resolved["name"], reason=reason))
        yield _sse("done", {"ok": False, "reason": reason})
        return

    ms = int((first_at - started) * 1000) if first_at else None
    # The chain may have answered from a lower rung than the one resolution
    # planned (a busy free endpoint, a refused key). The name the person reads
    # is the one that actually produced the text, taken from the route the
    # transport recorded.
    route = getattr(llm, "last_route", None) or {}
    served = resolved
    if route.get("provider") and route.get("model"):
        served = brain_mod.served_brain(str(route["provider"]), str(route["model"]))
        served["tier"] = route.get("tier") or model_catalog.tier_of(served["model"])
    state = onboarding.load()
    onboarding.save(onboarding.record_check(state, ok=True, model=str(served.get("name") or resolved["name"]), ms=ms))
    yield _sse(
        "done",
        {
            "ok": True,
            "model": served.get("name") or resolved["name"],
            "ref": served.get("model") or resolved["model"],
            "pickup": brain_mod.pickup_line(served),
            "privacy": served.get("privacy") or "",
            "speed": brain_mod.speed_hint(served),
            "first_token_ms": ms,
            "complete": onboarding.is_complete(onboarding.load()),
        },
    )


@router.post("/api/v1/onboarding/hello")
async def hello(payload: dict[str, Any] | None = None):
    text = str((payload or {}).get("text") or "").strip() or FIRST_PROMPT
    return StreamingResponse(
        _answer_stream(text),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# -- helpers ----------------------------------------------------------------


def _store_key(env_key: str, value: str) -> dict[str, Any]:
    """Write one key into the project ``.env``, preserving every other line."""
    env_path = Path(__file__).resolve().parent.parent / ".env"
    try:
        existing = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    except OSError as exc:
        return {"ok": False, "error": f"could not read .env: {exc}"}
    out: list[str] = []
    replaced = False
    for line in existing:
        if line.strip().startswith(f"{env_key}="):
            out.append(f"{env_key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(f"{env_key}={value}")
    try:
        env_path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
        try:
            env_path.chmod(0o600)
        except OSError:
            pass
    except OSError as exc:
        return {"ok": False, "error": f"could not write .env: {exc}"}
    os.environ[env_key] = value
    return {"ok": True, "path": str(env_path), "stored": env_key}


def _warm_later(model: str) -> None:
    def run() -> None:
        try:
            brain_mod.warm(model)
        except Exception:  # noqa: BLE001 - warm-up is an optimisation, never a failure
            pass

    threading.Thread(target=run, daemon=True, name="rover-onboarding-warm").start()


def _log(line: str) -> None:
    with _prepare_lock:
        _prepare["log"].append(line)
        _prepare["log"] = _prepare["log"][-30:]
        _prepare["detail"] = line


def _start_prepare() -> None:
    """Start Ollama if needed and pull the smallest model, in the background."""
    with _prepare_lock:
        if _prepare.get("phase") == "running":
            return
        _prepare.update({"phase": "running", "detail": "checking your machine", "done": False, "ok": False, "log": []})
    threading.Thread(target=_prepare_worker, daemon=True, name="rover-onboarding-prepare").start()


def _prepare_worker() -> None:
    try:
        status = brain_mod.local_status()
        if not status["ollama"]["serving"]:
            if not status["ollama"]["installed"]:
                _log("Ollama is not installed. Install it from https://ollama.com/download, then press Check again.")
                with _prepare_lock:
                    _prepare.update({"phase": "needs_install", "done": True, "ok": False})
                return
            _log("starting Ollama")
            creationflags = 0x08000000 if sys.platform == "win32" else 0
            subprocess.Popen(  # noqa: S603 - fixed argv, the Ollama binary we just detected
                ["ollama", "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            for _ in range(30):
                time.sleep(1)
                if brain_mod.ollama_serving():
                    break
            else:
                _log("Ollama did not start within 30 seconds. Run 'ollama serve' yourself and press Check again.")
                with _prepare_lock:
                    _prepare.update({"phase": "failed", "done": True, "ok": False})
                return
            _log("Ollama is up")

        if brain_mod.ollama_models():
            # This worker only runs because a person asked for a local model, so
            # the local rung is allowed and is the only rung considered.
            resolved = brain_mod.resolve_brain(allow_local=True, only_local=True)
            if resolved["kind"] == "local":
                _warm_later(resolved["model"])
            _log(f"{resolved['name']} is already pulled")
            state = onboarding.load()
            onboarding.record_brain(state, resolved, chosen=resolved["kind"] == "local")
            onboarding.save(state)
            with _prepare_lock:
                _prepare.update({"phase": "done" if resolved["kind"] == "local" else "failed",
                                 "done": True, "ok": resolved["kind"] == "local"})
            return

        model = brain_mod.SMALLEST_LOCAL_MODEL
        _log(f"pulling {model} (about 1.3 GB, once)")
        proc = subprocess.Popen(  # noqa: S603 - fixed argv
            ["ollama", "pull", model],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line:
                _log(line[-160:])
        proc.wait()
        if proc.returncode != 0:
            _log(f"'ollama pull {model}' failed. Pull it yourself, then press Check again.")
            with _prepare_lock:
                _prepare.update({"phase": "failed", "done": True, "ok": False})
            return
        resolved = brain_mod.resolve_brain(allow_local=True, only_local=True)
        if resolved["kind"] == "local":
            _warm_later(resolved["model"])
            state = onboarding.load()
            onboarding.record_brain(state, resolved, chosen=True)
            onboarding.save(state)
            _log(f"{model} is ready")
            with _prepare_lock:
                _prepare.update({"phase": "done", "done": True, "ok": True})
            return
        _log(f"{model} was pulled but no local model can answer yet. Check Ollama, then press Check again.")
        with _prepare_lock:
            _prepare.update({"phase": "failed", "done": True, "ok": False})
    except Exception as exc:  # noqa: BLE001 - reported to the person, never raised
        _log(f"{type(exc).__name__}: {exc}")
        with _prepare_lock:
            _prepare.update({"phase": "failed", "done": True, "ok": False})


__all__ = ["router", "redirect_target", "state_payload"]
