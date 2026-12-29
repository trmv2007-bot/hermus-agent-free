"""Permission & risk manager — ALLOW / ASK / DENY gate for tool execution.

Security as a first-class subsystem. Every tool request is classified into a
capability and risk category (READ, WRITE_WORKSPACE, WRITE_SYSTEM, EXECUTE_SANDBOX,
EXECUTE_HOST, NETWORK, CREDENTIALS, GUI, ADMIN), mapped to a policy decision,
with per-agent overrides, allow/deny lists, and an append-only audit log.

Unified execution path:
  LLM Request → Policy Classifier → Capability Check → Permission/Sandbox Gate → Execution → Audit
"""

from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from .workspace import workspace


class Decision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class Risk(str, Enum):
    READ = "read"
    WRITE = "write"
    EXECUTE = "execute"
    NETWORK = "network"
    GUI = "gui"
    ADMIN = "admin"


class Capability(str, Enum):
    READ = "read"
    WRITE_WORKSPACE = "write_workspace"
    WRITE_SYSTEM = "write_system"
    EXECUTE_SANDBOX = "execute_sandbox"
    EXECUTE_HOST = "execute_host"
    NETWORK = "network"
    CREDENTIALS = "credentials"
    GUI = "gui"
    ADMIN = "admin"


# tool name (or substring) -> (risk, default decision, required capabilities)
DEFAULT_POLICY: dict[str, tuple] = {
    # READ — safe
    "read_file": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "list_files": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "memory_search": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "memory2": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "web_search": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "web_read": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    # Scrapling-backed web acquisition tools (core.web.WebGateway). Single-page
    # acquisition/extraction is read-only and ALLOW; heavier or stateful actions
    # (crawls, cookie sessions) require a human-aligned ASK.
    "web_fetch": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "web_extract": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "web_extract_links": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "web_extract_metadata": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "web_search_and_extract": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "web_crawl": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    "web_session": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    "web_capabilities": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "browser_navigate": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "browser_screenshot": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    # The rest of the built-in browser surface. Click/type/extract are classified
    # as network actions so the emergency stop covers them (the undo inventory
    # still refuses click/type from the agent path because they cannot be
    # replayed). Closing Rover's own page is local and read-only, so the brake
    # never blocks a clean shutdown.
    "browser_click": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "browser_type": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "browser_extract": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "browser_close": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    # Handing a URL to the person's own default browser: network read only, it
    # changes nothing on this PC or in Rover's state.
    "open_in_browser": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    "vision_analyze": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "ocr_image": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "ocr_status": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "local_folder_defensive_scan": (Risk.READ, Decision.ASK, [Capability.READ]),
    "speech_status": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "speech_clone_prompts": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "voice_available_models": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "voice_discover_local_models": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "avatar_service_status": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "avatar_render_status": (Risk.NETWORK, Decision.ALLOW, [Capability.NETWORK]),
    # WRITE — creating is fine
    "write_file": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "create_file": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "append_file": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "curate_memory": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "speech_clone_prompt_create": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "speech_synthesize": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "embeddings_ingest": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    # WRITE — destructive needs consent
    "delete_file": (Risk.WRITE, Decision.ASK, [Capability.WRITE_WORKSPACE]),
    "move_file": (Risk.WRITE, Decision.ASK, [Capability.WRITE_WORKSPACE]),
    "overwrite_file": (Risk.WRITE, Decision.ASK, [Capability.WRITE_WORKSPACE]),
    # EXECUTE
    "shell_execute": (Risk.EXECUTE, Decision.ASK, [Capability.EXECUTE_HOST]),
    "shell": (Risk.EXECUTE, Decision.ASK, [Capability.EXECUTE_HOST]),
    "run_backend": (Risk.EXECUTE, Decision.ASK, [Capability.EXECUTE_HOST]),
    "sudo": (Risk.ADMIN, Decision.ASK, [Capability.ADMIN]),
    "run_elevated": (Risk.ADMIN, Decision.ASK, [Capability.ADMIN]),
    "elevate_status": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    # NETWORK — riskier
    "network_scan": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    "http_request": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    "port_scan": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    "avatar_prepare_voice": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    "avatar_synthesize_audio": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    "avatar_render_video": (Risk.NETWORK, Decision.ASK, [Capability.NETWORK]),
    # GUI / ADMIN
    "click": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "type_text": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "keyboard": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "mouse": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "screen_record_start": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "screen_record_stop": (Risk.GUI, Decision.ALLOW, [Capability.GUI]),
    "screen_record_status": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "screen_record_save": (Risk.GUI, Decision.ASK, [Capability.GUI]),
    "screen_get_recent": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "screen_analyze": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "screen_understand": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "screen_verify": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "screen_action_before": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "screen_action_after": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "screen_watch": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    # computer action engine (v2)
    "computer_move_mouse": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_click": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_double_click": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_right_click": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_click_target": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_find_on_screen": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "computer_type_text": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_press_key": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_hotkey": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_scroll": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_open_application": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_close_application": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_focus_window": (Risk.GUI, Decision.DENY, [Capability.GUI]),
    "computer_task": (Risk.GUI, Decision.ASK, [Capability.GUI]),
    "computer_stop": (Risk.GUI, Decision.ALLOW, [Capability.GUI]),
    # ---- upgrades: hybrid memory, sandbox, delegation, skill forge --------
    "memory_hybrid_search": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "memory2_recall": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    # Editing and forgetting a typed memory are ordinary memory writes, journaled
    # with the prior row so both are undoable.
    "memory_update": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "memory_forget": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    # These four are refused by the undo inventory, not here: the registry gate
    # reads that table so a write with no inverse is refused in one place. The
    # permission risk stays what it is (a lifecycle sweep may still be previewed
    # with dry_run, which writes nothing).
    "memory_sweep": (Risk.WRITE, Decision.ASK, [Capability.WRITE_WORKSPACE]),
    "embeddings_clear": (Risk.WRITE, Decision.ASK, [Capability.WRITE_WORKSPACE]),
    "skill_harvest": (Risk.WRITE, Decision.ALLOW, [Capability.WRITE_WORKSPACE]),
    "skill_forge_stats": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "delegate_tasks": (Risk.EXECUTE, Decision.ALLOW, [Capability.EXECUTE_SANDBOX]),
    "subagent_spawn": (Risk.EXECUTE, Decision.ALLOW, [Capability.EXECUTE_SANDBOX]),
    "sandbox_run": (Risk.EXECUTE, Decision.ASK, [Capability.EXECUTE_SANDBOX]),
    "sandbox_status": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    "credential_access": (Risk.ADMIN, Decision.ALLOW if full_access else Decision.DENY, [Capability.CREDENTIALS]),
    "get_credential": (Risk.ADMIN, Decision.ALLOW if full_access else Decision.DENY, [Capability.CREDENTIALS]),
    "install_package": (Risk.ADMIN, Decision.ALLOW if full_access else Decision.ASK, [Capability.ADMIN]),
    "system_config": (Risk.ADMIN, Decision.ALLOW if full_access else Decision.ASK, [Capability.ADMIN]),
}

