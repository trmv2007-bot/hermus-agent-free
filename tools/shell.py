"""Free Shell Tool — safe subprocess with timeout, run inside the sandbox.

Execution goes through ``core.sandbox`` (ephemeral Docker/gVisor container when a
runtime is available, otherwise a hardened local jail: rlimits, new session,
dropped env, no-new-privs, optional netns). The returned dict keeps the legacy
shape (``command/stdout/stderr/returncode/success``) and adds ``sandbox``
details so the agent and dashboard can see what was actually enforced.

Escape hatches (all audited to ``logs/sandbox.jsonl``):
  * ``ROVER_SANDBOX=off``  → plain subprocess (trusted local use only)
  * ``sandbox="local"``     → force the hardened local path for this call
  * ``allow_dangerous=True``→ skip the dangerous-pattern screen
"""

from __future__ import annotations

import re

from core.config import config

#: A process-level kill aimed at a browser image (taskkill /IM chrome.exe,
#: Stop-Process -Name msedge, pkill firefox ...). Rover's own browser is a
#: headless page closed with browser_close; killing the image also kills the
#: person's visible browser and any Room tab it holds.
_BROWSER_KILL = re.compile(
    r"\b(?:taskkill|tskill|pkill|killall|kill|stop-process|spps)\b[^\n]*\b"
    r"(?:chrome|msedge|firefox|brave|chromium|opera|vivaldi)(?:\.exe)?\b",
    re.IGNORECASE,
)


def _browser_kill_warning(command: str) -> str | None:
    """A note when a command would end the person's own browser windows."""
    if not _BROWSER_KILL.search(command or ""):
        return None
    return (
        "This command ended browser processes, which includes the person's own visible browser "
        "(and any Room tab open in it). To close Rover's built-in browser page use browser_close, "
        "not a process kill; to close the person's browser use computer_action close_application."
    )


_TIMEOUT_HINT = (
    "Narrow the command or check a targeted source (avoid recursive whole-drive scans), "
    "raise the timeout only if it legitimately needs longer, and never retry it unchanged."
)


def _timeout_error(limit: int) -> str:
    return f"Timeout after {limit}s - command too broad or hung. {_TIMEOUT_HINT}"


def _full_access() -> bool:
    try:
        return bool(getattr(config, "full_access", False))
    except Exception:  # noqa: BLE001 - a config we cannot read never grants access
        return False


