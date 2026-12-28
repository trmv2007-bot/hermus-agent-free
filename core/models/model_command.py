"""Server-side `/model` command.

The Room's page implements `/model` itself (see `gateway/static/companion.js`).
This module gives the same command to every server-side entry point - `/command`,
the queued room/channel/voice turn handler - so listing models and switching the
default one does not depend on the browser page. It never reaches a model: it
reads the same canonical catalog and preference store the dashboard uses.
"""

from __future__ import annotations

from typing import Any

COMMAND = "/model"

HELP_TAIL = (
    "Use /model <name> to switch, /model <provider> to list one provider, "
    "or /model auto for the best available model."
)


def parse_model_command(text: Any) -> str | None:
    """Return the argument when `text` is a `/model` command, else None.

    An empty string means the bare `/model` listing. Anything whose first word
    is not exactly `/model` (case-insensitive) is not this command.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if parts[0].lower() != COMMAND:
        return None
    return parts[1].strip() if len(parts) > 1 else ""


def _norm(value: Any) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _ref(row: dict[str, Any]) -> str:
    return str(row.get("ref") or f"{row.get('provider') or 'provider'}/{row.get('id') or 'model'}")


def _id(row: dict[str, Any]) -> str:
    return str(row.get("id") or "/".join(str(row.get("ref") or "").split("/")[1:]))


def _rows(catalog: Any) -> list[dict[str, Any]]:
    if not isinstance(catalog, dict):
        return []
    rows = catalog.get("models")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _provider_names(rows: list[dict[str, Any]]) -> dict[str, str]:
    names: dict[str, str] = {}
    for row in rows:
        key = str(row.get("provider") or "other")
        if key not in names:
            names[key] = str(row.get("provider_name") or key)
    return names


def _pick(rows: list[dict[str, Any]], query: str) -> dict[str, Any]:
    """Match a query to one row, or return the tied best candidates."""
    ql = query.lower()
    qn = _norm(query)
    exact = [row for row in rows if str(row.get("ref") or "").lower() == ql]
    if len(exact) == 1:
        return {"hit": exact[0]}
    if not qn:
        return {"matches": []}
    ranked: list[tuple[int, str, dict[str, Any]]] = []
    for row in rows:
        rid = _norm(_id(row))
        rbare = _norm(str(row.get("ref") or "").split("/")[-1])
        rref = _norm(row.get("ref") or "")
        score = 0
        if rid == qn or rbare == qn or rref == qn:
            score = 4
        elif rid.startswith(qn) or rbare.startswith(qn) or rref.startswith(qn):
            score = 3
        elif qn in rid or qn in rref:
            score = 2
        if score:
            ranked.append((score, _ref(row), row))
    if not ranked:
        return {"matches": []}
    ranked.sort(key=lambda item: (-item[0], item[1]))
    best = ranked[0][0]
    top = [row for score, _ref_text, row in ranked if score == best]
    if len(top) == 1:
        return {"hit": top[0]}
    return {"matches": top}


def _current_text(selected: Any, effective: Any = None) -> str:
    """Configured default, plus what is actually answering when known."""
    configured = ""
    answering = ""
    if isinstance(effective, dict):
        conf = effective.get("configured")
        ans = effective.get("answering")
        if isinstance(conf, dict):
            configured = str(conf.get("ref") or "")
        if isinstance(ans, dict):
            answering = str(ans.get("ref") or "")
    if not configured and isinstance(selected, dict):
        selections = selected.get("selections")
        if isinstance(selections, dict):
            configured = str(selections.get("default") or "")
    if not configured or configured.lower() == "auto":
        return "Auto" + (f" ({answering})" if answering else "")
    if answering and answering != configured:
        return f"{configured} (backup answering: {answering})"
    return configured


def _effective_payload() -> dict[str, Any]:
    try:
        from gateway.routes_onboarding import effective_model_payload

        payload = effective_model_payload()
        return payload if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001 - the listing still answers without it
        return {}


def _list_rows(rows: list[dict[str, Any]], title: str) -> str:
    shown = [
        _ref(row) + (" (offline)" if row.get("reachable") is False else "")
        for row in rows[:20]
    ]
    more = ""
    if len(rows) > len(shown):
        more = f"\n...and {len(rows) - len(shown)} more - type a more specific name."
    return title + "\n" + "\n".join(shown) + more


def _switch(gateway, ref: str, label: str | None = None) -> dict[str, Any]:
    label = label or ref
    try:
        result = gateway.select_preference("default", ref)
    except ValueError as exc:
        return {
            "ok": False,
            "changed": False,
            "model": ref,
            "message": f"Could not switch to {label}: {exc}.",
        }
    except Exception as exc:  # noqa: BLE001 - report, never crash the turn
        return {
            "ok": False,
            "changed": False,
            "model": ref,
            "message": f"Could not switch to {label}: {type(exc).__name__}: {exc}.",
        }
    saved = str(result.get("model") or ref)
    try:
        from gateway.routes_onboarding import mirror_default_selection

        mirror_default_selection(saved)
    except Exception:  # noqa: BLE001 - the preference itself is already saved
        pass
    return {
        "ok": True,
        "changed": True,
        "model": saved,
        "message": f"Switched to {label}. The next turn uses it.",
    }


def _no_models(ok: bool) -> dict[str, Any]:
    if ok:
        message = "No models are available from the configured providers right now."
    else:
        message = "Could not load the model list. Check that the gateway is running, then try /model again."
    return {"ok": bool(ok), "changed": False, "model": "", "message": message}


def handle_model_command(text: Any, *, gateway=None) -> dict[str, Any] | None:
    """Answer `/model [name|provider|auto]` without calling a model.

    Returns None when `text` is not a `/model` command. The dict always carries
    a human `message`; `changed` says whether the default preference was saved.
    """
    arg = parse_model_command(text)
    if arg is None:
        return None
    if gateway is None:
        from . import get_model_gateway

        gateway = get_model_gateway()
    raw = arg
    if not raw or raw.lower() == "list":
        try:
            catalog = gateway.catalog(probe=True, refresh=True)
            ok = True
        except Exception:  # noqa: BLE001 - a dead catalog is an answer, not a crash
            catalog, ok = {}, False
        rows = _rows(catalog)
        if not rows:
            return _no_models(ok)
        try:
            selected = gateway.selected_models()
        except Exception:  # noqa: BLE001
            selected = {}
        providers: dict[str, int] = {}
        for row in rows:
            key = str(row.get("provider") or "other")
            providers[key] = providers.get(key, 0) + 1
        names = sorted(providers)
        by_provider = ", ".join(f"{name} ({providers[name]})" for name in names)
        current = _current_text(selected, _effective_payload())
        message = (
            f"{len(rows)} models from {len(names)} "
            f"{'provider' if len(names) == 1 else 'providers'}. "
            f"Now answering: {current}.\n"
            f"Providers: {by_provider}.\n"
            f"{HELP_TAIL}"
        )
        return {"ok": True, "changed": False, "model": "", "message": message}

    if raw.lower() in ("auto", "reset"):
        return _switch(gateway, "auto", "Auto (best available model)")

    try:
        catalog = gateway.catalog(probe=True, refresh=True)
        ok = True
    except Exception:  # noqa: BLE001
        catalog, ok = {}, False
    rows = _rows(catalog)
    if not rows:
        return _no_models(ok)

    qn = _norm(raw)
    provider_names = _provider_names(rows)
    prov_keys = [
        key
        for key, display in provider_names.items()
        if key.lower() == raw.lower() or _norm(key) == qn or _norm(display) == qn
    ]
    if len(prov_keys) == 1:
        own = [row for row in rows if str(row.get("provider") or "other") == prov_keys[0]]
        if len(own) == 1:
            return _switch(gateway, _ref(own[0]))
        return {
            "ok": True,
            "changed": False,
            "model": "",
            "message": _list_rows(own, f"{prov_keys[0]} has {len(own)} models:"),
        }

    found = _pick(rows, raw)
    if found.get("hit") is not None:
        return _switch(gateway, _ref(found["hit"]))
    matches = found.get("matches") or []
    if matches:
        shown = [_ref(row) for row in matches[:12]]
        extra = f"\n...and {len(matches) - len(shown)} more." if len(matches) > len(shown) else ""
        return {
            "ok": True,
            "changed": False,
            "model": "",
            "message": (
                f'Several models match "{raw}". Pick one with the full name:\n'
                + "\n".join(shown)
                + extra
            ),
        }
    return {
        "ok": False,
        "changed": False,
        "model": "",
        "message": f'No available model matches "{raw}". Type /model to see what is available.',
    }


__all__ = ["COMMAND", "handle_model_command", "parse_model_command"]