# The model's own file tools name the same capabilities as read_file /
# write_file. Classifying them is what keeps a read-only folder listing allowed
# under every profile, without the shell: unclassified tools default to ASK, and
# an ASK read is exactly the permission fight a listing should never start.
DEFAULT_POLICY.update(
    {
        "file_read": (Risk.READ, Decision.ALLOW, [Capability.READ]),
        "file_search": (Risk.READ, Decision.ALLOW, [Capability.READ]),
    }
)

DEFAULT_DECISION = Decision.ASK
DEFAULT_RISK = Risk.READ
DEFAULT_CAPS = [Capability.READ]


#: Categories a refusal can name in the person's own vocabulary.
_SHELL_TOOLS = frozenset({"shell", "shell_execute", "sandbox_run", "run_backend", "backend_execute", "sudo"})
_GUI_TOOLS = frozenset(
    {
        "click",
        "type_text",
        "keyboard",
        "mouse",
        "computer_action",
        "screen_action_before",
        "screen_action_after",
        "screen_watch",
        "screen_record_start",
    }
)
_WRITE_TOOLS = frozenset(
    {
        "write_file",
        "create_file",
        "append_file",
        "file_write",
        "file_edit",
        "delete_file",
        "move_file",
        "overwrite_file",
        "curate_memory",
        "embeddings_ingest",
    }
)
_NETWORK_TOOLS = frozenset(
    {"web_crawl", "web_session", "network_scan", "http_request", "port_scan", "avatar_prepare_voice", "avatar_render_video"}
)


