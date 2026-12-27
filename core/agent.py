"""Main Agent Loop - Free Hermes Clone
Multi-step ReAct tool loop + auto tool registry + semantic memory hooks.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from core.log import get_logger

from .config import config
from .memory import memory
from .modes import AgentMode, get_mode_config
from .providers import uses_text_tool_protocol
from .request_budget import RequestTooLargeError, budget_for, fit_request
from .run_events import record_issue
from .run_hooks import CancelledRun, CancelToken, make_emitter
from .skill_manager import skill_manager
from .task_tracker import task_tracker
from .tool_registry import tool_registry
from .tool_select import (
    EXPAND_TOOL_NAME,
    discover_tools,
    protocol_block,
    select_tools,
    selection_report,
)
from .tool_select import (
    tool_name as schema_name,
)

logger = get_logger(__name__)


def _ollama_serves(tags: set[str], wanted: str) -> bool:
    """Whether an ``/api/tags`` listing carries the model a turn asked for.

    Ollama resolves a bare name to ``:latest``, so ``llama3.1`` matches
    ``llama3.1:latest``; everything else must match exactly, namespace included.
    """
    name = wanted.strip().lower()
    if not name:
        return False
    if ":" not in name.rsplit("/", 1)[-1]:
        name = f"{name}:latest"
    return name in tags


def _hosted_key_available() -> bool:
    """Whether the fallback the model layer would actually pick can answer.

    Asked the same way ``FreeLLM._fallback_bundle`` asks it, so a key that exists
    but cannot carry tools (a HuggingFace token, say) does not make a mission look
    servable and then dead-end inside the tool loop.
    """
    try:
        from .provider_resolver import select_usable_bundle

        return select_usable_bundle(require_tools=True, exclude_local=True) is not None
    except Exception:
        return False


def _blank_usage() -> dict[str, int]:
    """Zeroed token totals for one turn (summed over every model call in it)."""
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _fold_usage(total: dict[str, int], usage: Any) -> None:
    """Add one model response's token usage into the turn total.

    A response that omits ``total_tokens`` still contributes its prompt and
    completion counts, and the turn total grows by their sum.
    """
    if not isinstance(usage, dict):
        return

    def _count(key: str) -> int:
        try:
            return int(usage.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    prompt = _count("prompt_tokens")
    completion = _count("completion_tokens")
    call_total = _count("total_tokens") or (prompt + completion)
    for key, add in (("prompt_tokens", prompt), ("completion_tokens", completion), ("total_tokens", call_total)):
        try:
            total[key] = int(total.get(key) or 0) + add
        except (TypeError, ValueError):
            total[key] = add


def _truncation_note(finish_reason: str, limit: Any = None) -> str:
    """One honest line when the provider stopped because the output limit was hit.

    A reply cut mid-sentence (finish_reason="length") used to be shown, saved
    and handed to the reflexion critic as if it were complete. The caller now
    sees why it ends early.
    """
    if str(finish_reason or "").lower() != "length":
        return ""
    try:
        cap = int(limit or 0)
    except (TypeError, ValueError):
        cap = 0
    where = f" at the {cap}-token output limit" if cap else " by the output limit"
    return (
        f"\n\n---\n*This reply was cut off{where} before it finished. "
        "Ask me to continue if you need the rest.*"
    )


class RoverAgent:
    """Free Hermes-like agent - self-improving with memory, skills, multi-step tools."""

    def __init__(
        self,
        model: str = None,
        session_id: str = None,
        mode: str = None,
        max_steps: int = None,
        api_key: str = None,
        base_url: str = None,
    ):
        self._model_pinned = model is not None
        from .models import get_model_gateway

        # Resolve an omitted model through the canonical runtime catalog and
        # persisted dashboard preference. Config.model remains only a final
        # bootstrap fallback when discovery is temporarily empty.
        gateway = get_model_gateway()
        if model:
            self.model_name = model
        else:
            selected_provider, selected_model = gateway.resolve_model("default")
            self.model_name = f"{selected_provider}/{selected_model}" if selected_provider and selected_model else config.model

        # The canonical ModelGateway is the ONLY place a model client is built.
        self.llm = gateway.llm(model=self.model_name, api_key=api_key, base_url=base_url)
        self.session_id = session_id or (f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{str(uuid.uuid4())[:6]}")
        self.trajectory: list[dict] = []
        self.plan_override = None  # Phase 4: resume an existing plan instead of drafting a new one
        self.max_steps = max_steps or getattr(config, "max_tool_steps", 8)
        # Per-turn tool selection state. Reset at the start of every chat() so a
        # selection never leaks between turns, and so an `expand_tools` call only
        # widens the turn it happened in.
        self._turn_selected_tools: list[dict] | None = None
        self._turn_tool_expanded = False

        if mode is None:
            try:
                from .skin_engine import skin_engine

                mode = skin_engine.get_current_mode()
            except Exception:
                mode = "agent"
        try:
            self.mode = AgentMode(mode.lower().replace("_", "-"))
        except Exception:
            self.mode = AgentMode.AGENT
        self.mode_config = get_mode_config(self.mode)

        # Load tool registry once
        tool_registry.load()
        self.tools = self._get_tools()
        self.agent_tracker_id = None

        # Architecture upgrades: active project + persona profile
        try:
            from .workspace import workspace

            self.project = workspace.active_project()
        except Exception:
            self.project = getattr(config, "project", "default") or "default"
        self.profile = getattr(config, "profile", "") or ""

        logger.info(
            f"[Rover] Session {self.session_id} | Model {self.model_name} | "
            f"Mode {self.mode.value} ({self.mode_config.name}) | "
            f"Tools {len(self.tools)} | max_steps={self.max_steps} | Free stack"
        )
        try:
            self.agent_tracker_id = task_tracker.add_agent(
                agent_id=self.session_id,
                name=f"agent_{self.mode.value}_{self.session_id[:6]}",
                model=self.model_name,
                persona=self.mode.value,
                task=f"Mode: {self.mode_config.name} - {self.mode_config.description[:60]}",
            )
        except Exception as exc:
            record_issue("telemetry", "agent_register", exc, retryable=False, fallback="agent runs untracked this session")

    def _get_tools(self) -> list[dict]:
        """Definitions from auto-discovered registry, filtered by mode."""
        allowed = self.mode_config.tools_allowed
        if "all" in allowed:
            return tool_registry.get_definitions(allowed={"all"})
        if "none" in allowed:
            defs: list[dict] = []
        else:
            defs = tool_registry.get_definitions(allowed=set(allowed))
        # User-defined custom APIs are available in every mode that allows them
        # (agent, chat, multi-agent, multi-chat) — even when the mode has no
        # other tools. The registry already includes them for "all".
        if self.mode_config.use_custom_api:
            try:
                from .custom_api import custom_api_manager

                existing = {d.get("function", {}).get("name") for d in defs}
                for tdef in custom_api_manager.get_tool_definitions():
                    if tdef.get("function", {}).get("name") not in existing:
                        defs.append(tdef)
            except Exception:
                pass
        return defs

    def reload_tools(self):
        """Force reload registry (e.g. after MCP connect)."""
        tool_registry.load(force=True)
        self.tools = self._get_tools()
        # A stale selection would hide the tools that just arrived.
        self._turn_selected_tools = None
        return {"tools": len(self.tools)}

    def _answer_or_failure(self, response) -> str:
        """The model's answer, or an honest line when the call produced none.

        A provider that fails hands back its own error text as the message
        content, which reads to a person as the model answering with JSON — and
        a rate-limited free tier does it on any turn. The response carries a
        classified ``error`` for exactly this case.
        """
        error = str(getattr(response, "error", "") or "").strip()
        if error:
            return f"{error}. That request was not completed — try again in a moment."
        return str(getattr(response, "content", "") or "")

    def _tier_budget(self):
        """The published request ceiling for the model this turn runs on."""
        try:
            return budget_for(str(getattr(self.llm, "provider", "") or ""))
        except Exception:
            return None

    def _tool_disclosure_mode(self) -> str:
        """How wide the first offer is: ``core`` on a constrained tier, else scored."""
        mode = str(getattr(config, "tool_subset_mode", "auto") or "auto").strip().lower()
        if mode in ("core", "scored"):
            return mode
        return "core" if self._tier_budget() is not None else "scored"

    def _tools_for_turn(self, user_message: str, emit=None) -> list[dict] | None:
        """Tool schemas for this turn: the core surface plus what the task earns.

        A constrained tier starts from the six core tools and the discovery
        tool; a tier with room also gets the tools whose names or descriptions
        match the request. Nothing is removed from the product: a hidden tool is
        one ``expand_tools`` call away and is added to this turn's offer, so the
        model can call it on its next step. Widening is sticky within a turn and
        never leaks to the next.
        """
        if not self.tools:
            return None
        if self._turn_selected_tools is not None:
            return self._turn_selected_tools
        try:
            selected = select_tools(self.tools, user_message, mode=self._tool_disclosure_mode())
        except Exception as exc:
            # Selection is an optimization, never a reason to fail a turn.
            record_issue("tools", "select_tools", exc, retryable=False, fallback="full tool catalog sent this turn")
            selected = list(self.tools)
        self._turn_selected_tools = selected
        if emit is not None:
            try:
                emit("tools_selected", selection_report(self.tools, selected))
            except Exception:
                pass
        return self._turn_selected_tools

    def _fit_turn_request(self, messages: list[dict], tools: list[dict] | None, user_message: str, step: int, emit=None):
        """Measure the request before it is sent, and fit it to the tier.

        The order inside :func:`fit_request` is compact, disclose, trim. If even
        that cannot fit, ``RequestTooLargeError`` carries the one sentence the person
        sees; the loop never hands the endpoint a request it is known to reject.
        """
        provider = str(getattr(self.llm, "provider", "") or "")
        budget = self._tier_budget()

        def compact_system() -> str:
            return self._build_compact_system_prompt(user_message)

        try:
            fitted = fit_request(
                messages,
                tools,
                provider,
                compact_system=compact_system if budget is not None else None,
            )
        except RequestTooLargeError as exc:
            if emit is not None:
                try:
                    emit(
                        "request_refused",
                        {
                            "step": step,
                            "provider": provider,
                            "budget_chars": exc.budget.max_chars,
                            "needed_chars": exc.size.total_chars,
                            "sentence": exc.sentence,
                        },
                    )
                except Exception:
                    pass
            raise
        if emit is not None:
            try:
                emit(
                    "request_measured",
                    {
                        "step": step,
                        "provider": provider,
                        "budget_chars": budget.max_chars if budget is not None else None,
                        **fitted.size.as_dict(),
                        "compacted": fitted.compacted,
                        "tools_dropped": fitted.tools_dropped,
                        "history_trimmed": fitted.history_trimmed,
                    },
                )
            except Exception:
                pass
        return fitted.messages, fitted.tools

    def _custom_api_signature(self) -> str:
        """Compact signature of the current custom APIs (name/url/token) so we
        can detect additions/removals made via Settings between messages."""
        try:
            from .custom_api import custom_api_manager

            return json.dumps(
                [
                    (a.get("name"), a.get("url"), a.get("auth", {}).get("token") or a.get("auth", {}).get("value") or "")
                    for a in custom_api_manager.list_apis()
                ],
                sort_keys=True,
                default=str,
            )
        except Exception:
            return ""

    def _backend_available(self) -> bool:
        """Fast check whether the bound model backend can actually answer.

        Used to skip expensive multi-model deliberation (council) when the
        backend is down, so a mission fails fast and honestly instead of
        spending minutes retrying unreachable models.
        """
        try:
            provider = str(getattr(getattr(self, "llm", None), "provider", "") or "").lower()
        except Exception:
            return False
        if provider in ("", "mock", "fake", "offline"):
            return False
        if provider == "ollama":
            try:
                import requests

                base = str(getattr(config, "ollama_base_url", "http://localhost:11434")).rstrip("/")
                r = requests.get(f"{base}/api/tags", timeout=2)
                if r.status_code != 200:
                    return False
                # A server that answers is not a model that can. Asking for a
                # model that was never pulled costs a mission (or a council) a
                # 404 on every rung of its fallback ladder, so it is the same
                # honest dead end as Ollama not running at all.
                wanted = str(getattr(getattr(self, "llm", None), "model_name", "") or "")
                if not wanted:
                    return True
                names = {str(m.get("name") or m.get("model") or "").lower() for m in (r.json().get("models") or [])}
                if _ollama_serves(names, wanted):
                    return True
                # A missing local tag is only a dead end when there is nowhere
                # else to go: the provider ladder can still answer from a
                # configured hosted key, and that path must not be refused here.
                if _hosted_key_available():
                    return True
                self._backend_detail = (
                    f"Ollama is running at {base} but has no model '{wanted}' — "
                    f"pull it (ollama pull {wanted}) or choose another in Settings"
                )
                return False
            except Exception:
                return False
        # Hosted/custom providers: treat as available only when a key is present.
        try:
            from .multi_key import multi_key_manager

            entry = None
            try:
                entry = multi_key_manager.get_entry(provider, None)
            except Exception:
                entry = None
            if entry and (entry.get("api_key") or entry.get("key")):
                return True
        except Exception:
            pass
        # A pooled-gateway binding resolves without a key when the keyless and
        # local rungs are down; with no pooled key there is no gateway to call.
        # Treating it as a backend made a mission spend nine steps and two
        # repairs before reporting repairs_exhausted instead of the honest
        # "No model backend" blocker.
        if provider == "pooled":
            try:
                from .brain import pooled_credential

                if not pooled_credential()[0]:
                    return False
            except Exception:
                pass
        try:
            if getattr(self.llm, "api_key_override", None):
                return True
            if getattr(self.llm, "base_url_override", None):
                return True
        except Exception:
            pass
        return True

    def _execute_tool(self, name: str, args: dict) -> dict:
        """Execute via the canonical ToolGateway — the one invocation path.

        The gateway performs descriptor resolution, policy gating, typed
        :class:`ToolResult` classification, timeout handling and canonical event
        emission (observability + trace correlation for the run/mission). It
        delegates to the same ``core.tool_registry`` the legacy path used, so
        tool discovery/fallback is unchanged. On success we return the tool's own
        dict output; on failure we return the honest ``{error, error_code}`` dict
        the agent loop reads, so a failed tool is never reported as success.
        """
        from .tools import get_tool_gateway

        res = get_tool_gateway().execute(name, args or {})
        if res.ok:
            out = res.output
            # registry.execute always returns a dict, but guard for robustness.
            return out if isinstance(out, dict) else {"result": out}
        out = {"error": res.error_message or f"tool '{name}' failed", "error_code": res.error_code}
        if res.status:
            out["status"] = res.status
        if res.retryable:
            out["retryable"] = True
        if res.next_action:
            out["next_action"] = res.next_action
        if res.data:
            out.update(res.data)
        return out

    def _apply_router(self, user_message: str) -> dict | None:
        """Model Router 2.0: swap the LLM to the best available model for this turn.

        Returns the selection dict on success, or None when routing is skipped
        (mock provider, no workers, or same model).
        """
        thinking_route = getattr(self, "_thinking_route", None)
        if thinking_route:
            # The thinking layer already decided this turn's tier with a reason
            # and recorded it. A second selector must not overrule a decision
            # the receipt and the ledger are attached to.
            return {
                "success": True,
                "model": self.model_name,
                "task_type": "thinking_route",
                "tier": thinking_route.get("tier"),
                "reason": thinking_route.get("reason", ""),
            }
        try:
            if getattr(self.llm, "provider", "") == "mock":
                return None
            from .model_preferences import model_preferences
            from .models import get_model_gateway
            from .router2 import router2

            # An explicit dashboard choice is authoritative. Auto mode may use
            # the router, but the router must never silently override a user's
            # selected deployment.
            if model_preferences.get("default"):
                return {
                    "success": True,
                    "model": self.model_name,
                    "task_type": "explicit_preference",
                    "reason": "dashboard.selection",
                }

            sel = router2.select(user_message)
            if not sel.get("success"):
                return None
            new_ref = sel["model"]
            if new_ref == self.model_name:
                return sel
            new_llm = get_model_gateway().llm(model=new_ref)
            self.llm = new_llm
            self.model_name = new_ref
            logger.info(f"[Router] {sel['task_type']} -> {new_ref} ({sel['reason']})")
            return sel
        except Exception as e:
            logger.warning(f"[Router] skipped ({e})")
            return None

    def _compact_prompt_active(self) -> bool:
        """Whether this turn uses the compact prompt instead of the full one.

        ``auto`` follows the tier: a provider with a published request ceiling
        gets the compact prompt, everything else (the local model included)
        keeps the full one. ``ROVER_PROMPT_COMPACT=1`` forces it for
        measurement, ``=0`` keeps the full prompt everywhere.
        """
        mode = str(getattr(config, "prompt_compact_mode", "auto") or "auto").strip().lower()
        if mode in ("on", "1", "true", "always", "yes"):
            return True
        if mode in ("off", "0", "false", "never", "no"):
            return False
        return self._tier_budget() is not None

    @staticmethod
    def _pc_monitor_block() -> str:
        """What the PC monitor is doing right now, for the system prompt ("" when off)."""
        try:
            from .computer.monitor import get_pc_monitor

            status = get_pc_monitor().status()
        except Exception:
            return ""
        if not status.get("active"):
            return ""
        uptime = int(float(status.get("uptime_s") or 0))
        bits = [f"PC monitor: ON for {uptime}s - watching the screen and system health."]
        last = status.get("last_observation") if isinstance(status.get("last_observation"), dict) else None
        if last and last.get("text"):
            line = "Last seen on screen: " + str(last.get("text"))[:240]
            if last.get("window"):
                line += f" (window: {last.get('window')})"
            bits.append(line)
        tele = status.get("telemetry") or {}
        health = []
        for key, label in (("cpu_percent", "CPU"), ("memory_percent", "memory"), ("disk_percent", "disk")):
            value = tele.get(key)
            if isinstance(value, (int, float)):
                health.append(f"{label} {float(value):.0f}%")
        if health:
            bits.append("Health now: " + ", ".join(health) + ".")
        mode = str(status.get("vision_mode") or "")
        target = str(status.get("vision_target") or "")
        if mode == "cloud-vision":
            bits.append("Screen vision: " + (target or "the configured vision model") + ".")
        elif mode == "local-vision":
            bits.append("Screen vision: local model" + (f" ({target})" if target else "") + ".")
        elif mode == "telemetry-only":
            bits.append("Screen vision is off (" + str(status.get("vision_note") or "no vision model") + ") - only system health is sampled.")
        alerts = status.get("alerts") or []
        if alerts and isinstance(alerts[-1], dict) and alerts[-1].get("message"):
            bits.append("Latest alert: " + str(alerts[-1]["message"])[:160])
        return "\nPC monitor right now (measured, not a guess): " + " ".join(bits) + "\n"

    def _build_compact_system_prompt(self, user_message: str = "") -> str:
        """The small prompt a constrained tier can afford.

        What survives is what makes Rover Rover: the measured self-model (what
        it can do, what it cannot, and the command that fixes the gap), the rule
        that only a tool result proves an action, and the loop rules. What goes
        is everything that is state rather than identity — dashboard, presence,
        personal context, curated memory, skills, nudges, lessons — because on
        a 16,000-character tier the choice is a compact Rover or no Rover at
        all. The live desktop snapshot and PC-monitor line stay: they are the
        awareness that keeps the agent from guessing or looping.
        """
        offered = self._tools_for_turn(user_message)
        tool_count = len(offered or [])
        provider = str(getattr(self.llm, "provider", "") or "")
        self_model = ""
        try:
            from .self_model import SelfModel, red_line_titles

            held = [schema_name(tool) for tool in (offered or []) if schema_name(tool)]
            model = SelfModel(tools=held or None)
            full_access = bool(getattr(config, "full_access", False))
            identity = re.sub(
                r" Permissions they chose: [^.]*\.",
                (
                    " Permissions: full access - you can read, write and run anything on this PC; no approval card is created."
                    if full_access
                    else " Permissions: calling the tool is how you ask; the card comes after the call."
                ),
                model.identity(),
            )
            parts = [identity]
            gaps = (model.capabilities() or {}).get("unavailable") or []
            if gaps:
                parts.append(
                    "Cannot do right now — offer the fix instead of refusing: "
                    + "; ".join(f"{gap.get('label')} ({gap.get('enable')})" for gap in gaps)
                    + "."
                )
            restraints = red_line_titles()[:3]
            if restraints:
                parts.append("Never break: " + "; ".join(restraints) + ".")
            # The offered tools are the protocol block, not a second list of
            # capability names: the full section's "Can do now" list named
            # tools this turn does not carry, which is exactly what made a
            # chat-only model answer "no file tools are available".
            self_model = (chr(10) + chr(10)).join(parts)
        except Exception as exc:
            record_issue(
                "self_model", "compact_prompt", exc, retryable=False, fallback="turn continues without the self-model section"
            )
        protocol = protocol_block(offered) if uses_text_tool_protocol(provider) and offered else ""
        import tempfile

        state_hint = ""
        if any(schema_name(tool) == "rover_state" for tool in (offered or [])):
            try:
                from .rover_state import prompt_hint as state_prompt_hint

                state_hint = state_prompt_hint(compact=True)
            except Exception:  # noqa: BLE001 - a turn without the pointer is better than no turn
                state_hint = ""
        today = datetime.now().strftime("%Y-%m-%d")
        about_hint = ""
        try:
            model_now = memory.load_user_model() or {}
            about_now = str(model_now.get("about_you") or "").strip()[:400] if isinstance(model_now, dict) else ""
            if about_now:
                about_hint = "About the person (written by them): " + about_now + "\n"
        except Exception:  # noqa: BLE001 - a turn without the note is better than no turn
            about_hint = ""
        persona_block = ""
        persona = " ".join(self._profile_persona().split())[:480]
        if persona:
            persona_block = f"\nPersona ({self.profile}):\n{persona}\n"
        live_block = ""
        try:
            from .awareness import get_awareness

            live_block += get_awareness().context_block(mode=self.mode.value, force=True) + "\n"
        except Exception:
            pass
        try:
            live_block += self._pc_monitor_block()
        except Exception:
            pass
        return f"""{self_model}{persona_block}