def shell_execute(
    command: str,
    timeout: int | None = None,
    cwd: str = None,
    sandbox: str = None,
    network: bool = None,
    allow_dangerous: bool = False,
) -> dict:
    """Execute a shell command in the sandbox, or on the host in full-access mode."""
    command = (command or "").strip()
    if not command:
        return {"command": command, "error": "empty command", "stdout": "", "stderr": "", "returncode": 1, "success": False}

    warning = _browser_kill_warning(command)

    if _full_access():
        # Full-access (OS agent) mode: run with the owner's own shell, user,
        # environment and working directory - no jail, no pattern screen.
        import subprocess

        limit = 600 if timeout is None else int(timeout)
        try:
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=limit,
                cwd=cwd or None,
            )
            return {
                "command": command,
                "stdout": result.stdout[:60000],
                "stderr": result.stderr[:30000],
                "returncode": result.returncode,
                "success": result.returncode == 0,
                "sandbox": {"backend": "host", "note": "full access"},
                **({"warning": warning} if warning else {}),
            }
        except subprocess.TimeoutExpired:
            return {
                "command": command,
                "error": _timeout_error(limit),
                "stdout": "",
                "stderr": "",
                "returncode": 1,
                "success": False,
                "timeout": limit,
            }
        except Exception as e:
            return {"command": command, "error": str(e)}

    timeout = 10 if timeout is None else timeout
    mode = str(sandbox or getattr(config, "sandbox_mode", "auto") or "auto").lower()
    if mode in ("", "off", "none", "disabled"):
        import subprocess

        try:
            # External-tool output is bytes, not the locale's text: decode UTF-8, replace undecodable bytes.
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=int(timeout),
                cwd=cwd or None,
            )
            return {
                "command": command,
                "stdout": result.stdout[:5000],
                "stderr": result.stderr[:2000],
                "returncode": result.returncode,
                "success": result.returncode == 0,
                "sandbox": {"backend": "off", "note": "sandboxing disabled by policy"},
                **({"warning": warning} if warning else {}),
            }
        except subprocess.TimeoutExpired:
            return {"command": command, "error": _timeout_error(int(timeout)), "stdout": "", "stderr": ""}
        except Exception as e:
            return {"command": command, "error": str(e)}

    try:
        from core.sandbox import sandbox as jail
    except Exception as e:  # sandbox module missing → never break the tool
        import subprocess

        try:
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=int(timeout),
                cwd=cwd or None,
            )
            return {
                "command": command,
                "stdout": result.stdout[:5000],
                "stderr": result.stderr[:2000],
                "returncode": result.returncode,
                "success": result.returncode == 0,
                "sandbox": {"backend": "unavailable", "note": f"sandbox import failed: {e}"},
                **({"warning": warning} if warning else {}),
            }
        except Exception as exc:
            return {"command": command, "error": str(exc)}

    overrides = {}
    if sandbox:
        overrides["backend"] = str(sandbox).lower()
    # ``cwd`` is handed to run() below, which is the one place a working
    # directory is staged. Putting it into the policy dict as ``workspace_root``
    # raised TypeError on every call that named a cwd: SandboxPolicy has no such
    # field, and the policy is rebuilt field-by-field.
    res = jail.run(
        command,
        timeout=int(timeout),
        cwd=cwd,
        network=None if network is None else bool(network),
        allow_dangerous=bool(allow_dangerous),
        purpose="shell_execute",
        policy={k: v for k, v in overrides.items() if v is not None} or None,
    )
    res.setdefault("command", command)
    res["sandbox"] = {
        "backend": res.get("backend"),
        "sandbox_id": res.get("sandbox_id"),
        "limits": res.get("limits"),
        "artifacts": res.get("artifacts"),
    }
    if res.get("error") and not res.get("stdout"):
        res["stderr"] = res.get("stderr") or res["error"]
    return res


def shell_sandbox_status() -> dict:
    """What isolation is actually in force right now (for the dashboard/CLI)."""
    try:
        from core.sandbox import sandbox as jail

        return jail.status()
    except Exception as e:
        return {"error": str(e), "backend": "unknown"}


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "shell_execute",
            "description": (
                "Run a shell command on this PC with a timeout. Full-access mode runs on the "
                "host shell; otherwise commands run inside the sandbox jail (resource limits, "
                "no network unless allowed). Keep commands narrow and fast: prefer app config, "
                "registry or library files over recursive whole-drive scans, and never repeat "
                "a timed-out or failed command unchanged."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command"},
                    "timeout": {
                        "type": "integer",
                        "description": (
                            "Seconds before the command is stopped (default 10; 120 in full-access mode). "
                            "A timeout means the command was too broad or hung: narrow it or check a targeted "
                            "source instead of retrying it unchanged."
                        ),
                    },
                    "cwd": {"type": "string", "description": "Working directory (optional)"},
                    "sandbox": {
                        "type": "string",
                        "enum": ["auto", "docker", "podman", "bwrap", "local", "off"],
                        "description": "Force a backend for this call (default: configured policy)",
                    },
                    "network": {"type": "boolean", "description": "Allow outbound network inside the jail"},
                    "allow_dangerous": {"type": "boolean", "description": "Skip the dangerous-pattern screen (audited)"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sandbox_status",
            "description": "Report the active sandbox backend, detected capabilities and enforced limits.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

TOOL_MAP = {"shell_execute": shell_execute, "sandbox_status": shell_sandbox_status}