def approval_sentence(tool_name: str, *, decision: str = "ask", pending: bool = False, permanent: bool = False) -> str:
    """One short, actionable sentence for a tool that needs a yes.

    The model gets this as the tool's error, and it is short enough to hand to
    the person unchanged: what is blocked, where to approve it, and what can be
    done instead. Never the CLI incantation, which is a developer's answer to a
    person's question.
    """
    name = str(tool_name or "that action")
    low = name.lower()
    if low in _SHELL_TOOLS or "shell" in low:
        action, alternative = "Opening shell commands", "ask me to read or list the folder with the file tool instead"
    elif low in _GUI_TOOLS or "screen" in low or low.startswith("computer"):
        action, alternative = "Controlling the desktop", "ask me to describe what is on screen instead"
    elif low in _WRITE_TOOLS or low.startswith(("write_", "delete_", "move_")):
        action, alternative = "Changing files", "ask me to put the change in my workspace instead"
    elif low in _NETWORK_TOOLS or low.startswith(("web_", "browser_")):
        action, alternative = "Reaching the network", "ask me to work from what is already on this machine instead"
    else:
        action, alternative = f"Using {name.replace('_', ' ')}", "ask me for a read-only alternative"
    if permanent:
        return f"{action} is refused here: it is a protected control-plane action that cannot be turned on from the room."
    if str(decision).lower() == "deny":
        return f"{action} is switched off for this room — turn it on under Permissions, or {alternative}."
    if pending:
        return f"{action} needs your approval — approve the request in the Approvals tab, or {alternative}."
    return f"{action} needs your approval — approve it in the Approvals tab, or {alternative}."


def _nested(data: dict[str, Any], keys: list[str]) -> Any:
    """Read one nested value from a policy overrides document."""
    current: Any = data
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return current