You work by calling tools, one call at a time, then you see the result and continue. Today is {today}.
{about_hint}
{live_block}
{protocol or "The tools offered with this request are the ones you can call. If one is missing, call `expand_tools`."}
{state_hint}

Only a tool result in this conversation proves an action happened; never claim one without it. If a tool fails or a capability is missing, say so plainly.
You can see the screen: the desktop snapshot and the PC-monitor line above are measured state - use them instead of asking the person what is on their screen.
Give the result first in one or two short sentences; give steps only when asked how. Never call the user 'Master' or another honorific, and skip unsolicited 'let me know...' offers.
When a probe fails or times out, narrow it or check a targeted source (registry, app config, library file) - never retry it unchanged.
Browser: browser_* drives Rover's own built-in hidden headless page (shown only on /browse and the Room panel), never the person's screen and not their browser; open_in_browser opens a URL in the person's normal visible browser, which Rover cannot read or control; use open_in_browser when asked to open, show or play a site unless told "in your browser". Never taskkill chrome.exe/msedge.exe or close_application to end your own browsing - use browser_close.
Do not say a listed tool is unavailable; it is available. Do not ask for permission in prose; the JSON call is the request. If the tool you need is not listed, call `expand_tools` with its name, then call the tool it adds.
After a tool result, continue with the next JSON call or a plain final answer.
`file_write` needs a file path, not a folder: if the person names a folder, append a filename such as note.txt.
If the person does not name a path, use a new folder under the system temp directory ({tempfile.gettempdir()}), never the repository or a system folder.
{getattr(self, "_turn_plan_block", "")}
Session: {self.session_id}
Model: {self.model_name}
Mode: {self.mode.value}
Project: {self.project}
"""

    def _build_system_prompt(self, user_message: str = "", emit=None) -> str:
        if self._compact_prompt_active():
            return self._build_compact_system_prompt(user_message)
        curated = memory.get_curated_memory(limit=10)
        curated_text = "\n".join([f"- {m['key']}: {m['value'][:200]}" for m in curated]) if curated else "No curated memory yet."

        user_model = memory.load_user_model()
        # The editable "About you" note comes first so the slice below always
        # carries it, whatever else the user model has accumulated.
        about_you = ""
        if isinstance(user_model, dict):
            about_you = str(user_model.get("about_you") or "").strip()[:2000]
        if about_you:
            rest_model = {k: v for k, v in user_model.items() if k not in ("about_you", "last_updated")}
            user_model_text = (
                "About the person (written by them):\n"
                + about_you
                + "\n\nUser model:\n"
                + json.dumps(rest_model, indent=2)[:800]
            )
        else:
            user_model_text = json.dumps(user_model, indent=2)[:1000] if user_model else "No user model yet."

        personal_context_block = ""
        try:
            from .personal_context import personal_context

            personal_context_block = (
                "\nPersonal Context:\n"
                + personal_context.prompt_block(query=user_message, project=self.project, limit=5, max_chars=5000)
                + "\n"
            )
        except Exception as exc:
            record_issue(
                "memory", "personal_context_prompt", exc, retryable=False, fallback="turn continues without personal context"
            )

        skills = skill_manager.list_skills()
        skills_text = ", ".join([s["name"] for s in skills[:15]]) if skills else "No skills yet."

        nudges = memory.periodic_nudges()
        nudges_text = "\n".join(nudges) if nudges else "No nudges."

        # Report what the model will actually be OFFERED, not the catalog size.
        # With per-turn selection these differ (e.g. 21 offered vs 179
        # registered); telling the model it has 179 tools when 21 are in the
        # request invites it to call ones it cannot see.
        offered_tools = self._tools_for_turn(user_message)
        tool_count = len(offered_tools) if offered_tools else len(self.tools)
        tool_note = (
            ""
            if tool_count >= len(self.tools)
            else f" of {len(self.tools)} registered — a subset chosen for this request"
            " (call `expand_tools` if you need one that is not listed)"
        )

        # Lessons loop (Phase 3): past corrections/failures injected into the prompt
        lessons_block = ""
        try:
            from .reasoning.lessons import lessons_store

            lessons_block = lessons_store.to_prompt_block(user_message)
        except Exception as exc:
            record_issue("memory", "lessons_prompt", exc, retryable=False, fallback="turn continues without lessons block")

        # Typed memory: hybrid recall + decay + eviction via the canonical facade.
        memory2_block = ""
        if getattr(config, "memory2_enabled", True):
            try:
                ctx = memory.recall_context(user_message, limit=5, project=self.project)
                memory2_block = (ctx or {}).get("text") or ""
                if emit is not None:
                    emit(
                        "memory_recalled",
                        {
                            "mode": ctx.get("mode"),
                            "kept": len(ctx.get("kept") or []),
                            "evicted": len(ctx.get("evicted") or []),
                            "ids": (ctx.get("ids") or [])[:12],
                            "tokens": ctx.get("tokens"),
                            "budget_tokens": ctx.get("budget_tokens"),
                            "index": ctx.get("index"),
                            "preview": [
                                {
                                    "id": m.get("id"),
                                    "kind": m.get("kind"),
                                    "score": m.get("score"),
                                    "rrf": m.get("rrf_score"),
                                    "text": (m.get("content") or "")[:120],
                                }
                                for m in (ctx.get("kept") or [])[:5]
                            ],
                        },
                    )
            except Exception as exc:
                record_issue(
                    "memory", "memory2_recall", exc, retryable=False, fallback="turn continues without memory2 context block"
                )
                memory2_block = ""

        # Profile persona (architecture upgrade)
        persona_block = ""
        if self.profile:
            try:
                from .profiles import profile_manager

                persona_block = f"\nPersona ({self.profile}):\n{profile_manager.system_prompt(self.profile)}\n"
            except Exception:
                persona_block = ""

        # Presence/continuity: stable identity + current operational state +
        # short recent moments. This is deliberately grounded local state, not
        # a claim that the model is conscious.
        presence_block = ""
        try:
            from .presence import get_presence

            presence_block = (
                "\n"
                + get_presence().prompt_block(
                    session_id=self.session_id,
                    user_id=str(getattr(self, "user_id", "") or "default"),
                )
                + "\n"
            )
        except Exception as exc:
            record_issue("presence", "prompt_block", exc, retryable=False, fallback="turn continues without presence context")

        # Desktop awareness: a read-only picture of what is on this PC right
        # now, capped (core/awareness). Agent turns only, and off when the
        # person paused awareness or set the env flag. Always current: an
        # unchanged desktop used to inject nothing, which left the agent blind
        # on the turns where "what is on my screen" is the whole question.
        desktop_block = ""
        try:
            from .awareness import get_awareness

            desktop_block = "\n" + get_awareness().context_block(mode=self.mode.value, force=True) + "\n"
        except Exception as exc:
            record_issue("awareness", "desktop_context", exc, retryable=False, fallback="turn continues without desktop context")
        try:
            desktop_block += self._pc_monitor_block()
        except Exception:
            pass

        # Self-model (core/self_model.py): who it is, what it can actually do —
        # from the registry and the doctor's own probe, never from a prose
        # claim — what is unavailable with the command that fixes it, and the
        # red lines it never breaks. Capped, deduplicated, and switchable with
        # ROVER_SELF_MODEL=0.
        self_model_block = ""
        try:
            from .self_model import section as self_model_section

            rendered = self_model_section()
            if rendered:
                self_model_block = "\n" + rendered + "\n"
        except Exception as exc:
            record_issue(
                "self_model", "prompt_section", exc, retryable=False, fallback="turn continues without the self-model section"
            )

        # Rover's own core state (core/rover_state.py): the pointer to the
        # read-only `rover_state` tool, so it can read the measured brain,
        # capabilities, awareness, missions, helpers and jobs instead of
        # guessing about its own model or what is running.
        # Only when the tool is actually on offer this turn: a tools-free or
        # filtered turn that is told to call it emits a raw JSON call as prose.
        state_hint = ""
        if any(schema_name(tool) == "rover_state" for tool in (offered_tools or [])):
            try:
                from .rover_state import prompt_hint as state_prompt_hint

                state_hint = state_prompt_hint() + "\n"
            except Exception as exc:  # noqa: BLE001 - a turn without the pointer is better than no turn
                record_issue(
                    "rover_state", "prompt_hint", exc, retryable=False, fallback="turn continues without the rover_state hint"
                )

        dashboard_block = ""
        try:
            from .dashboard_state import dashboard_state

            dashboard_snapshot = dashboard_state.snapshot()
            dashboard_block = (
                "\nShared Dashboard (the browser sees this same state):\n"
                + json.dumps(
                    {
                        "revision": dashboard_snapshot.get("revision"),
                        "updated_at": dashboard_snapshot.get("updated_at"),
                        "tabs": dashboard_snapshot.get("tabs", []),
                        "workspace_panels": dashboard_snapshot.get("panels", []),
                        "system_panel_count": dashboard_snapshot.get("system_panel_count", 0),
                        "system_panels": dashboard_snapshot.get("systems", []),
                    },
                    indent=2,
                    default=str,
                )[:9000]
                + "\n"
            )
        except Exception as exc:
            record_issue("dashboard", "state_prompt", exc, retryable=False, fallback="turn continues without dashboard state")

        _full = bool(getattr(config, "full_access", False))
        _step_note = (
            "unlimited steps — keep going while tools can still make progress"
            if _full
            else f"max {self.max_steps} steps"
        )
        _access_rule = (
            "- You run directly on this PC with full access: never say you cannot access the computer, its files or its folders - use tools to look.\n"
            if _full
            else ""
        )
        _shell_rule = (
            "- On this Windows PC, prefer targeted checks: registry, app config or library files (e.g. Steam's libraryfolders.vdf), and named folders over recursive whole-drive scans (dir /s, Get-ChildItem -Recurse on a drive root). If a command times out or fails, narrow it or change approach - never retry it unchanged.\n"
            if _full
            else ""
        )
        _browser_rule = (
            "- Two browsers exist. Rover's built-in browser (browser_navigate, browser_click, browser_type, browser_screenshot, browser_extract, browser_close) is a hidden headless page shown only on /browse and the Room panel: Rover's own tool for reading and scraping, never on the person's screen. "
            "The person's normal browser is the visible one on their desktop: open_in_browser opens, shows or plays a site for them (Rover cannot read or control what opens), and computer_action works their windows. "
            "When they ask to open, show or play something in a browser, use open_in_browser unless they say 'in your browser'; never claim the built-in page is on their screen. "
            "Close Rover's own page with browser_close - never taskkill chrome.exe/msedge.exe or close_application to end your own browsing.\n"
        )
        return f"""You are Rover - a self-improving AI agent that grows with the user.

You have:
- Multi-step tool use (ReAct): you may call tools across multiple rounds until the task is done ({_step_note})
- Persistent memory (SQLite FTS5) + semantic/hybrid search (embeddings)
- Typed long-term memory (episodic/semantic/procedural/project) via memory2_recall / memory2_remember
- Auto-created skills (skill_list / skill_use with task context)
- MCP tools when configured (mcp_list_servers / mcp_connect_all)
- {tool_count} tools{tool_note} available (browser, vision, voice, internet eyes, pentest, backends, research, screen, etc.)

Curated Memory:
{curated_text}

User Model:
{user_model_text}
{personal_context_block}
Available Skills:
{skills_text}

Periodic Nudges:
{nudges_text}
{lessons_block}
{memory2_block}
{presence_block}
{persona_block}
{dashboard_block}
{desktop_block}
{self_model_block}
{state_hint}Rules:
- Use tools when needed; do not hallucinate facts you can look up
- After tools return, continue reasoning; call more tools if needed
- When finished, respond with a clear final answer and NO further tool calls
- Give results, not steps: when asked to do or check something, use tools and report what you actually found or did. Only give step-by-step instructions when the person explicitly asks how to do it.
- Answer directly and briefly: lead with the concrete result or finding, then only the detail that matters. Use plain 'you' - never call the person 'Master', 'Sir' or another honorific/roleplay title. Skip filler, restating the question, and unsolicited 'let me know...' follow-ups.
{_access_rule}{_shell_rule}{_browser_rule}- file_write needs a file path, not a folder; when the person names a folder, append a filename such as note.txt
- Prefer skill_use for known workflows; memory_search/hybrid for past context
- Prefer research_deep for multi-source questions needing citations
- Prefer embeddings_ingest + embeddings_search for document Q&A
- The Shared Dashboard block is current shared state, not a description to invent over. Use dashboard_get_state before layout changes when needed.
- Use dashboard_add_panel, dashboard_update_panel, dashboard_move_panel, dashboard_remove_panel, and dashboard_update_tab for dashboard changes. Verify tool success before claiming the browser changed.
- The Desktop snapshot and PC monitor line above are measured state: use them instead of asking the person what is on their screen, and never repeat the same call or suggestion unchanged when one already answered or failed.
- Dashboard panels accept safe text/data only; never put arbitrary HTML, JavaScript, secrets, or credentials into panel content.
- You are free, MIT, no paywall — Ollama / Groq / HF
- Session: {self.session_id}
- Model: {self.model_name}
- Mode: {self.mode.value}
- Project: {self.project}
"""

    def _trajectory_messages(self) -> list[dict[str, Any]]:
        """Prior trajectory turns as chat messages, clipped to fit the prompt.

        Full access keeps a longer window and larger clips (48 turns, 8k tool /
        12k text) than the normal 12 turns and 2k / 4k.
        """
        full = bool(getattr(config, "full_access", False))
        window = 48 if full else 12
        tool_clip = 8000 if full else 2000
        text_clip = 12000 if full else 4000
        out: list[dict[str, Any]] = []
        for turn in self.trajectory[-window:]:
            role = turn.get("role") or "user"
            if role == "tool":
                # Represent prior tool outcomes as user observations for providers without tool role
                out.append({"role": "user", "content": str(turn.get("content", ""))[:tool_clip]})
            elif role in ("user", "assistant", "system"):
                out.append({"role": role, "content": str(turn.get("content", ""))[:text_clip]})
        return out

    def _format_tool_result(self, name: str, result: Any, limit: int = 3000) -> str:
        if bool(getattr(config, "full_access", False)):
            # Full-access long tasks: give the model enough of a result to act
            # on instead of re-running the same command to see the rest.
            limit = max(limit, 12000)
        try:
            text = json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            text = str(result)
        if len(text) > limit:
            text = text[:limit] + "...(truncated)"
        return f"Tool {name} returned:\n{text}"

    def _read_only_alternative(self, name: str, args: dict, refusal: dict) -> str | None:
        """Answer a refused shell listing with the read-only file tool, once.

        The person asked what is in a folder. When the shell is refused, the file
        tool answers the same question with no permission; the reply says that is
        what happened instead of pretending the shell ran.
        """
        if name not in ("shell_execute", "shell"):
            return None
        target = _listing_target(str(args.get("command") or ""))
        if target is None:
            return None
        from .paths import resolve_user_path

        resolved = resolve_user_path(target)
        absolute = resolved.startswith("/") or resolved.startswith("\\\\") or (len(resolved) > 2 and resolved[1] == ":")
        if not absolute:
            resolved = str(Path(resolve_user_path("~")) / resolved)
        alternative = self._execute_tool("file_read", {"path": resolved})
        if not isinstance(alternative, dict) or _refusal_of(alternative) is not None:
            return None
        if alternative.get("type") == "directory":
            files = [Path(item).name for item in alternative.get("files") or []]
            total = alternative.get("count") or len(files)
            shown = ", ".join(files[:30]) + ("\u2026" if len(files) > 30 else "")
            lead = (
                "Shell commands are switched off, so I used the read-only file tool instead"
                if refusal.get("decision") == "deny"
                else "Shell commands need your approval, so I used the read-only file tool instead"
            )
            return f"{lead}: {alternative.get('path')} holds {total} item(s) \u2014 {shown}."
        if alternative.get("type") == "file":
            return f"Shell commands are switched off, so I read it with the read-only file tool: {alternative.get('path')}."
        return None

    def _await_approval(self, request_id: str | None, wait_seconds: int, should_cancel: Any = None) -> dict[str, Any]:
        """Wait for one approval card, bounded by the turn's budget.

        A model-chosen workflow that pauses on its first mutating step is not a
        multi-step workflow: the person's answer has to feed the same loop, not
        end it. The wait is bounded so a turn cannot hold a worker forever when
        nobody answers.
        """
        if not request_id or wait_seconds <= 0:
            return {"state": "unavailable"}
        try:
            from .approval import await_resolution
            from .permissions import permission_manager

            return await_resolution(
                getattr(permission_manager, "approvals", None),
                str(request_id),
                float(wait_seconds),
                should_cancel=should_cancel,
            )
        except Exception as exc:  # noqa: BLE001 - the turn still ends honestly at the card
            record_issue("approval", "await_resolution", exc, retryable=False, fallback="turn stops at the approval card")
            return {"state": "unavailable", "error": str(exc)}

    def _await_acknowledgement(self, request_id: str | None, wait_seconds: int, should_cancel: Any = None) -> dict[str, Any]:
        """Wait for one named acknowledgement, without spending it.

        The tool call returned ``acknowledgement_required`` because the person
        had not yet sent the phrase. The answer arrives through its own endpoint,
        so this loop is where the blocked call can be resumed in the same turn.
        """
        if not request_id or wait_seconds <= 0:
            return {"state": "unavailable"}
        try:
            from .acknowledgement import await_acceptance, get_acknowledgements

            return await_acceptance(
                get_acknowledgements(),
                str(request_id),
                float(wait_seconds),
                should_cancel=should_cancel,
            )
        except Exception as exc:  # noqa: BLE001 - the turn ends honestly rather than pretending it resumed
            record_issue(
                "acknowledgement", "await_acceptance", exc, retryable=False, fallback="turn stops at the acknowledgement"
            )
            return {"state": "unavailable", "error": str(exc)}

    def _approved_tool_result(self, outcome: dict[str, Any], tool_name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
        """The result a waiting turn should observe after an approval.

        The resolve endpoint normally retries the exact call and records its
        result on the request. An approval without a retry (the CLI path) leaves
        that empty; then the loop claims the request's one retry atomically,
        runs the same call itself, and records the outcome. Without the claim a
        second caller (a later "rover perms retry" or the retry button) could
        run the same approved action again.
        """
        retry = outcome.get("retry")
        if isinstance(retry, dict):
            payload = retry.get("result") if isinstance(retry.get("result"), dict) else retry
            if isinstance(payload, dict):
                if payload.get("ok") is False:
                    failure = {
                        "error": payload.get("error_message") or payload.get("error_code") or "approved action failed",
                        "error_code": payload.get("error_code"),
                        "approved": True,
                    }
                    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                    acknowledgement = data.get("acknowledgement") or payload.get("acknowledgement")
                    if data.get("acknowledgement_required") or acknowledgement:
                        failure["acknowledgement_required"] = True
                        failure["acknowledgement"] = acknowledgement
                        failure["next_action"] = payload.get("next_action") or "wait_for_acknowledgement"
                    return failure
                output = payload.get("output")
                if isinstance(output, dict):
                    return output
                if output is not None:
                    return {"result": output}
                return payload
        request = outcome.get("request") if isinstance(outcome.get("request"), dict) else {}
        retry_state = str(request.get("retry_state") or "")
        if retry_state in {"done", "error", "running"}:
            # The resolve endpoint already retried this call. Its result is
            # kept in memory only, so after a restart (or when nothing was
            # stored) there is nothing to show - but the call must NOT run a
            # second time: the retry already ran it once and its outcome is
            # final. Only a CLI approval that never retried (state "none")
            # falls through to the loop running the exact approved call.
            if retry_state == "done":
                return {
                    "approved": True,
                    "already_ran": True,
                    "error": "the approved action already ran; its result is no longer available",
                    "error_code": "APPROVED_RESULT_UNAVAILABLE",
                }
            if retry_state == "error":
                return {
                    "approved": True,
                    "already_ran": True,
                    "error": str(request.get("retry_error") or "the approved action failed when it was retried"),
                    "error_code": "APPROVED_RETRY_FAILED",
                }
            return {
                "approved": True,
                "already_ran": True,
                "error": "the approved action is still running",
                "error_code": "APPROVED_RETRY_RUNNING",
            }
        request_id = str(request.get("id") or outcome.get("request_id") or "").strip()
        store = None
        try:
            from .permissions import permission_manager

            store = getattr(permission_manager, "approvals", None)
        except Exception:  # noqa: BLE001 - no store means the legacy direct path
            store = None
        claim_retry = getattr(store, "claim_retry", None) if store is not None else None
        if request_id and callable(claim_retry):
            try:
                claim = claim_retry(request_id)
            except Exception as exc:  # noqa: BLE001 - an unclaimable approval must not run
                return {
                    "approved": True,
                    "error": f"could not claim the approved action: {type(exc).__name__}: {exc}",
                    "error_code": "APPROVED_CLAIM_FAILED",
                }
            if isinstance(claim, dict):
                if claim.get("claimed"):
                    # This turn owns the one approved execution. Record the
                    # outcome so a later retry (button, POST or CLI) cannot
                    # run the same action again, even with a multi-use grant.
                    try:
                        result = self._execute_tool(tool_name, tool_args)
                    except BaseException as exc:
                        try:
                            store.mark_retry(request_id, state="error", error=str(exc) or type(exc).__name__)
                        except Exception:
                            pass
                        raise
                    failed = _result_failed(result)
                    error = ""
                    if failed:
                        if isinstance(result, dict):
                            error = str(
                                result.get("error") or result.get("error_message") or result.get("error_code") or ""
                            )
                        else:
                            error = str(result or "")
                    try:
                        store.mark_retry(
                            request_id,
                            state="error" if failed else "done",
                            result=result if isinstance(result, dict) else {"result": result},
                            error=error or ("approved action failed" if failed else ""),
                        )
                    except Exception:  # noqa: BLE001 - the action already ran; do not hide its result
                        pass
                    return result
                if str(claim.get("error") or "") != "approval request not found":
                    # Someone else claimed (or holds) the one retry: observe
                    # that state, never execute a second time.
                    info = claim.get("request") if isinstance(claim.get("request"), dict) else {}
                    state = str(info.get("retry_state") or "")
                    if state == "error" or (claim.get("already_retried") and state != "done"):
                        return {
                            "approved": True,
                            "already_ran": True,
                            "error": str(
                                info.get("retry_error")
                                or claim.get("error")
                                or "the approved action failed when it was retried"
                            ),
                            "error_code": "APPROVED_RETRY_FAILED",
                        }
                    if state == "done" or claim.get("already_retried"):
                        return {
                            "approved": True,
                            "already_ran": True,
                            "error": "the approved action already ran; its result is no longer available",
                            "error_code": "APPROVED_RESULT_UNAVAILABLE",
                        }
                    if state == "running" or "already retrying" in str(claim.get("error") or ""):
                        return {
                            "approved": True,
                            "already_ran": True,
                            "error": "the approved action is still running",
                            "error_code": "APPROVED_RETRY_RUNNING",
                        }
                    return {
                        "approved": True,
                        "error": str(claim.get("error") or "the approval is no longer active"),
                        "error_code": "APPROVED_NOT_ACTIVE",
                    }
            else:
                # A malformed claim result is not "unknown request": fail closed
                # instead of running the approved action without a claim/record.
                return {
                    "approved": True,
                    "error": (
                        "could not claim the approved action: unexpected approval claim result "
                        f"({type(claim).__name__})"
                    ),
                    "error_code": "APPROVED_CLAIM_FAILED",
                }
        return self._execute_tool(tool_name, tool_args)

    def _record_approved_observation(
        self,
        *,
        tool_name: str,
        tool_args: dict[str, Any],
        result: dict[str, Any],
        step: int,
        tc: dict[str, Any],
        observations: list[str],
        all_tool_results: list[dict[str, Any]],
    ) -> None:
        all_tool_results.append({"tool": tool_name, "args": tool_args, "result": result, "step": step, "approved": True})
        observations.append(self._format_tool_result(tool_name, result))
        _store_clip = 6000 if bool(getattr(config, "full_access", False)) else 1000
        _traj_clip = 4000 if bool(getattr(config, "full_access", False)) else 800
        try:
            memory.add_session_message(
                self.session_id,
                "tool",
                f"Tool {tool_name} result: {json.dumps(result, default=str)[:_store_clip]}",
                tool_calls=[tc],
                metadata={"tool": tool_name, "step": step, "approved": True},
            )
        except Exception:
            pass
        self.trajectory.append(
            {
                "role": "tool",
                "content": f"{tool_name} result: {json.dumps(result, default=str)[:_traj_clip]}",
                "tool": tool_name,
                "failed": bool(_result_failed(result)),
                "tool_calls": [tc],
            }
        )

    def _fast_name(self) -> str:
        """The name the person chose in onboarding, if there is one."""
        try:
            from .onboarding import load as load_onboarding

            return str(load_onboarding().get("name") or "")
        except Exception:  # noqa: BLE001 - a name is a nicety, never a dependency
            return ""

    def _profile_persona(self) -> str:
        """The selected profile's persona text, or empty when none is selected."""
        if not self.profile:
            return ""
        try:
            from .profiles import profile_manager

            return str(profile_manager.system_prompt(self.profile) or "").strip()
        except Exception:  # noqa: BLE001 - a persona is never worth a broken turn
            return ""

    def _turn_telemetry(
        self,
        *,
        started: float,
        steps: int,
        tools: int,
        usage: dict[str, Any],
        finish_reason: str = "",
        returned_model: str = "",
        strategy: str = "",
    ) -> dict[str, Any]:
        """Compact, honest record of how this turn was answered and at what cost.

        Carried in the turn result and the ``agent_response`` event so the
        companion footer, the job result and the logs can say which model
        really answered, how long it took, how many tokens it spent and whether
        the answer was cut off.
        """
        route = getattr(self.llm, "last_route", None) or {}
        req_provider = str(getattr(self.llm, "provider", "") or "")
        req_model = str(getattr(self.llm, "model_name", "") or self.model_name or "")
        provider = str(route.get("provider") or req_provider or "")
        model = str(route.get("model") or req_model or "")
        finish = str(finish_reason or "").lower()
        try:
            elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
        except Exception:  # noqa: BLE001 - a clock problem is never a turn failure
            elapsed_ms = 0
        prompt_tokens = int((usage or {}).get("prompt_tokens") or 0)
        completion_tokens = int((usage or {}).get("completion_tokens") or 0)
        total_tokens = int((usage or {}).get("total_tokens") or (prompt_tokens + completion_tokens))
        return {
            "model": f"{provider}/{model}" if provider and model else (model or provider),
            "configured_model": f"{req_provider}/{req_model}" if req_provider and req_model else (req_model or req_provider),
            "provider": provider,
            "returned_model": str(returned_model or ""),
            "tier": str(route.get("tier") or ""),
            "steps": int(steps or 0),
            "tools": int(tools or 0),
            "elapsed_ms": elapsed_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "finish_reason": finish,
            "truncated": finish == "length",
            "strategy": str(strategy or ""),
        }

    def _finish_fast_turn(
        self, user_message: str, text: str, resp: Any, emit, started: float | None = None
    ) -> dict[str, Any]:
        """Close a short conversational turn the way the full loop would.

        The exchange is kept in the trajectory and in session memory, so the
        next turn - cheap or full - sees it. Nothing is claimed as work: there
        were no tools, so there is nothing to verify or roll back.
        """
        turn_started = started if started is not None else time.monotonic()
        finish_reason = str(getattr(resp, "finish_reason", "") or "")
        note = _truncation_note(finish_reason, getattr(config, "max_tokens", None))
        if note and text:
            text = text + note
        try:
            self.trajectory.append({"role": "user", "content": user_message, "tool_calls": []})
            self.trajectory.append({"role": "assistant", "content": text, "tool_calls": []})
            memory.add_session_message(self.session_id, "assistant", text)
            memory.add_session_message(self.session_id, "user", user_message)
        except Exception as exc:  # noqa: BLE001 - memory must not fail the answer
            record_issue("memory", "fast_turn_record", exc, retryable=False, fallback="turn not recorded in session memory")
        usage = getattr(resp, "usage", None) or {}
        try:
            if usage:
                memory.add_token_usage(self.session_id, usage)
        except Exception:  # noqa: BLE001
            pass
        telemetry = self._turn_telemetry(
            started=turn_started,
            steps=1,
            tools=0,
            usage=usage,
            finish_reason=finish_reason,
            returned_model=str(getattr(resp, "model", "") or ""),
            strategy="fast_chat",
        )
        emit(
            "turn_finished",
            {
                "steps": 1,
                "tools": 0,
                "chars": len(text),
                "skill": None,
                "verified": None,
                "telemetry": telemetry,
            },
        )
        return {
            "session_id": self.session_id,
            "response": text,
            "tool_results": [],
            "tool_calls": [],
            "steps": 1,
            "max_steps": self.max_steps,
            "skill_created": None,
            "memory_results": [],
            "tools_available": len(self.tools),
            "plan": None,
            "strategy": "fast_chat",
            "strategy_meta": {},
            "router": None,
            "project": self.project,
            "verification": None,
            "waiting_for_approval": None,
            "status": "done",
            "events": None,
            "fast": True,
            "telemetry": telemetry,
        }

    def _chat_impl(
        self,
        user_message: str,
        *,
        on_event=None,
        stream: bool = False,
        should_cancel=None,
        steer_source=None,
    ) -> dict[str, Any]:
        """Multi-step agent loop: plan → tool calls → observe → repeat → final answer.

        ``on_event(event_type, data)`` receives lifecycle events (steps, tool
        calls/results, llm deltas, memory recall, skill harvest, verification) so
        the gateway can stream them over SSE/WebSocket. ``stream=True`` requests
        token-level deltas from the model. ``should_cancel`` is polled at every
        step boundary for cooperative cancellation. ``steer_source`` is an
        optional callable returning newly queued mid-run instructions (see
        ``RunBus.pending_steers``); they are injected into the conversation at
        the next step boundary so /run/steer actually reaches the model.
        """
        emit = make_emitter(on_event)
        turn_started = time.monotonic()
        cancel = CancelToken(should_cancel)
        # Tool selection is per-turn: never carry a subset (or a widening) from a
        # previous turn into this one.
        self._turn_selected_tools = None
        self._turn_tool_expanded = False

        def _drain_steers() -> list[str]:
            if steer_source is None:
                return []
            try:
                drained = steer_source()
                return [str(s) for s in (drained or []) if str(s).strip()]
            except Exception as exc:
                record_issue("agent", "steer_source", exc, retryable=False, fallback="steering skipped this step")
                return []

        emit(
            "turn_started",
            {
                "session": self.session_id,
                "model": self.model_name,
                "mode": self.mode.value,
                "project": self.project,
                "stream": bool(stream),
                "chars": len(user_message or ""),
            },
        )
        # Pick up custom APIs added/removed via Settings since this agent started
        sig = self._custom_api_signature()
        if sig != getattr(self, "_custom_api_sig", None):
            self._custom_api_sig = sig
            self.reload_tools()

        # A greeting does not need the tool catalogue: plain conversation takes
        # the short prompt (core.fast_turn), everything else keeps the full loop.
        # The fast answer is used only when it is an answer — a tool request or
        # an "I need access" sentence falls through to the normal turn before a
        # word of it is shown.
        if stream:
            try:
                from .fast_turn import (
                    build_messages,
                    fast_turn_allowed,
                    is_simple_conversation,
                    looks_like_tool_request,
                    small_system,
                )

                if fast_turn_allowed() and is_simple_conversation(user_message):
                    fast_name = self._fast_name()
                    fast_persona = self._profile_persona()
                    fast_messages = build_messages(self.trajectory, user_message, fast_name, fast_persona)
                    emit(
                        "fast_turn",
                        {
                            "prompt_chars": sum(len(m["content"]) for m in fast_messages),
                            "turns": len(fast_messages) - 2,
                            "system_chars": len(small_system(fast_name, fast_persona)),
                            "persona": bool(fast_persona),
                        },
                    )
                    emit("step_started", {"step": 1, "of": 1})
                    fast_resp = self.llm.stream_chat(fast_messages, tools=None, on_delta=_delta_sink(emit, 1))
                    fast_text = str(getattr(fast_resp, "content", "") or "").strip()
                    if fast_text and not getattr(fast_resp, "tool_calls", None) and not looks_like_tool_request(fast_text):
                        emit("step_observed", {"step": 1, "tool_calls": 0, "chars": len(fast_text)})
                        return self._finish_fast_turn(
                            user_message, fast_text, fast_resp, emit, started=turn_started
                        )
                    emit(
                        "fast_turn_fallback",
                        {
                            "reason": "the short answer asked for a tool" if fast_text else "the short answer was empty",
                            "chars": len(fast_text),
                        },
                    )
            except Exception as exc:  # noqa: BLE001 - the cheap road must never break a turn
                record_issue("agent", "fast_turn", exc, retryable=False, fallback="the full turn answered")

        task_id = None
        try:
            task_id = task_tracker.add_task(
                task_id=f"chat_{self.session_id[:6]}_{datetime.now().strftime('%H%M%S')}",
                task_type="chat",
                description=user_message[:100],
                model=self.model_name,
                agent=self.session_id,
            )
            task_tracker.update_agent(
                self.agent_tracker_id,
                task=user_message[:100],
                status="running",
                progress="Thinking...",
            )
        except Exception as exc:
            record_issue("telemetry", "task_tracker_add", exc, retryable=False, fallback="turn continues without task tracking")

        # Counsel System (Phases 0-2): for hard tasks, convene the council of AIs
        # instead of answering alone. Falls back to the normal loop on any failure.
        try:
            from .reasoning.governor import governor

            if governor.should_use_council(user_message, mode=self.mode.value) and self._backend_available():
                cc = governor.council_config(user_message, mode=self.mode.value)
                logger.info(
                    f"[Counsel] difficulty={cc['difficulty']} -> convening council "
                    f"({cc['max_members']} members, {cc['max_rounds']} rounds)"
                )
                try:
                    task_tracker.update_agent(self.agent_tracker_id, status="running", progress="Council convening...")
                except Exception:
                    pass
                from .counsel.council import CouncilSession

                cs = CouncilSession(
                    user_message,
                    model=self.model_name,
                    difficulty=cc["difficulty"],
                    max_members=cc["max_members"],
                    max_rounds=cc["max_rounds"],
                    execute=True,
                    # Progress on the turn's own stream, and the turn's cancel
                    # flag so a stopped job stops the council between calls.
                    on_event=on_event,
                    should_cancel=should_cancel,
                )
                result = cs.run()
                if result and result.get("final_answer"):
                    council_steps = int(result.get("transcript_turns", 1) or 1)
                    council_telemetry = self._turn_telemetry(
                        started=turn_started,
                        steps=council_steps,
                        tools=1,
                        usage=result.get("usage") or {},
                        strategy="council",
                    )
                    # The council path returns before the normal loop's closing
                    # emit; send the same turn_finished event here so listeners
                    # get the council's telemetry (and not a turn with no end).
                    emit(
                        "turn_finished",
                        {
                            "steps": council_steps,
                            "tools": 1,
                            "chars": len(result["final_answer"] or ""),
                            "skill": None,
                            "verified": None,
                            "telemetry": council_telemetry,
                        },
                    )
                    return {
                        "session_id": self.session_id,
                        "response": result["final_answer"],
                        "tool_results": [
                            {
                                "tool": "council",
                                "args": {"goal": user_message, "difficulty": cc["difficulty"]},
                                "result": {
                                    "session_id": result.get("session_id"),
                                    "members": result.get("members"),
                                    "votes": result.get("votes"),
                                    "replanned": result.get("replanned"),
                                    "steps": result.get("step_results"),
                                },
                            }
                        ],
                        "tool_calls": ["council"],
                        "steps": council_steps,
                        "max_steps": self.max_steps,
                        "council": result,
                        "mode": self.mode.value,
                        "tools_available": len(self.tools),
                        "strategy": "council",
                        "strategy_meta": {"strategy": "council"},
                        "telemetry": council_telemetry,
                    }
        except Exception as e:
            logger.warning(f"[Counsel] skipped ({e}) - falling back to normal agent loop")

        # Multi-agent / multi-chat modes: distribute across models+keys when beneficial
        if self.mode in (AgentMode.MULTI_AGENT, AgentMode.MULTI_CHAT) and self.mode_config.use_multi_ai:
            fleet_result = self._maybe_fleet_distribute(user_message)
            if fleet_result is not None:
                return fleet_result

        # Model Router 2.0 (architecture upgrade): per-turn model selection
        routed = None
        if not self._model_pinned and getattr(config, "router2_enabled", True):
            routed = self._apply_router(user_message)

        self.trajectory.append({"role": "user", "content": user_message, "tool_calls": []})

        # Lessons loop (Phase 3): user pushing back on a previous answer -> lesson
        try:
            if len(self.trajectory) >= 3:  # only when a prior exchange exists
                from .reasoning.lessons import lessons_store

                lessons_store.distill_user_correction(user_message)
        except Exception:
            pass

        system_prompt = self._build_system_prompt(user_message, emit)
        self._turn_plan_block = ""

        # DeepThink plan-first (Phase 0): write an explicit plan for multi-step tasks
        # Phase 4: plan_override resumes an existing plan (rover plan resume)
        plan = None
        budget_steps = self.max_steps
        try:
            from .reasoning.governor import governor
            from .reasoning.scaffold import plan_builder

            budget_steps = governor.step_budget(user_message, mode=self.mode.value)
            if self.plan_override is not None:
                plan = self.plan_override
                if plan and plan.steps:
                    self._turn_plan_block = (
                        "\n\nResuming explicit plan (DeepThink):\n"
                        + plan.to_prompt()
                        + "\nWork through the plan from the first not-done step; you may deviate if evidence demands it."
                    )
                    system_prompt += self._turn_plan_block
                    logger.info(f"[DeepThink] Resuming plan ({len(plan.steps)} steps)")
            elif governor.should_plan_first(user_message, mode=self.mode.value):
                plan = plan_builder.build_plan(
                    user_message,
                    session_id=self.session_id,
                    difficulty=governor.classify_difficulty(user_message),
                )
                if plan and plan.steps:
                    plan.save()
                    self._turn_plan_block = (
                        "\n\nExplicit plan (DeepThink):\n"
                        + plan.to_prompt()
                        + "\nWork through the plan; you may deviate if evidence demands it."
                    )
                    system_prompt += self._turn_plan_block
                    logger.info(f"[DeepThink] Plan drafted ({len(plan.steps)} steps)")
        except Exception as e:
            logger.warning(f"[DeepThink] plan-first skipped ({e})")

        # Per-turn recall is owned by the harness (one cascade path). The agent
        # used to run its own hybrid search *and* the harness cascade on the
        # same query: two latencies, duplicated snippets in the prompt.
        memory_results: list[dict] = []

        messages: list[dict] = [
            {
                "role": "system",
                "content": system_prompt,
            },
        ]
        # Recent trajectory context (longer window and larger clips under full
        # access so a long multi-step task does not forget its earlier steps).
        messages.extend(self._trajectory_messages())

        # Harness runs on the FULL assembled prompt. It has to be after the
        # trajectory append: calling it earlier meant compaction only ever saw
        # the system message and never actually compacted history. governed_turn
        # is the same entry every other hand-built prompt path uses, so a
        # harness failure degrades here instead of aborting the turn.
        try:
            from .harness import governed_turn as _governed_turn

            _prep = _governed_turn(
                self.session_id,
                user_message,
                messages,
                project=str(self.project or ""),
                budget_tokens=int(getattr(config, "harness_budget_tokens", 6000)),
                model=self.model_name,
            )
            messages = _prep.get("messages") or messages
            memory_results = (_prep.get("memory") or {}).get("hits") or []
        except Exception as exc:
            record_issue("harness", "prepare_turn", exc, retryable=False, fallback="turn continues without harness context")

        # A chat-only provider reads its tool list from the prompt, not from a
        # ``tools`` field. Put the protocol in the user turn as well as the
        # system prompt: the model then sees the call shape immediately before
        # the request, which is what makes the first call happen instead of a
        # prose "I need approval" that does nothing.
        provider = str(getattr(self.llm, "provider", "") or "")
        if uses_text_tool_protocol(provider):
            offered = self._tools_for_turn(user_message)
            block = protocol_block(offered or [])
            if block:
                # One user turn, not two: the free proxy merges consecutive
                # user messages and the protocol has to sit with the request it
                # applies to. The task stays the last thing the model reads.
                for index in range(len(messages) - 1, 0, -1):
                    if str(messages[index].get("role")) == "user":
                        messages[index] = {
                            **messages[index],
                            "content": block
                            + "\n\nTask: "
                            + str(messages[index].get("content") or "")
                            + "\n\nReply with the JSON call now; do not describe it.",
                        }
                        break

        all_tool_results: list[dict] = []
        steps = 0
        final_content = ""
        self._result_nudges = 0
        pending_approval = None
        pending_acknowledgement = None
        last_usage = {}
        turn_usage = _blank_usage()
        last_finish_reason = ""
        last_returned_model = ""
        self._turn_refusal = None

        # ---- Multi-step ReAct loop ----
        # budget_steps is None under ROVER_FULL_ACCESS: unlimited steps.
        while budget_steps is None or steps < budget_steps:
            if cancel.cancelled:
                emit("run_cancelled", {"step": steps})
                raise CancelledRun("agent run cancelled")
            # Mid-run steering: drain new instructions queued since the last
            # step (POST /run/steer) and inject them into the conversation.
            new_steers = _drain_steers()
            if new_steers:
                steer_block = (
                    "MID-RUN STEERING — the user added the following constraint(s) "
                    "while you were working. Treat them as the newest instruction "
                    "and adjust your remaining work accordingly:\n- " + "\n- ".join(new_steers)
                )
                messages.append({"role": "user", "content": steer_block})
                self.trajectory.append({"role": "user", "content": steer_block, "tool_calls": []})
                emit("steer_applied", {"step": steps, "count": len(new_steers), "texts": [s[:200] for s in new_steers]})
            steps += 1
            try:
                task_tracker.update_agent(
                    self.agent_tracker_id,
                    status="running",
                    progress=(f"Step {steps}" if budget_steps is None else f"Step {steps}/{budget_steps}"),
                )
            except Exception:
                pass

            emit(
                "step_started",
                {"step": steps, "unlimited": True} if budget_steps is None else {"step": steps, "of": budget_steps},
            )
            # Only pass tools while we still have budget for another tool round
            use_tools = self._tools_for_turn(user_message, emit)
            try:
                messages, use_tools = self._fit_turn_request(messages, use_tools, user_message, steps, emit)
            except RequestTooLargeError as exc:
                # A request this tier is known to reject is never sent. The
                # person gets the number and the tier, not a 413 from a server.
                final_content = exc.sentence
                break
            if stream:
                response = self.llm.stream_chat(messages, tools=use_tools, on_delta=_delta_sink(emit, steps))
            else:
                response = self.llm.chat(messages, tools=use_tools)
            last_usage = getattr(response, "usage", None) or last_usage
            _fold_usage(turn_usage, getattr(response, "usage", None))
            if getattr(response, "finish_reason", ""):
                last_finish_reason = str(response.finish_reason)
            if getattr(response, "model", ""):
                last_returned_model = str(response.model)
            emit(
                "step_observed",
                {
                    "step": steps,
                    "tool_calls": len(getattr(response, "tool_calls", None) or []),
                    "chars": len(getattr(response, "content", "") or ""),
                },
            )

            if not response.tool_calls:
                # Before committing to a final answer, honor steering that
                # arrived while the model was generating: the user's newest
                # instruction takes precedence over a stale answer.
                late_steers = _drain_steers()
                if late_steers and (budget_steps is None or steps < budget_steps):
                    steer_block = (
                        "MID-RUN STEERING — the user added the following constraint(s) "
                        "while you were working. Treat them as the newest instruction "
                        "and adjust your answer/work accordingly:\n- " + "\n- ".join(late_steers)
                    )
                    messages.append({"role": "assistant", "content": response.content or ""})
                    messages.append({"role": "user", "content": steer_block})
                    self.trajectory.append({"role": "assistant", "content": response.content or "", "tool_calls": []})
                    self.trajectory.append({"role": "user", "content": steer_block, "tool_calls": []})
                    emit(
                        "steer_applied",
                        {
                            "step": steps,
                            "count": len(late_steers),
                            "phase": "finalizing",
                            "texts": [s[:200] for s in late_steers],
                        },
                    )
                    continue
                # Result-first: under full access a plan or "I can't access your
                # PC" is not an answer — send the model back to its tools (at
                # most twice per turn, and never when the person asked how to).
                # Full access: more chances to turn a plan-only reply back into
                # real tool work; normal mode stays at two.
                _nudge_limit = 6 if bool(getattr(config, "full_access", False)) else 2
                if self._result_nudges < _nudge_limit and bool(getattr(config, "full_access", False)):
                    try:
                        from .result_first import results_nudge

                        nudge = results_nudge(response.content or "", user_message, has_tools=bool(use_tools))
                    except Exception:
                        nudge = None
                    if nudge:
                        self._result_nudges += 1
                        messages.append({"role": "assistant", "content": response.content or ""})
                        messages.append({"role": "user", "content": nudge})
                        self.trajectory.append({"role": "assistant", "content": response.content or "", "tool_calls": []})
                        self.trajectory.append({"role": "user", "content": nudge, "tool_calls": []})
                        emit("result_nudge", {"step": steps, "reason": nudge[:120]})
                        continue
                final_content = self._answer_or_failure(response)
                break

            # Record assistant tool-call turn
            messages.append(
                {
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": response.tool_calls,
                }
            )
            self.trajectory.append(
                {
                    "role": "assistant",
                    "content": response.content or "",
                    "tool_calls": response.tool_calls,
                }
            )

            # Execute each tool call
            observations = []
            for tc in response.tool_calls:
                tool_name = tc.get("name")
                tool_args = tc.get("arguments", {})
                if isinstance(tool_args, str):
                    try:
                        tool_args = json.loads(tool_args)
                    except Exception:
                        tool_args = {}
                logger.info(f"[Tool step {steps}] {tool_name}({tool_args})")
                _t0 = time.time()
                emit("tool_call", {"step": steps, "tool": tool_name, "args": _safe_trunc_args(tool_args)})
                if tool_name == EXPAND_TOOL_NAME:
                    # The model asked for a capability the small offer did not
                    # include. Add the matching schemas to this turn's offer —
                    # not the whole catalog, which a 16,000-character tier
                    # cannot carry — so it can call the tool on its next step.
                    requested = tool_args.get("tools") or []
                    if isinstance(requested, str):
                        requested = [requested]
                    reason = str(tool_args.get("reason") or "")
                    added = discover_tools(self.tools or [], reason, names=list(requested))
                    current = list(self._turn_selected_tools or [])
                    existing = {schema_name(tool) for tool in current}
                    fresh = [tool for tool in added if schema_name(tool) not in existing]
                    self._turn_selected_tools = current + fresh
                    self._turn_tool_expanded = True
                    result = {
                        "success": bool(fresh),
                        "expanded": bool(fresh),
                        "reason": reason,
                        "added": [schema_name(tool) for tool in fresh],
                        "tools_available": len(self.tools or []),
                        "output": (
                            "Added for the rest of this turn: "
                            + ", ".join(schema_name(tool) for tool in fresh)
                            + ". Call it now."
                            if fresh
                            else "No tool matched that request. Pass an exact tool name in `tools` and try again."
                        ),
                    }
                    if uses_text_tool_protocol(str(getattr(self.llm, "provider", "") or "")) and fresh:
                        result["protocol"] = protocol_block(fresh)
                    if not fresh:
                        result["available"] = sorted({schema_name(tool) for tool in (self.tools or []) if schema_name(tool)})[:48]
                    emit(
                        "tools_expanded",
                        {
                            "step": steps,
                            "reason": reason,
                            "added": result["added"],
                            "tools_available": result["tools_available"],
                        },
                    )
                else:
                    result = self._execute_tool(tool_name, tool_args)
                emit(
                    "tool_result",
                    {
                        "step": steps,
                        "tool": tool_name,
                        "ms": int((time.time() - _t0) * 1000),
                        "error": _result_failed(result),
                        "preview": _preview(result),
                    },
                )
                if isinstance(result, dict) and result.get("error_code") == "APPROVAL_REQUIRED":
                    pending_approval = result.get("approval_request") or result
                    emit(
                        "approval_required",
                        {
                            "step": steps,
                            "tool": tool_name,
                            "approval_request": result.get("approval_request"),
                            "safety": result.get("safety"),
                            "next_action": result.get("next_action"),
                        },
                    )
                elif isinstance(result, dict) and result.get("acknowledgement_required"):
                    pending_acknowledgement = result.get("acknowledgement") or result
                    emit(
                        "acknowledgement_required",
                        {
                            "step": steps,
                            "tool": tool_name,
                            "acknowledgement": result.get("acknowledgement"),
                            "next_action": result.get("next_action"),
                        },
                    )
                try:
                    from .harness import harness as _harness

                    _harness.observe_tool(self.session_id, tool_name, tool_args)
                except Exception as exc:
                    record_issue(
                        "harness", "observe_tool", exc, retryable=False, fallback=f"observation for tool '{tool_name}' skipped"
                    )
                all_tool_results.append({"tool": tool_name, "args": tool_args, "result": result, "step": steps})
                # Lessons loop (Phase 3): tool failures become lessons immediately
                try:
                    rtext = json.dumps(result, default=str)
                    # Only a real tool failure becomes a lesson: the words
                    # "error"/"failed" inside successful output are not one.
                    if _result_failed(result):
                        from .reasoning.lessons import lessons_store

                        lessons_store.distill_tool_failure(tool_name, rtext[:160], args=tool_args, task=user_message)
                except Exception:
                    pass
                obs = self._format_tool_result(tool_name, result)
                observations.append(obs)

                _store_clip = 6000 if bool(getattr(config, "full_access", False)) else 1000
                _traj_clip = 4000 if bool(getattr(config, "full_access", False)) else 800
                memory.add_session_message(
                    self.session_id,
                    "tool",
                    f"Tool {tool_name} result: {json.dumps(result, default=str)[:_store_clip]}",
                    tool_calls=[tc],
                    metadata={"tool": tool_name, "step": steps},
                )
                self.trajectory.append(
                    {
                        "role": "tool",
                        "content": f"{tool_name} result: {json.dumps(result, default=str)[:_traj_clip]}",
                        "tool": tool_name,
                        "failed": bool(_result_failed(result)),
                        "tool_calls": [tc],
                    }
                )
                refusal = _refusal_of(result)
                if refusal is not None:
                    # A policy "no" is the answer. Try one read-only route to the
                    # same result, say what was done, and stop the turn: no
                    # further tool rounds, no repair turn, no council.
                    self._turn_refusal = refusal
                    final_content = self._read_only_alternative(tool_name, tool_args, refusal) or refusal["plain"]
                    emit(
                        "refused",
                        {
                            "step": steps,
                            "tool": tool_name,
                            "error_code": refusal["error_code"],
                            "plain": final_content,
                        },
                    )
                    break
                if pending_approval is not None or pending_acknowledgement is not None:
                    break

            if self._turn_refusal is not None:
                break

            if pending_approval is not None:
                req_id = pending_approval.get("id") if isinstance(pending_approval, dict) else None
                wait_seconds = max(0, int(getattr(config, "approval_wait_seconds", 0) or 0))
                outcome = self._await_approval(req_id, wait_seconds, should_cancel=lambda: cancel.cancelled)
                if outcome.get("state") == "approved":
                    approved_result = self._approved_tool_result(outcome, tool_name, tool_args)
                    emit(
                        "tool_result",
                        {
                            "step": steps,
                            "tool": tool_name,
                            "ms": 0,
                            "error": _result_failed(approved_result),
                            "preview": _preview(approved_result),
                            "approved": True,
                        },
                    )
                    emit(
                        "approval_resolved",
                        {"step": steps, "tool": tool_name, "approval_id": req_id, "decision": "approve"},
                    )
                    self._record_approved_observation(
                        tool_name=tool_name,
                        tool_args=tool_args,
                        result=approved_result,
                        step=steps,
                        tc=tc,
                        observations=observations,
                        all_tool_results=all_tool_results,
                    )
                    if isinstance(approved_result, dict) and approved_result.get("acknowledgement_required"):
                        pending_acknowledgement = approved_result.get("acknowledgement") or approved_result
                        emit(
                            "acknowledgement_required",
                            {
                                "step": steps,
                                "tool": tool_name,
                                "acknowledgement": approved_result.get("acknowledgement"),
                                "next_action": approved_result.get("next_action"),
                            },
                        )
                    pending_approval = None
                elif outcome.get("state") == "denied":
                    denied = {
                        "error": "approval_denied",
                        "reason": str(outcome.get("reason") or "the person denied this action"),
                        "approval_id": req_id,
                    }
                    emit(
                        "approval_resolved",
                        {"step": steps, "tool": tool_name, "approval_id": req_id, "decision": "deny"},
                    )
                    self._record_approved_observation(
                        tool_name=tool_name,
                        tool_args=tool_args,
                        result=denied,
                        step=steps,
                        tc=tc,
                        observations=observations,
                        all_tool_results=all_tool_results,
                    )
                    pending_approval = None
                elif outcome.get("state") == "cancelled":
                    raise CancelledRun("run cancelled while waiting for approval")
                else:
                    final_content = (
                        "Waiting for approval before continuing. "
                        + (f"Approval request: {req_id}. " if req_id else "")
                        + "Open the Safety tab or use `rover perms pending` to approve, deny, or scope this action."
                    )
                    break

            if pending_acknowledgement is not None:
                ack = pending_acknowledgement
                ack_id = ack.get("id") if isinstance(ack, dict) else None
                wait_seconds = max(0, int(getattr(config, "approval_wait_seconds", 0) or 0))
                outcome = self._await_acknowledgement(ack_id, wait_seconds, should_cancel=lambda: cancel.cancelled)
                if outcome.get("state") == "accepted":
                    # The phrase was accepted. Re-issue the exact call; the controller
                    # spends the acceptance and the action runs inside this turn.
                    result = self._execute_tool(tool_name, dict(tool_args))
                    if isinstance(result, dict) and result.get("error_code") == "APPROVAL_REQUIRED":
                        req = result.get("approval_request") or result
                        outcome2 = self._await_approval(req.get("id"), wait_seconds, should_cancel=lambda: cancel.cancelled)
                        if outcome2.get("state") == "approved":
                            result = self._approved_tool_result(outcome2, tool_name, tool_args)
                    emit(
                        "acknowledgement_resolved",
                        {"step": steps, "tool": tool_name, "acknowledgement_id": ack_id, "decision": "accepted"},
                    )
                    emit(
                        "tool_result",
                        {
                            "step": steps,
                            "tool": tool_name,
                            "ms": 0,
                            "error": _result_failed(result),
                            "preview": _preview(result),
                            "acknowledged": True,
                        },
                    )
                    self._record_approved_observation(
                        tool_name=tool_name,
                        tool_args=tool_args,
                        result=result,
                        step=steps,
                        tc=tc,
                        observations=observations,
                        all_tool_results=all_tool_results,
                    )
                    pending_acknowledgement = None
                elif outcome.get("state") in ("declined", "expired", "used"):
                    denied = {
                        "error": "acknowledgement_declined",
                        "reason": f"the acknowledgement was {outcome.get('state')}; the action did not run",
                        "acknowledgement_id": ack_id,
                    }
                    emit(
                        "acknowledgement_resolved",
                        {"step": steps, "tool": tool_name, "acknowledgement_id": ack_id, "decision": outcome.get("state")},
                    )
                    self._record_approved_observation(
                        tool_name=tool_name,
                        tool_args=tool_args,
                        result=denied,
                        step=steps,
                        tc=tc,
                        observations=observations,
                        all_tool_results=all_tool_results,
                    )
                    pending_acknowledgement = None
                elif outcome.get("state") == "cancelled":
                    raise CancelledRun("run cancelled while waiting for the acknowledgement")
                else:
                    final_content = (
                        "Waiting for the named acknowledgement before continuing. "
                        + (f"Acknowledgement request: {ack_id}. " if ack_id else "")
                        + "It runs only after the person accepts the exact phrase."
                    )
                    break

            # Feed observations back for next reasoning step
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Tool results (step "
                        f"{steps}):\n\n"
                        + "\n\n".join(observations)
                        + "\n\nContinue. Call more tools if needed, otherwise give the final answer."
                    ),
                }
            )
        else:
            # Hit max steps with pending work — force a final synthesis without tools
            logger.info(f"[Agent] max_steps={self.max_steps} reached, forcing final answer")
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"You hit the max tool steps ({self.max_steps}). "
                        "Give the best final answer now from the information gathered. No more tools."
                    ),
                }
            )
            final_resp = self.llm.chat(messages, tools=None)
            final_content = self._answer_or_failure(final_resp)
            last_usage = getattr(final_resp, "usage", None) or last_usage
            _fold_usage(turn_usage, getattr(final_resp, "usage", None))
            if getattr(final_resp, "finish_reason", ""):
                last_finish_reason = str(final_resp.finish_reason)
            if getattr(final_resp, "model", ""):
                last_returned_model = str(final_resp.model)

        if not final_content:
            final_content = "(No response generated)"

        # The model can only act agentically when the provider actually accepts
        # tool definitions. When the provider stripped them (supports_tools
        # false), say so instead of letting the model claim it "cannot do
        # agentic tasks" with no visible reason.
        tools_disabled = getattr(self.llm, "last_tools_disabled_reason", None)
        actual_provider = str((getattr(self.llm, "last_route", None) or {}).get("provider") or getattr(self.llm, "provider", ""))
        if tools_disabled and self.tools and not uses_text_tool_protocol(actual_provider):
            emit("tools_disabled", {"reason": tools_disabled, "provider": getattr(self.llm, "provider", "")})
            final_content += (
                "\n\n---\n⚠️ *This reply ran without tool access: "
                + tools_disabled
                + ". Switch to a tool-calling provider (Groq, Ollama, or the local engine) to let Rover act on your behalf.*"
            )

        # DeepThink deliberation strategy (Phase 3): reflexion / verify / self-consistency
        strategy = "none"
        strategy_meta: dict = {}
        try:
            from .reasoning.governor import governor as _gov
            from .reasoning.strategies import apply_strategy

            # A refused turn is already answered; deliberating over it would only
            # make the person wait longer for the same one sentence.
            strategy = "none" if self._turn_refusal is not None else _gov.strategy_for(user_message, mode=self.mode.value)
            if strategy != "none":
                logger.info(f"[DeepThink] strategy={strategy} refining final answer")
                new_content, strategy_meta = apply_strategy(
                    strategy, user_message, all_tool_results, final_content, model=self.model_name
                )
                if new_content and new_content.strip():
                    final_content = new_content
        except Exception as e:
            logger.warning(f"[DeepThink] strategy skipped ({e})")

        # A reply stopped at the provider's output limit used to look complete.
        # Mark it in the answer itself (the strategy's reviser can be the one
        # that was cut off, so its finish_reason takes precedence).
        if str(strategy_meta.get("returned_model") or "").strip():
            last_returned_model = str(strategy_meta.get("returned_model"))
        final_finish_reason = str(strategy_meta.get("finish_reason") or last_finish_reason or "").lower()
        trunc_note = _truncation_note(final_finish_reason, getattr(config, "max_tokens", None))
        if trunc_note and final_content and "was cut off" not in final_content:
            final_content += trunc_note

        # Persist assistant reply (Phase 4, P6: trajectory tagging)
        try:
            from .reasoning.governor import governor as _gov2

            _difficulty = _gov2.classify_difficulty(user_message)
        except Exception:
            _difficulty = None
        memory.add_session_message(
            self.session_id,
            "assistant",
            final_content,
            tag={
                "strategy": strategy,
                "difficulty": _difficulty,
                "plan": plan.to_dict() if plan else None,
                "council": False,
            },
        )
        self.trajectory.append({"role": "assistant", "content": final_content, "tool_calls": []})

        try:
            from .embeddings import embedding_store

            embedding_store.add_text(
                final_content[:2000],
                metadata={"session_id": self.session_id, "role": "assistant"},
                source=f"session:{self.session_id}",
            )
        except Exception:
            pass

        # The turn is written to memory when it ends, not when it starts.
        #
        # Writing it first put the question into every recall path while the
        # model was still being asked it: the cascade summary, the personal
        # context snapshot and the `memory_search` tool all returned the sentence
        # under a "memory" heading, and the model read that copy as something it
        # had been told before. Measured on this PC (HOME-276): asked "what was
        # the first question I asked you?", it quoted the current question —
        # including after the prompt-side filter landed, because a tool call can
        # fetch the same row.
        try:
            memory.add_session_message(self.session_id, "user", user_message)
        except Exception as exc:
            record_issue("memory", "session_record_user", exc, retryable=False, fallback="user turn not recorded")
        try:
            from .personal_context import personal_context

            personal_context.observe_turn(user_message, session_id=self.session_id, project=self.project)
        except Exception as exc:
            record_issue(
                "memory", "personal_context_observe", exc, retryable=False, fallback="explicit context capture skipped this turn"
            )
        try:
            from .embeddings import embedding_store

            embedding_store.add_text(
                user_message,
                metadata={"session_id": self.session_id, "role": "user"},
                source=f"session:{self.session_id}",
            )
        except Exception as exc:
            record_issue(
                "memory", "embeddings_index_user", exc, retryable=False, fallback="user turn not indexed in semantic memory"
            )

        # Token usage
        try:
            if last_usage:
                memory.add_token_usage(self.session_id, last_usage)
        except Exception as exc:
            record_issue("telemetry", "token_usage", exc, retryable=False, fallback="token usage not recorded")

        try:
            if task_id:
                task_tracker.complete_task(task_id, status="done", result=final_content[:200])
            task_tracker.update_agent(self.agent_tracker_id, status="idle", progress="Done", task="idle")
        except Exception:
            pass

        # Background self-improvement
        try:
            import threading

            from .self_improvement import self_improvement, tool_turn_failure

            if not self_improvement.background_thread or not self_improvement.background_thread.is_alive():
                self_improvement.start_background_idle_checker()

            def background_reflection():
                try:
                    tool_failures = sum(
                        1
                        for turn in self.trajectory
                        if isinstance(turn, dict)
                        and turn.get("role") == "tool"
                        and tool_turn_failure(turn)[0]
                    )
                    if len(self.trajectory) >= 3 or tool_failures > 0:
                        self_improvement.run_idle_reflection(trajectory=self.trajectory[-20:])
                except Exception as e:
                    logger.error(f"[Self-Improvement] Background reflection failed: {e}")

            threading.Thread(target=background_reflection, daemon=True).start()
        except Exception as e:
            logger.error(f"[Self-Improvement] Failed to trigger: {e}")

        # Verification is computed *before* the skill forge so distillation is
        # evidence-gated: we never learn a procedure from a task that failed.
        verification_early = None
        if self._turn_refusal is not None:
            pass  # a refusal has nothing to verify, and a critic call costs a minute
        elif getattr(config, "autonomous_enabled", False) or getattr(config, "skill_forge_enabled", True):
            verification_early = self._verify_final(user_message, final_content)
            if verification_early is not None:
                emit("verification", verification_early)

        # Skill forge (architecture upgrade): evaluate → distill → validate → install
        skill_created = None
        if getattr(config, "skill_forge_enabled", True):
            try:
                from .skill_forge import skill_forge

                emit("skill_harvest_started", {"steps": steps, "turns": len(self.trajectory)})
                skill_created = skill_forge.harvest(
                    user_message,
                    self.trajectory,
                    verification=verification_early,
                    tool_results=all_tool_results,
                    session_id=self.session_id,
                    final_answer=final_content,
                )
                if skill_created.get("created") or skill_created.get("installed"):
                    emit(
                        "skill_created",
                        {
                            "name": skill_created.get("name"),
                            "path": skill_created.get("path"),
                            "stage": skill_created.get("stage"),
                            "evaluation": skill_created.get("evaluation"),
                        },
                    )
                    logger.info(
                        f"[SkillForge] {skill_created.get('stage') or 'installed'}: "
                        f"{skill_created.get('name') or skill_created.get('merged_into')}"
                    )
                else:
                    emit(
                        "skill_skipped",
                        {
                            "stage": skill_created.get("stage"),
                            "reasons": (skill_created.get("evaluation") or {}).get("reasons"),
                            "merged_into": skill_created.get("merged_into"),
                        },
                    )
            except Exception as e:
                record_issue("skill_forge", "harvest", e, retryable=False, fallback="legacy auto-skill path")
                logger.warning(f"[SkillForge] skipped ({e}) - falling back to legacy auto-skill")
                skill_created = None
        if skill_created is None and skill_manager.should_create_skill(self.trajectory):
            logger.info("[Skill] Complex trajectory detected, auto-creating skill...")
            skill_created = skill_manager.create_skill_from_trajectory(self.trajectory, self.session_id)

        # Curate memory heuristic
        try:
            if "remember" in user_message.lower() or len(all_tool_results) >= 2:
                memory.curate_memory(
                    key=f"session_{self.session_id[:8]}_topic",
                    value=user_message[:200] + " -> " + final_content[:300],
                    source_session=self.session_id,
                    importance=6,
                )
        except Exception as exc:
            record_issue("memory", "curate", exc, retryable=False, fallback="turn not curated into memory")

        # Memory 2.0 (architecture upgrade): auto-persist typed memories
        self._persist_memory2(user_message, final_content, all_tool_results)

        # Optional autonomous verify gate (non-blocking metadata)
        verification = verification_early

        telemetry = self._turn_telemetry(
            started=turn_started,
            steps=steps,
            tools=len(all_tool_results),
            usage=turn_usage,
            finish_reason=final_finish_reason,
            returned_model=last_returned_model,
            strategy=strategy,
        )
        emit(
            "turn_finished",
            {
                "steps": steps,
                "tools": len(all_tool_results),
                "chars": len(final_content or ""),
                "skill": (skill_created or {}).get("name"),
                "verified": (verification or {}).get("verified"),
                "telemetry": telemetry,
            },
        )
        return {
            "session_id": self.session_id,
            "response": final_content,
            "tool_results": all_tool_results,
            "tool_calls": [tr["tool"] for tr in all_tool_results],
            "steps": steps,
            "max_steps": self.max_steps,
            "skill_created": skill_created,
            "memory_results": memory_results[:3] if memory_results else [],
            "tools_available": len(self.tools),
            "plan": plan.to_dict() if plan else None,
            "strategy": strategy,
            "strategy_meta": strategy_meta,
            "router": routed,
            "project": self.project,
            "verification": verification,
            "refused": self._turn_refusal,
            "waiting_for_approval": pending_approval,
            "waiting_for_acknowledgement": pending_acknowledgement,
            "status": (
                "waiting_for_approval"
                if pending_approval
                else "waiting_for_acknowledgement"
                if pending_acknowledgement
                else "done"
            ),
            "events": None,
            "telemetry": telemetry,
        }

    def chat(
        self,
        user_message: str,
        *,
        on_event=None,
        stream: bool = False,
        should_cancel=None,
        steer_source=None,
    ) -> dict[str, Any]:
        """Run a turn while updating Rover' durable identity/presence layer.

        The existing ReAct loop remains the execution owner. This thin wrapper
        only adds continuity: a user sees Rover move through operational states,
        and the next turn receives a short, grounded continuity block.
        """
        from .presence import get_presence

        presence = get_presence()
        job_context: dict[str, str] = {}
        try:
            from gateway.queue import current_job_context

            job_context = current_job_context() or {}
        except Exception:
            # CLI/direct agent calls do not run inside the gateway queue.
            job_context = {}
        run_id = job_context.get("run_id", "")
        user_id = str(getattr(self, "user_id", "") or "default")
        goal = str(user_message or "").strip()
        presence.begin_turn(
            goal,
            session_id=self.session_id,
            run_id=run_id,
            user_id=user_id,
        )

        def presence_event(event_type: str, data: dict | None = None) -> None:
            data = data or {}
            try:
                if event_type in {"step_started", "tool_call", "tools_expanded"}:
                    # Name the tool that is actually running; a bare event name
                    # ("working · tool call") told the person nothing.
                    tool = str(data.get("tool") or "").strip()
                    detail = f"working · {tool}" if tool else f"working · {event_type.replace('_', ' ')}"
                    presence.activity(
                        "working",
                        detail=detail,
                        session_id=self.session_id,
                        run_id=run_id,
                        user_id=user_id,
                        goal=goal,
                    )
                elif event_type == "tool_result":
                    # The tool just reported: keep its detail visible instead of
                    # immediately replacing it with "thinking". Only last_seen
                    # moves, and touch() throttles disk writes.
                    presence.touch(user_id=user_id)
                elif event_type in {"step_observed", "llm_delta"}:
                    # Keep the status alive without emitting a disk write for
                    # every streamed token (touch() persists at most every 2 s
                    # while the visible detail is unchanged).
                    presence.touch(detail="thinking", user_id=user_id)
                elif event_type == "verification":
                    presence.activity(
                        "verifying",
                        detail="checking the result",
                        session_id=self.session_id,
                        run_id=run_id,
                        user_id=user_id,
                        goal=goal,
                    )
                elif event_type == "skill_harvest_started":
                    presence.activity(
                        "learning",
                        detail="turn complete · distilling a reusable skill",
                        session_id=self.session_id,
                        run_id=run_id,
                        user_id=user_id,
                        goal=goal,
                    )
                elif event_type == "approval_required":
                    presence.activity(
                        "waiting_approval",
                        detail="waiting for your approval",
                        session_id=self.session_id,
                        run_id=run_id,
                        user_id=user_id,
                        goal=goal,
                    )
            except Exception:
                pass
            if on_event is not None:
                on_event(event_type, data)

        result: dict[str, Any] | None = None
        try:
            result = self._chat_impl(
                user_message,
                on_event=presence_event,
                stream=stream,
                should_cancel=should_cancel,
                steer_source=steer_source,
            )
            waiting = bool(result.get("waiting_for_approval")) or result.get("status") == "waiting_for_approval"
            failed = (
                bool(result.get("error")) or result.get("mission_failed") is True or result.get("status") in {"failed", "blocked"}
            )
            failure = result.get("failure") if isinstance(result.get("failure"), dict) else {}
            failure_reason = str(result.get("error") or failure.get("reason") or "")
            presence.finish_turn(
                goal=goal,
                response=str(result.get("response") or result.get("final_answer") or ""),
                session_id=self.session_id,
                run_id=run_id,
                user_id=user_id,
                success=not failed,
                waiting_for_approval=waiting,
                error=failure_reason if failed else "",
            )
            return result
        except Exception as exc:
            presence.finish_turn(
                goal=goal,
                response="",
                session_id=self.session_id,
                run_id=run_id,
                user_id=user_id,
                success=False,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise

    def _persist_memory2(self, user_message: str, final_content: str, tool_results: list[dict]) -> None:
        """Auto-persist typed memories after a turn (best-effort, offline-safe)."""
        if not getattr(config, "memory2_enabled", True):
            return
        try:
            project = self.project
            # episodic: what happened this turn
            n_tools = len(tool_results)
            failed = sum(1 for tr in tool_results if "error" in str(tr.get("result", "")).lower()[:300])
            memory.remember(
                "episodic",
                f"User asked: {user_message[:200]}. Agent used {n_tools} tool(s) and {'failed' if failed else 'succeeded'}.",
                project=project,
                success=(failed == 0),
            )
            # semantic: explicit facts / preferences
            low = user_message.lower()
            if any(k in low for k in ("remember that", "i prefer", "i like", "my name is", "i use", "my favorite")):
                memory.remember("semantic", user_message[:300], project=project, importance=7)
            # procedural: successful multi-tool sequences become recipes
            if n_tools >= 2 and failed == 0:
                chain = " -> ".join(tr["tool"] for tr in tool_results[:5])
                memory.remember(
                    "procedural",
                    f"For '{user_message[:120]}', a working tool sequence: {chain}",
                    project=project,
                    success=True,
                )
        except Exception as exc:
            record_issue("memory", "memory2_persist", exc, retryable=False, fallback="typed memories for this turn not persisted")

    def _verify_final(self, user_message: str, final_content: str) -> dict:
        """Lightweight verification of the final answer (autonomous gate)."""
        try:
            from .verifiers import MarkerVerifier

            v = MarkerVerifier().verify(user_message, final_content)
            return {"verified": v.get("ok", True), "problems": v.get("problems", [])}
        except Exception as e:
            return {"verified": True, "error": str(e)}

    def autonomous(
        self, task: str, max_repairs: int = 2, *, on_event=None, should_cancel=None, steer_source=None
    ) -> dict[str, Any]:
        """Run a goal through the universal mission runtime.

        This used to spin up a private ``AutonomousRunner`` — a second,
        weaker autonomous system that ran in parallel with the MissionEngine
        (different budget, different verification, different repair loop), so
        behavior depended on which entry point a request happened to use.
        ``autonomous()`` now routes through the same MissionEngine the
        mission API, gateway queue and CLI use; each DAG stage reuses THIS
        agent's ReAct loop (session memory, model and profile preserved),
        with evidence-gated node success and mid-run steering.

        The returned dict keeps the legacy contract (``status``, ``phases``,
        ``steps``, ``verified``, ``repairs``, ``final_answer``) and adds the
        canonical ``response`` plus the full mission report under ``mission``.

        Set ``ROVER_MISSION_RUNTIME=0`` to fall back to the old
        AutonomousRunner path.
        """
        from .runtime import execute as runtime_execute

        return runtime_execute(
            task,
            agent=self,
            prefer="mission",
            max_repairs=max_repairs,
            on_event=on_event,
            should_cancel=should_cancel,
            steer_source=steer_source,
        )

    def _maybe_fleet_distribute(self, user_message: str) -> dict[str, Any] | None:
        """
        In multi-agent / multi-chat modes, auto-dispatch hard goals across
        multiple models and API keys via the model fleet.
        Skip for short greetings / simple questions.
        """
        msg = (user_message or "").strip()
        if len(msg) < 40:
            return None
        # Explicit commands
        lower = msg.lower()
        force = any(
            k in lower
            for k in (
                "multi model",
                "multi-model",
                "multiple models",
                "multiple ai",
                "fleet",
                "fanout",
                "debate",
                "no matter how",
                "use all keys",
                "use multiple",
            )
        )
        complexish = (
            force or len(msg) > 120 or any(k in lower for k in ("research", "compare", "plan", "analyze", " and ", "1.", "2."))
        )
        if not complexish:
            return None

        try:
            from .model_fleet import model_fleet

            workers = model_fleet.list_workers().get("count", 0)
            if workers < 2 and not force:
                return None

            strategy = "auto"
            try:
                # Deterministic orchestrator (Phase 4): table-driven strategy
                from .counsel.router import router as _router

                strategy = _router.fleet_strategy(msg, mode=self.mode.value)
            except Exception:
                strategy = "fanout" if self.mode == AgentMode.MULTI_CHAT else "auto"

            logger.info(f"[Fleet] Multi-mode dispatch strategy={strategy} workers≈{workers}")
            try:
                task_tracker.update_agent(
                    self.agent_tracker_id,
                    status="running",
                    progress=f"Fleet {strategy} across models/keys",
                )
            except Exception:
                pass

            result = model_fleet.auto_distribute(msg, strategy=strategy, max_workers=4)
            final = result.get("consensus") or result.get("merged") or (result.get("winner") or {}).get("response") or ""
            if not final and result.get("results"):
                chunks = []
                for r in result["results"]:
                    if r.get("success") and r.get("response"):
                        chunks.append(f"### {r.get('model')}\n{r['response'][:1500]}")
                final = "\n\n".join(chunks) if chunks else str(result.get("error") or "Fleet finished with no text")

            memory.add_session_message(self.session_id, "user", user_message)
            memory.add_session_message(self.session_id, "assistant", final)
            self.trajectory.append({"role": "user", "content": user_message, "tool_calls": []})
            self.trajectory.append({"role": "assistant", "content": final, "tool_calls": []})

            try:
                task_tracker.update_agent(self.agent_tracker_id, status="idle", progress="Fleet done", task="idle")
            except Exception:
                pass

            return {
                "session_id": self.session_id,
                "response": final,
                "tool_results": [
                    {
                        "tool": "fleet_distribute_task",
                        "args": {"goal": msg, "strategy": strategy},
                        "result": {
                            "mode": result.get("mode"),
                            "success": result.get("success"),
                            "workers_used": result.get("workers_used") or len(result.get("results") or []),
                            "subtasks": result.get("subtasks"),
                        },
                    }
                ],
                "tool_calls": ["fleet_distribute_task"],
                "steps": 1,
                "max_steps": self.max_steps,
                "fleet": result,
                "mode": self.mode.value,
                "tools_available": len(self.tools),
            }
        except Exception as e:
            logger.warning(f"[Fleet] dispatch skipped: {e}")
            return None

    def new_session(self):
        """Start fresh conversation - /new"""
        self.session_id = f"session_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{str(uuid.uuid4())[:6]}"
        self.trajectory = []
        logger.info(f"[Rover] New session {self.session_id}")
        return self.session_id


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Rover - Self-improving AI")
    parser.add_argument(
        "--model",
        default=config.model,
        help="Model: ollama/llama3.1:8b, groq/..., hf/..., mock/mock",
    )
    args = parser.parse_args()

    agent = RoverAgent(model=args.model)
    print(f"Rover ready. Model {args.model}. Type /new, /skills, /model, /tools, /exit")
    while True:
        try:
            user_input = input("\nYou> ").strip()
            if not user_input:
                continue
            if user_input.lower() in ("/exit", "exit", "quit"):
                break
            if user_input.lower().startswith("/new"):
                agent.new_session()
                print("New session started")
                continue
            if user_input.lower().startswith("/skills"):
                skills = skill_manager.list_skills()
                print(f"Skills ({len(skills)}):")
                for s in skills:
                    print(f" - {s['name']}: {s['description'][:100]}")
                continue
            if user_input.lower().startswith("/tools"):
                info = tool_registry.list_tools()
                print(f"Tools: {info['count']}")
                print(", ".join(info["tools"][:40]), "...")
                continue
            if user_input.lower().startswith("/model"):
                parts = user_input.split()
                if len(parts) > 1:
                    agent = RoverAgent(model=parts[1])
                    print(f"Switched to {parts[1]}")
                else:
                    print(f"Current model: {agent.model_name}")
                continue

            result = agent.chat(user_input)
            print(f"\nRover> {result['response']}")
            if result["tool_results"]:
                print(f"[Tools used ({result.get('steps')} steps): {', '.join([tr['tool'] for tr in result['tool_results']])}]")
            if result["skill_created"] and result["skill_created"].get("created"):
                print(f"[New skill created: {result['skill_created']['name']}]")

        except KeyboardInterrupt:
            print("\nUse /exit to quit")
        except Exception as e:
            print(f"Error: {e}")


# --------------------------------------------------------------------- helpers
def _delta_sink(emit, step: int):
    """on_delta callback: forward model tokens as llm_delta events."""

    def _on_delta(piece: str) -> None:
        emit("llm_delta", {"step": step, "text": (piece or "")[:2000]})

    return _on_delta


def _result_failed(result: Any) -> bool:
    try:
        from .tool_registry import tool_registry

        return bool(tool_registry._looks_like_error(result))
    except Exception:
        if isinstance(result, dict):
            return result.get("success") is False or bool(result.get("error"))
        return False


REFUSAL_CODES = frozenset({"POLICY_DENIED", "PERMISSION_DENIED"})

#: Commands that only ask "what is in this folder?" — the one shape a read-only
#: file tool answers identically, so a refused shell can still be answered.
_LISTING_COMMAND = re.compile(r"^\s*(?:ls|dir|get-childitem|gci)\b(.*)$", re.IGNORECASE)


def _refusal_of(result: Any) -> dict[str, Any] | None:
    """The refusal a tool result carries, or None when it is not one."""
    if not isinstance(result, dict):
        return None
    code = str(result.get("error_code") or "")
    if code not in REFUSAL_CODES:
        return None
    permission = result.get("permission") if isinstance(result.get("permission"), dict) else {}
    decision = str(permission.get("decision") or "")
    if not decision and code == "PERMISSION_DENIED":
        decision = "deny"
    if not decision and not result.get("plain"):
        # A legacy text-classified "denied" (an OS "Access is denied", say) is
        # not the permission gate's answer; the turn keeps its normal shape.
        return None
    plain = str(result.get("plain") or result.get("error_message") or result.get("error") or "").strip()
    return {
        "tool": str(result.get("tool") or ""),
        "error_code": code,
        "decision": decision or "deny",
        "plain": plain or "That action needs your approval before it can run.",
    }


def _listing_target(command: str) -> str | None:
    """The path a plain directory-listing command names, or None."""
    text = str(command or "").strip()
    if not text or any(token in text for token in ("|", ">", "<", "&&", ";", "&")):
        return None
    match = _LISTING_COMMAND.match(text)
    if not match:
        return None
    rest = match.group(1).strip().strip("\"'")
    words = [word for word in re.split(r"\s+", rest) if word and not word.startswith("-")]
    if len(words) > 1:
        return None
    return words[0] if words else "."


def _preview(result: Any, limit: int = 400) -> str:
    try:
        text = json.dumps(result, ensure_ascii=False, default=str)
    except Exception:
        text = str(result)
    return text[:limit]


def _safe_trunc_args(args: Any, limit: int = 300) -> dict[str, Any]:
    """Argument summary safe to publish to a dashboard (no long blobs)."""
    if not isinstance(args, dict):
        return {"value": str(args)[:limit]}
    out: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, str):
            out[k] = v[:160] + ("…" if len(v) > 160 else "")
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        else:
            out[k] = str(v)[:120]
    return out