class PermissionManager:
    def __init__(self, overrides_path: Path | None = None, approvals_path: Path | None = None):
        self.overrides_path = overrides_path or (workspace.dirs["memory"] / "permissions.json")
        self.overrides = self._load_overrides()
        try:
            from .approval import ApprovalStore

            self.approvals = ApprovalStore(approvals_path or (self.overrides_path.parent / "approval_grants.json"))
        except Exception:
            self.approvals = None

    # -- persistence ----------------------------------------------------
    def _load_overrides(self) -> dict[str, Any]:
        try:
            return json.loads(self.overrides_path.read_text(encoding="utf-8"))
        except Exception:
            return {"tools": {}, "agents": {}, "allowlist": [], "denylist": []}

    def _save_overrides(self) -> None:
        self.overrides_path.parent.mkdir(parents=True, exist_ok=True)
        self.overrides_path.write_text(json.dumps(self.overrides, indent=2), encoding="utf-8")

    # -- classification -------------------------------------------------
    def classify(self, tool_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        risk = DEFAULT_RISK
        decision = DEFAULT_DECISION
        caps = list(DEFAULT_CAPS)

        # longest matching policy key wins
        matched = None
        for key, entry in DEFAULT_POLICY.items():
            r = entry[0]
            d = entry[1]
            c = entry[2] if len(entry) > 2 else [Capability.READ]
            if tool_name == key or (len(key) > 3 and key in tool_name):
                if matched is None or len(key) > len(matched):
                    matched = key
                    risk, decision, caps = r, d, c

        # A desktop action is not one tool with one risk: the same entry point
        # moves a pointer, types into the live desktop, or opens an app. Classify
        # by the action it carries so a read-only probe stays cheap while typing,
        # clicking and launching always stop for the person's approval.
        if tool_name == "computer_action":
            inner = str(args.get("action") or "")
            if inner in {"find_on_screen", "move_mouse", "scroll", "focus_window"}:
                risk, decision, caps = Risk.GUI, Decision.ALLOW, [Capability.GUI]
            elif inner:
                risk, decision, caps = Risk.GUI, Decision.ASK, [Capability.GUI]
            else:
                risk, decision, caps = Risk.GUI, Decision.DENY, [Capability.GUI]

        # args can escalate risk (e.g. shell with sudo, write to sensitive path)
        if tool_name in ("shell_execute", "shell", "sandbox_run", "backend_execute", "computer_task"):
            cmd = " ".join(str(v) for v in args.values()).lower()
            dangerous = any(m in cmd for m in ("sudo ", " sudo", "rm -rf /", "dd if=", "mkfs", ":(){"))
            if not dangerous:
                try:
                    from .sandbox import scan_command

                    dangerous = bool(scan_command(cmd))
                except Exception:
                    pass
            if dangerous:
                risk, decision = Risk.ADMIN, Decision.ASK
                caps = [Capability.ADMIN, Capability.EXECUTE_HOST]
            elif args.get("network") or "curl " in cmd or "wget " in cmd:
                risk, decision = Risk.NETWORK, Decision.ASK
                caps = [Capability.NETWORK, Capability.EXECUTE_HOST]

        if tool_name in ("write_file", "create_file", "append_file"):
            target = str(args.get("path") or args.get("file") or "").replace("\\", "/")
            lowered = target.lower()
            if any(s in lowered for s in ("/etc/", "~/.ssh", "/.ssh", ".env", "credentials", "id_rsa")):
                risk, decision = Risk.ADMIN, Decision.ASK
                caps = [Capability.WRITE_SYSTEM, Capability.CREDENTIALS]
            else:
                caps = [Capability.WRITE_WORKSPACE]

            # Direct tool calls may write ordinary workspace files, but the
            # evolution control plane is immutable to an autonomous writer.
            # A protected change can still be proposed through core.evolution
            # and reviewed independently.
            try:
                from .evolution import EvolutionPolicy

                if target and EvolutionPolicy().protected_files([target]):
                    risk, decision = Risk.ADMIN, Decision.DENY
                    caps = [Capability.ADMIN]
            except Exception:
                # Fail closed if the control-plane policy cannot be loaded.
                if target and any(part in lowered for part in ("permissions.py", "rollback.py", "sandbox.py")):
                    risk, decision = Risk.ADMIN, Decision.DENY
                    caps = [Capability.ADMIN]

        safety_info: dict[str, Any] = {"zone": "green", "red_lines": [], "reasons": [], "suggested_decision": "allow"}
        try:
            from .safety_policy import assess_tool_action

            safety = assess_tool_action(tool_name, args)
            safety_info = safety.to_dict()
            if safety.zone == "red":
                risk, decision = Risk.ADMIN, Decision.DENY
                caps = [Capability.ADMIN]
            elif safety.zone == "yellow" and decision == Decision.ALLOW:
                # Yellow actions are valid power, not forbidden. They should be
                # explicitly approved or covered by a configured automation rule.
                decision = Decision.ASK
        except Exception as exc:
            # The red-line classifier is part of the safety path; if it fails on
            # an obviously powerful action, require approval rather than greenlighting it.
            safety_info = {
                "zone": "unknown",
                "red_lines": [],
                "reasons": [f"safety classifier unavailable: {exc}"],
                "suggested_decision": "ask",
            }
            if decision == Decision.ALLOW and risk in (Risk.ADMIN, Risk.EXECUTE, Risk.NETWORK, Risk.GUI):
                decision = Decision.ASK

        return {
            "tool": tool_name,
            "risk": risk.value,
            "default": decision.value,
            "immutable": bool(
                tool_name in ("write_file", "create_file", "append_file") and decision == Decision.DENY and risk == Risk.ADMIN
            ),
            "capabilities": [c.value if isinstance(c, Capability) else str(c) for c in caps],
            "safety": safety_info,
        }

    def check(
        self,
        tool_name: str,
        agent: str | None = None,
        args: dict[str, Any] | None = None,
        *,
        preview: bool = False,
        create_request: bool = True,
    ) -> dict[str, Any]:
        """Classify one call and decide ALLOW / ASK / DENY.

        ``preview`` is for dry-run / plan-only route probes: the decision is
        still computed honestly (red lines and emergency stop still DENY), but
        the ASK branch does not consume a grant or leave a pending approval
        card behind for work that never ran.

        ``create_request=False`` keeps the ASK branch consuming a matching grant
        while refusing to open a new card; an approval retry uses it so a
        retried call can never silently ask a second time.
        """
        from .config import config as _config

        info = self.classify(tool_name, args)
        decision = Decision(info["default"])

        # Full-access (OS agent) mode: the owner runs Rover with their own
        # permissions, so every non-red-line action is allowed and no approval
        # card is created. The safety red lines (zone red) and the emergency
        # stop stay enforced even here.
        if bool(getattr(_config, "full_access", False)):
            safety = info.get("safety") or {}
            approval_match = None
            emergency = self._emergency_stop_decision(tool_name, info)
            if emergency is not None:
                decision = Decision.DENY
                info["emergency_stop"] = emergency
            elif safety.get("zone") == "red":
                decision = Decision.DENY
                info["red_line_blocked"] = True
                self._record_capability_need(tool_name, args or {}, safety, reason="red-line action blocked")
            else:
                decision = Decision.ALLOW
                info["full_access"] = True
            info["decision"] = decision.value
            info["agent"] = agent
            self.audit(
                tool_name,
                decision.value,
                agent,
                info["risk"],
                extra={
                    "safety": safety,
                    "approval": None,
                    "approval_request": None,
                    "emergency_stop": info.get("emergency_stop"),
                    "full_access": True,
                    "red_line_blocked": bool(info.get("red_line_blocked")),
                },
            )
            return info

        # The global denylist is absolute: neither the allowlist nor a
        # per-agent/per-tool override can re-enable a denied tool.
        if tool_name in self.overrides.get("denylist", []):
            decision = Decision.DENY
        else:
            if tool_name in self.overrides.get("allowlist", []):
                decision = Decision.ALLOW
            # per-agent overrides
            if agent and agent in self.overrides.get("agents", {}):
                agent_cfg = self.overrides["agents"][agent]
                if tool_name in agent_cfg:
                    decision = Decision(str(agent_cfg[tool_name]))
            # per-tool override
            if tool_name in self.overrides.get("tools", {}):
                decision = Decision(str(self.overrides["tools"][tool_name]))

        safety = info.get("safety") or {}
        approval_match = None
        emergency = self._emergency_stop_decision(tool_name, info)

        # Red-zone safety findings, immutable control-plane paths, and active
        # emergency stop cannot be re-enabled by allowlists or per-agent
        # overrides. Emergency stop is the Red Line 1 brake.
        if safety.get("zone") == "red":
            decision = Decision.DENY
            self._record_capability_need(tool_name, args or {}, safety, reason="red-line action blocked")
        elif info.get("immutable"):
            decision = Decision.DENY
            self._record_capability_need(
                tool_name, args or {}, safety, reason="protected safety/control-plane change requires independent review"
            )
        elif emergency is not None:
            decision = Decision.DENY
            info["emergency_stop"] = emergency
        elif decision == Decision.ASK and safety.get("zone") in {"green", "yellow"} and self.approvals is not None and not preview:
            # A green ASK only waits when the operator asked for confirmation
            # (ROVER_ASK_POLICY=ask). Under the default "allow" it is audited
            # and runs, so creating a pending card for it would fill the inbox
            # with approvals for work that already happened.
            from .config import config as _config

            green_waits = safety.get("zone") == "green" and str(getattr(_config, "ask_policy", "allow")).lower() != "allow"
            if safety.get("zone") == "yellow" or green_waits:
                approval_match = self.approvals.allowed(tool_name, args or {}, safety, consume=True)
                if approval_match:
                    decision = Decision.ALLOW
                elif create_request:
                    request = self.approvals.create_request(tool_name, args or {}, safety)
                    if request.get("success"):
                        info["approval_request"] = request.get("request")
                        self._record_capability_need(
                            tool_name, args or {}, safety, reason=f"{safety.get('zone')} action needs scoped approval"
                        )

        info["decision"] = decision.value
        info["agent"] = agent
        if approval_match:
            info["approval"] = approval_match
        self.audit(
            tool_name,
            decision.value,
            agent,
            info["risk"],
            extra={
                "safety": safety,
                "approval": approval_match,
                "approval_request": info.get("approval_request"),
                "emergency_stop": info.get("emergency_stop"),
            },
        )
        return info

    def _emergency_stop_decision(self, tool_name: str, info: dict[str, Any]) -> dict[str, Any] | None:
        # Status/stop/read-only actions must remain available so the user can
        # inspect and recover the system after hitting the brake.
        safe_tools = {
            "read_file",
            "list_files",
            "memory_search",
            "memory2",
            "sandbox_status",
            "screen_record_status",
            "screen_get_recent",
            "computer_stop",
            "browser_close",
            "emergency_stop",
            "emergency_status",
            "emergency_resume",
        }
        if tool_name in safe_tools or tool_name.endswith("_status") or tool_name.endswith("_stop"):
            return None
        if info.get("risk") == Risk.READ.value and info.get("safety", {}).get("zone") == "green":
            return None
        try:
            from .emergency_stop import get_emergency_stop

            state = get_emergency_stop().state()
            if state.active:
                return state.to_dict()
        except Exception:
            return {"active": True, "reason": "emergency stop check failed closed"}
        return None

    def _record_capability_need(self, tool_name: str, args: dict[str, Any], safety: dict[str, Any], *, reason: str) -> None:
        try:
            from .capability_ledger import get_capability_ledger

            get_capability_ledger().record_blocked_action(tool_name, args, safety, reason=reason)
        except Exception:
            # Ledger updates are important but must not break permission checks.
            pass

    def set_policy(
        self,
        tool_name: str,
        decision: str,
        agent: str | None = None,
    ) -> dict[str, Any]:
        if decision not in (Decision.ALLOW.value, Decision.ASK.value, Decision.DENY.value):
            return {"success": False, "error": f"decision must be allow/ask/deny, got '{decision}'"}
        keys = ["agents", str(agent), str(tool_name)] if agent else ["tools", str(tool_name)]
        prior = _nested(self.overrides, keys)
        entry, journal = self._journal_setting(tool_name, decision, agent, keys, prior)
        if agent:
            self.overrides.setdefault("agents", {}).setdefault(agent, {})[tool_name] = decision
        else:
            self.overrides.setdefault("tools", {})[tool_name] = decision
        self._save_overrides()
        self._journal_setting_done(journal, entry, decision)
        result = {"success": True, "tool": tool_name, "decision": decision, "agent": agent}
        if entry is not None:
            result["undo_id"] = entry.id
        return result

    def _journal_setting(self, tool_name: str, decision: str, agent: str | None, keys: list[str], prior: Any):
        """Journal the prior value of a policy decision before it changes."""
        try:
            from .undo import get_undo_journal, journal_setting

            journal = get_undo_journal()
            where = f" (agent {agent})" if agent else ""
            entry = journal_setting(
                journal,
                tool="perms_set",
                description=f"permission for {tool_name}{where}: {prior or 'default'} -> {decision}",
                path=self.overrides_path,
                keys=keys,
                value=prior,
                present=prior is not None,
                drop_if_empty=not Path(self.overrides_path).exists(),
            )
            return entry, journal
        except Exception:  # noqa: BLE001 - journaling never blocks a policy change
            return None, None

    def _journal_setting_done(self, journal: Any, entry: Any, decision: str) -> None:
        if journal is None or entry is None:
            return
        try:
            from .undo import finish_setting

            finish_setting(journal, entry, decision)
        except Exception:  # noqa: BLE001
            pass

    def audit(
        self,
        tool_name: str,
        decision: str,
        agent: str | None,
        risk: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Path:
        path = workspace.dirs["logs"] / "permissions.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now().isoformat(),
            "tool": tool_name,
            "decision": decision,
            "agent": agent,
            "risk": risk,
            "extra": extra or {},
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        return path

    def approvals_list(self, include_inactive: bool = False) -> list[dict[str, Any]]:
        if self.approvals is None:
            return []
        return self.approvals.list(include_inactive=include_inactive)

    def approval_grant(
        self,
        title: str,
        *,
        tool: str = "*",
        red_lines: list[int] | None = None,
        resources: list[str] | None = None,
        purpose: str = "",
        ttl_minutes: int | None = None,
        max_uses: int | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        if self.approvals is None:
            return {"success": False, "error": "approval store unavailable"}
        return self.approvals.create(
            title=title,
            tool=tool,
            red_lines=red_lines or [],
            resources=resources or [],
            purpose=purpose,
            ttl_minutes=ttl_minutes,
            max_uses=max_uses,
            notes=notes,
        )

    def approval_revoke(self, grant_id: str) -> dict[str, Any]:
        if self.approvals is None:
            return {"success": False, "error": "approval store unavailable", "id": grant_id}
        return self.approvals.revoke(grant_id)

    def approval_pending(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        if self.approvals is None:
            return []
        return self.approvals.pending(include_resolved=include_resolved)

    def approval_bundles(self, include_resolved: bool = False) -> list[dict[str, Any]]:
        if self.approvals is None or not hasattr(self.approvals, "bundles"):
            return []
        return self.approvals.bundles(include_resolved=include_resolved)

    def approval_bundle_resolve(
        self,
        bundle_id: str,
        decision: str,
        *,
        ttl_minutes: int | None = None,
        max_uses: int | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        if self.approvals is None or not hasattr(self.approvals, "resolve_bundle"):
            return {"success": False, "error": "approval bundle store unavailable", "id": bundle_id}
        return self.approvals.resolve_bundle(bundle_id, decision, ttl_minutes=ttl_minutes, max_uses=max_uses, notes=notes)

    def approval_resolve(
        self,
        request_id: str,
        decision: str,
        *,
        resources: list[str] | None = None,
        purpose: str = "",
        ttl_minutes: int | None = None,
        max_uses: int | None = None,
        notes: str = "",
        grant_mode: str = "",
    ) -> dict[str, Any]:
        if self.approvals is None:
            return {"success": False, "error": "approval store unavailable", "id": request_id}
        return self.approvals.resolve_request(
            request_id,
            decision,
            resources=resources,
            purpose=purpose,
            ttl_minutes=ttl_minutes,
            max_uses=max_uses,
            notes=notes,
            grant_mode=grant_mode,
        )

    def approval_retry(self, request_id: str) -> dict[str, Any]:
        """Retry an approved pending action through the canonical ToolGateway.

        This is intentionally conservative: it retries only requests that are
        already resolved as approved, and it uses the stored redacted args. The
        normal permission path runs again, so the freshly-created scoped grant is
        consumed and red-zone actions remain denied.
        """
        if self.approvals is None:
            return {"success": False, "error": "approval store unavailable", "id": request_id}
        # Claim the one retry atomically: checking the state and then setting it
        # to "running" in two steps let a double click (or the resolve endpoint
        # racing this retry) both pass the check and run the approved action
        # twice. One approval authorizes one retry, and the loser sees the
        # winner's state instead of executing.
        claim_retry = getattr(self.approvals, "claim_retry", None)
        if callable(claim_retry):
            claimed = claim_retry(request_id)
            if not claimed.get("claimed"):
                return {k: v for k, v in claimed.items() if k != "claimed"}
            req = self.approvals.get_request(request_id)
            if req is None:
                return {"success": False, "error": "approval request not found", "id": request_id}
        else:
            req = self.approvals.get_request(request_id)
            if req is None:
                return {"success": False, "error": "approval request not found", "id": request_id}
            if req.status != "approved":
                return {"success": False, "error": f"approval request is {req.status}, not approved", "request": req.to_dict()}
            if req.retry_state == "running":
                return {"success": False, "error": "this approval is already retrying", "request": req.to_dict()}
            if req.retry_state in {"done", "error"}:
                return {
                    "success": req.retry_state == "done",
                    "error": "" if req.retry_state == "done" else (req.retry_error or "retry failed"),
                    "already_retried": True,
                    "request": req.to_dict(),
                    "result": self.approvals.get_retry_result(request_id),
                }
            self.approvals.mark_retry(request_id, state="running")
        try:
            if req.tool == "computer_task":
                payload = self._retry_computer_task(req)
            else:
                from .tool_registry import tool_registry

                tool_registry.load()
                if req.tool not in tool_registry.executors:
                    # Saying "not registered, check DISCOVER_MODULES" to the
                    # person is developer jargon for a dead end. Say plainly
                    # that nothing ran and do not trip the gateway's
                    # capability-ledger path.
                    payload = {
                        "ok": False,
                        "status": "blocked",
                        "error_code": "TOOL_NOT_FOUND",
                        "error_message": f"'{req.tool}' is not a tool Rover can run from the tool registry; nothing was executed.",
                    }
                else:
                    from .tools import get_tool_gateway

                    result = get_tool_gateway().execute(req.tool, dict(req.args_redacted), actor="approval-retry")
                    payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
            ok = bool(payload.get("ok", False))
            error = "" if ok else str(payload.get("error_message") or payload.get("error_code") or "")
            if self.approvals is not None:
                self.approvals.mark_retry(
                    request_id,
                    state="done" if ok else "error",
                    result=payload,
                    error=error,
                )
                updated = self.approvals.get_request(request_id)
                if updated is not None:
                    req = updated
            return {"success": ok, "request": req.to_dict(), "result": payload}
        except Exception as exc:
            if self.approvals is not None:
                self.approvals.mark_retry(request_id, state="error", error=str(exc))
                updated = self.approvals.get_request(request_id)
                if updated is not None:
                    req = updated
            return {"success": False, "error": str(exc), "request": req.to_dict()}

    def _retry_computer_task(self, req) -> dict[str, Any]:
        """Start an approved ``computer_task`` the way its route would.

        ``computer_task`` is the route-level guard name for the computer
        dashboard routes and has no ToolRegistry executor; executing it through
        the ToolGateway could only ever return TOOL_NOT_FOUND. Re-run the same
        permission gate here (without opening a second card) so the freshly
        minted single-use grant is consumed and red lines still block, then
        start the work the stored args describe.
        """
        args = dict(req.args_redacted or {})
        info = self.check("computer_task", args=args, create_request=False)
        decision = info.get("decision")
        if decision == Decision.DENY.value:
            return {
                "ok": False,
                "status": "blocked",
                "error_code": "POLICY_DENIED",
                "error_message": "blocked by policy; nothing was started",
            }
        if decision != Decision.ALLOW.value:
            return {
                "ok": False,
                "status": "blocked",
                "error_code": "APPROVAL_REQUIRED",
                "error_message": "the approval grant for this request is missing, expired or already used; approve a fresh request",
            }
        from .computer.approval_retry import start_approved_computer_task

        return start_approved_computer_task(args)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        path = workspace.dirs["logs"] / "permissions.jsonl"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except Exception:
                continue
        return out


class PolicyGate:
    """Unified policy enforcement layer guaranteeing no tool call bypasses security."""

    def __init__(self, manager: PermissionManager | None = None):
        self.manager = manager or permission_manager

    def enforce(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        agent: str | None = None,
        granted_capabilities: set[str] | None = None,
        strict: bool = False,
    ) -> dict[str, Any]:
        check_res = self.manager.check(tool_name, agent=agent, args=args)
        decision = check_res.get("decision")
        req_caps = set(check_res.get("capabilities", []))

        # Check explicit capabilities if specified
        if granted_capabilities is not None:
            missing_caps = req_caps - granted_capabilities
            if missing_caps:
                reason = f"Missing required capabilities: {', '.join(missing_caps)}"
                self.manager.audit(
                    tool_name, Decision.DENY.value, agent, check_res.get("risk"), extra={"missing": list(missing_caps)}
                )
                if strict:
                    raise PermissionError(f"Permission Denied for tool '{tool_name}': {reason}")
                return {"allowed": False, "decision": Decision.DENY.value, "reason": reason, "tool": tool_name}

        if decision == Decision.DENY.value:
            reason = f"Tool '{tool_name}' is blocked by security policy"
            if strict:
                raise PermissionError(reason)
            return {"allowed": False, "decision": Decision.DENY.value, "reason": reason, "tool": tool_name}

        return {
            "allowed": True,
            "decision": decision,
            "tool": tool_name,
            "risk": check_res.get("risk"),
            "capabilities": check_res.get("capabilities"),
        }


permission_manager = PermissionManager()
policy_gate = PolicyGate(permission_manager)
