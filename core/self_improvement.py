"""Self-Improving Agent - When given work is done as it goes idle, it should go through reflections and see what mistakes it did during the work, search how to improve itself, fix itself in background - Free"""

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta

from core.log import get_logger

from .config import config

logger = get_logger(__name__)

from .reflection_signals import (
    _CORRECTION,
    head_failed,
    is_directed_correction,
    payload_failed,
    payload_strong_failed,
)

_TOOL_RESULT = re.compile(r"^(?:Tool\s+)?([A-Za-z0-9_.\-]+)\s+(?:result|returned)\s*:\s*(.*)$", re.DOTALL | re.IGNORECASE)
_TOOL_FAILED = re.compile(r"^(?:Tool\s+)?([A-Za-z0-9_.\-]+)\s+failed\s*:\s*(.*)$", re.DOTALL | re.IGNORECASE)
_PLAIN_FAILURE = re.compile(r"^(?:error|failed|failure)\s*:", re.IGNORECASE)


def _tool_name_from(turn: dict, content: str) -> str:
    explicit = str(turn.get("tool") or "").strip()
    if explicit and explicit.lower() not in {"unknown", "tool", "none"}:
        return explicit
    for tc in turn.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        cand = tc.get("name") or (fn.get("name") if isinstance(fn, dict) else "")
        if cand:
            return str(cand).strip()
    stripped = content.strip()
    for pattern in (_TOOL_RESULT, _TOOL_FAILED):
        match = pattern.match(stripped)
        if match:
            return match.group(1)
    return "unknown"


def tool_turn_failure(turn: dict) -> tuple[bool, str, str]:
    """Return (failed, tool_name, detail) for one trajectory tool turn.

    Reads the structured result fields. An explicit failed flag can mark a
    turn failed, but a stale failed:false never hides a clear structured
    failure (ok/success false, failed status, non-ok error code, nonzero
    exit code, timeout). A policy pause waiting for the person is not a
    failure, and a stray "error"/"failed" substring in successful output is
    not one either.
    """
    if not isinstance(turn, dict):
        return False, "unknown", ""
    content = str(turn.get("content") or "")
    tool_name = _tool_name_from(turn, content)
    explicit = None
    for key in ("failed", "is_error"):
        if isinstance(turn.get(key), bool):
            explicit = bool(turn.get(key))
            break
    if explicit is None and isinstance(turn.get("ok"), bool):
        explicit = not turn["ok"]
    if explicit is None and isinstance(turn.get("success"), bool):
        explicit = not turn["success"]

    result_obj = turn.get("result")
    if isinstance(result_obj, dict):
        detail = json.dumps(result_obj, default=str, ensure_ascii=False)
        if explicit is True:
            failed = True
        elif explicit is False:
            failed = payload_strong_failed(result_obj)
        else:
            failed = payload_failed(result_obj)
        return failed, tool_name, detail

    stripped = content.strip()
    failed_match = _TOOL_FAILED.match(stripped)
    if failed_match:
        if tool_name == "unknown":
            tool_name = failed_match.group(1)
        detail = failed_match.group(2).strip() or stripped
        return (explicit if explicit is not None else True), tool_name, detail

    result_match = _TOOL_RESULT.match(stripped)
    body = result_match.group(2).strip() if result_match else stripped
    if result_match and tool_name == "unknown":
        tool_name = result_match.group(1)

    if body.startswith("{") or body.startswith("["):
        try:
            payload = json.loads(body)
        except Exception:
            # Clipped/truncated JSON: trust only top-level markers near the start.
            if explicit is True:
                failed = True
            elif explicit is False:
                failed = head_failed(body[:400], strong_only=True)
            else:
                failed = head_failed(body[:400])
            return failed, tool_name, body or stripped
        if isinstance(payload, dict):
            if explicit is True:
                failed = True
            elif explicit is False:
                failed = payload_strong_failed(payload)
            else:
                failed = payload_failed(payload)
            return failed, tool_name, body or stripped
        return False, tool_name, body or stripped

    if explicit is not None:
        return explicit, tool_name, body or stripped
    return bool(_PLAIN_FAILURE.match(body)), tool_name, body or stripped


class SelfImprovement:
    """Self-improving agent - reflection when idle, sees mistakes, searches how to improve, fixes itself in background"""

    def __init__(self):
        self.is_reflecting = False
        self.last_reflection = None
        self.reflection_history: list[dict] = []
        self.current_reflection: dict = {}
        self.reflection_log_path = config.resolve_path("data/self_improvement.json")
        self.reflection_log_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.reflection_log_path.exists():
            self.reflection_log_path.write_text("[]", encoding="utf-8")
        self._seen_path = self.reflection_log_path.parent / "self_improvement_seen.json"
        self._run_lock = threading.Lock()
        # The last reflection survives restarts (the idle checker reads it to
        # honour its cooldown) instead of firing again right after every boot.
        history = self._load_history()
        self.last_reflection = history[-1] if history else None

        # Background thread for idle reflection
        self.idle_check_interval = 30  # Check every 30 sec if idle
        self.idle_threshold = 60  # Consider idle if no active tasks for 60 sec
        self.background_thread = None
        self.should_stop = False

    def _load_history(self) -> list[dict]:
        try:
            return json.loads(self.reflection_log_path.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _save_history(self, history: list[dict]):
        try:
            tmp = self.reflection_log_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(history[-20:], indent=2), encoding="utf-8")  # Keep last 20
            os.replace(tmp, self.reflection_log_path)
        except Exception as exc:
            logger.warning(f"[Self-Improvement] could not save reflection history: {exc}")

    # -- mistakes already reflected on (so re-sending the same trajectory
    #    on every turn never re-proposes or re-curates the same mistake) ----
    @staticmethod
    def _fingerprint(mistake: str) -> str:
        norm = " ".join(str(mistake or "").lower().split())
        return hashlib.sha1(norm.encode("utf-8", "ignore")).hexdigest()[:16]

    def _load_seen(self) -> set[str]:
        try:
            data = json.loads(self._seen_path.read_text(encoding="utf-8"))
            return set(data) if isinstance(data, list) else set()
        except FileNotFoundError:
            return set()
        except Exception as exc:
            logger.warning(f"[Self-Improvement] could not read processed-mistake list: {exc}")
            return set()

    def _save_seen(self, seen: set[str]):
        try:
            tmp = self._seen_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(sorted(seen)[-500:]), encoding="utf-8")
            os.replace(tmp, self._seen_path)
        except Exception as exc:
            logger.warning(f"[Self-Improvement] could not save processed-mistake list: {exc}")

    def _fresh_reflection(self, reflection: dict) -> tuple[dict, list[str]]:
        """Drop mistakes that an earlier reflection already acted on."""
        mistakes = [str(m) for m in reflection.get("mistakes", [])]
        if not mistakes:
            return reflection, []
        seen = self._load_seen()
        fresh_mistakes = []
        fresh_fps = []
        for mistake in mistakes:
            fp = self._fingerprint(mistake)
            if fp in seen or fp in fresh_fps:
                continue
            fresh_fps.append(fp)
            fresh_mistakes.append(mistake)
        if len(fresh_mistakes) == len(mistakes):
            return reflection, fresh_fps
        fresh_set = set(fresh_mistakes)

        def tool_line(item: dict) -> str:
            return f"Tool {item.get('tool', 'unknown')} failed: {str(item.get('content', ''))[:100]}"

        def corr_line(item: dict) -> str:
            return f"User correction: {str(item.get('user_said', ''))[:100]}"

        tool_failures = [f for f in reflection.get("tool_failures", []) if tool_line(f) in fresh_set]
        user_corrections = [c for c in reflection.get("user_corrections", []) if corr_line(c) in fresh_set]
        filtered = dict(reflection)
        filtered["mistakes"] = fresh_mistakes
        filtered["mistakes_count"] = len(fresh_mistakes)
        filtered["tool_failures"] = tool_failures
        filtered["tool_failures_count"] = len(tool_failures)
        filtered["user_corrections"] = user_corrections
        filtered["reflection"] = (
            f"Analyzed {reflection.get('trajectory_length', 0)} turns: {len(fresh_mistakes)} new mistakes, "
            f"{len(tool_failures)} tool failures, {len(user_corrections)} user corrections"
        )
        return filtered, fresh_fps

    def reflect_on_trajectory(self, trajectory: list[dict]) -> dict:
        """Go through reflections and see what mistakes it did during the work"""
        mistakes = []
        successes = []
        tool_failures = []
        user_corrections = []

        for turn in trajectory:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role", "")
            content = str(turn.get("content") or "")
            tool_calls = turn.get("tool_calls", [])

            # Detect mistakes via structured tool failure fields, never by
            # searching successful output for the words "error"/"failed".
            if role == "tool":
                failed, tool_name, detail = tool_turn_failure(turn)
                if failed:
                    tool_failures.append(
                        {"tool": tool_name, "content": detail[:200], "timestamp": turn.get("timestamp", "")}
                    )
                    mistakes.append(f"Tool {tool_name} failed: {detail[:100]}")

            # Detect user corrections (only direct correction phrasing, not any
            # task that happens to mention a bug, fix or error).
            if role == "user" and not content.startswith("Recent memory:"):
                if is_directed_correction(content):
                    user_corrections.append({"user_said": content[:200], "timestamp": turn.get("timestamp", "")})
                    mistakes.append(f"User correction: {content[:100]}")

            # Detect successes
            if role == "assistant" and len(content) > 20 and len(tool_calls) > 0:
                successes.append(f"Successful tool use: {tool_calls}")

        # The same failure repeated in one trajectory is one mistake.
        mistakes = list(dict.fromkeys(mistakes))
        seen_tool = set()
        unique_tool_failures = []
        for item in tool_failures:
            key = (item.get("tool"), str(item.get("content", ""))[:100])
            if key in seen_tool:
                continue
            seen_tool.add(key)
            unique_tool_failures.append(item)
        tool_failures = unique_tool_failures
        seen_corr = set()
        unique_corrections = []
        for item in user_corrections:
            key = str(item.get("user_said", ""))[:100]
            if key in seen_corr:
                continue
            seen_corr.add(key)
            unique_corrections.append(item)
        user_corrections = unique_corrections

        # Analyze patterns
        reflection = {
            "timestamp": datetime.now().isoformat(),
            "trajectory_length": len(trajectory),
            "mistakes": mistakes,
            "mistakes_count": len(mistakes),
            "tool_failures": tool_failures,
            "tool_failures_count": len(tool_failures),
            "user_corrections": user_corrections,
            "successes": successes[:5],
            "successes_count": len(successes),
            "reflection": f"Analyzed {len(trajectory)} turns: {len(mistakes)} mistakes, {len(tool_failures)} tool failures, {len(user_corrections)} user corrections",
        }

        return reflection

    def search_how_to_improve(self, reflection: dict) -> dict:
        """Search how to improve itself based on mistakes - free via web_search + LLM"""
        mistakes = reflection.get("mistakes", [])
        if not mistakes:
            return {"improvements_searched": [], "message": "No mistakes found, no need to improve"}

        improvements = []
        errors = []
        try:
            from tools.web_search import web_search

            from .harness import governed_call
            from .models import get_model_gateway

            for mistake in mistakes[:3]:  # Search for top 3 mistakes
                # Search web for how to improve
                query = f"How to fix {mistake[:50]} best practices"
                try:
                    search_results = web_search(query, max_results=2)
                    search_text = " ".join([r.get("body", "")[:200] for r in search_results[:2]])
                except Exception:
                    search_text = "No search results"

                # Ask free LLM how to improve
                try:
                    messages = [
                        {
                            "role": "system",
                            "content": "You are a self-improvement expert for AI agents. Given a mistake the agent made, search results for best practices, suggest how to fix itself.",
                        },
                        {
                            "role": "user",
                            "content": f"Mistake: {mistake}\n\nSearch results for best practices:\n{search_text[:1000]}\n\nSuggest how agent should fix itself in background - e.g., improve skill, add error handling, update tool, etc.",
                        },
                    ]
                    resp = get_model_gateway().chat(governed_call(messages, session_id="self_improvement"))
                    improvements.append(
                        {
                            "mistake": mistake,
                            "search_query": query,
                            "search_results": search_text[:500],
                            "suggested_fix": resp.content[:500],
                            "timestamp": datetime.now().isoformat(),
                        }
                    )
                except Exception as e:
                    # A failed model call is not a suggested fix: never feed a
                    # fabricated "improvement" into governance, memory or skills.
                    logger.warning(f"[Self-Improvement] improvement search failed for one mistake: {e}")
                    errors.append({"mistake": mistake, "error": str(e)[:200]})

        except Exception as e:
            return {"improvements_searched": [], "error": str(e)}

        result = {
            "mistakes_count": len(mistakes),
            "improvements_searched": improvements,
            "improvements_count": len(improvements),
            "message": f"Searched how to improve {len(mistakes)} mistakes, found {len(improvements)} improvements",
        }
        if errors:
            result["errors"] = errors
        return result

    def fix_itself_in_background(self, improvements: list[dict], task_id: str = None) -> dict:
        """Fix itself in background based on improvements searched"""
        fixes_applied = []

        try:
            from core.task_tracker import task_tracker

            for improvement in improvements:
                mistake = str(improvement.get("mistake", ""))
                suggested_fix = str(improvement.get("suggested_fix", ""))
                try:
                    from .memory import memory

                    # One stable row per distinct mistake: re-reflecting the same
                    # mistake must not add another curated-memory entry.
                    fingerprint = hashlib.sha1(
                        " ".join(mistake.lower().split()).encode("utf-8", "ignore")
                    ).hexdigest()[:12]
                    memory.curate_memory(
                        key=f"self_improvement_fix_{fingerprint}",
                        value=f"Mistake: {mistake} | Fix: {suggested_fix}",
                        source_session="self_improvement",
                        importance=7,
                    )

                    fixes_applied.append(
                        {
                            "mistake": mistake[:100],
                            "fix": suggested_fix[:200],
                            "action": f"Curated memory for this mistake: self_improvement_fix_{fingerprint}",
                            "timestamp": datetime.now().isoformat(),
                        }
                    )

                    # Update task tracker
                    if task_id:
                        task_tracker.update_task(task_id, progress=f"Fixed: {mistake[:50]} -> {suggested_fix[:50]}")

                except Exception as e:
                    fixes_applied.append(
                        {
                            "mistake": mistake[:100],
                            "fix": suggested_fix[:100],
                            "error": str(e)[:200],
                            "action": "Failed to apply fix",
                        }
                    )

        except Exception as e:
            return {"fixes_applied": fixes_applied, "error": str(e)}

        return {
            "fixes_applied": fixes_applied,
            "fixes_count": len(fixes_applied),
            "message": f"Fixed {len(fixes_applied)} mistakes in background",
        }

    def run_idle_reflection(self, trajectory: list[dict] = None, force: bool = False) -> dict:
        """Run reflection when idle - goes through reflections, sees mistakes, searches how to improve, fixes in background"""
        if self.is_reflecting and not force:
            return {"status": "already_reflecting", "message": "Already reflecting, please wait"}
        # One reflection at a time, force or not: concurrent runs would lose
        # history entries, collide task ids and interleave ledger writes.
        if not self._run_lock.acquire(blocking=False):
            return {"status": "already_reflecting", "message": "Already reflecting, please wait"}

        self.is_reflecting = True
        task_id = None

        try:
            from core.task_tracker import task_tracker

            # Track self-improvement task for slide panel
            task_id = task_tracker.add_task(
                task_id=f"self_improve_{datetime.now().strftime('%H%M%S')}",
                task_type="self-improvement",
                description="Self-improvement: reflection + mistake analysis + search improvements + fix in background",
                model="self-improvement",
                agent="self-improvement-agent",
            )
            task_tracker.add_agent(
                agent_id=task_id,
                name="self-improvement-agent",
                model="reflection",
                persona="self-improving agent that reflects on mistakes",
                task="Reflecting on trajectory, finding mistakes, searching improvements, fixing itself",
            )

            self.current_reflection = {
                "status": "reflecting",
                "stage": "reflection",
                "started": datetime.now().isoformat(),
                "task_id": task_id,
                "message": "Going through reflections and seeing what mistakes it did during work...",
            }

            # Stage 1: Reflection - see what mistakes it did
            if trajectory is None:
                # Get recent trajectory from memory if not provided
                try:
                    from .memory import memory

                    # Get last session's trajectory from memory?
                    # For free version, use last 20 sessions
                    recent_sessions = memory.get_curated_memory(limit=5)
                    trajectory = [
                        {"role": "user", "content": f"Recent memory: {m['key']}: {m['value'][:100]}"} for m in recent_sessions
                    ]
                    if not trajectory:
                        # Nothing to reflect on is not a failure. The old
                        # placeholder injected a fake "Tool web_search failed:"
                        # entry, which became a bogus lesson on idle passes.
                        trajectory = []
                except Exception:
                    trajectory = [{"role": "user", "content": "Test trajectory for reflection"}]

            reflection = self.reflect_on_trajectory(trajectory)
            reflection, fresh_fps = self._fresh_reflection(reflection)
            self.current_reflection["stage"] = "reflection_done"
            self.current_reflection["reflection"] = reflection
            self.current_reflection["mistakes_found"] = reflection["mistakes_count"]

            task_tracker.update_task(
                task_id,
                progress=f"Reflection done: found {reflection['mistakes_count']} new mistakes, {reflection['tool_failures_count']} tool failures",
            )

            improvements_result = {"improvements_searched": [], "message": "No new mistakes in this trajectory"}
            improvements = []
            fixes_result = {"fixes_applied": []}
            if fresh_fps:
                # Stage 2: Search how to improve itself
                self.current_reflection["stage"] = "searching_improvements"
                self.current_reflection["message"] = (
                    f"Found {reflection['mistakes_count']} mistakes, searching how to improve itself..."
                )

                task_tracker.update_task(task_id, progress=f"Searching how to improve {reflection['mistakes_count']} mistakes...")

                improvements_result = self.search_how_to_improve(reflection)
                improvements = improvements_result.get("improvements_searched", [])

                self.current_reflection["stage"] = "search_done"
                self.current_reflection["improvements"] = improvements
                self.current_reflection["improvements_count"] = len(improvements)

                task_tracker.update_task(task_id, progress=f"Search done: found {len(improvements)} improvements")

                # Stage 3: Fix itself in background
                self.current_reflection["stage"] = "fixing"
                self.current_reflection["message"] = f"Found {len(improvements)} improvements, fixing itself in background..."

                task_tracker.update_task(task_id, progress=f"Fixing itself in background: {len(improvements)} fixes...")

                fixes_result = self.fix_itself_in_background(improvements, task_id=task_id)
            else:
                self.current_reflection["improvements"] = []
                self.current_reflection["improvements_count"] = 0

            if fresh_fps:
                # Phase 16: turn reflection into governed, auditable improvement proposals.
                try:
                    from core.self_improvement_controller import self_improvement_controller

                    governance = self_improvement_controller.record_reflection(reflection, improvements)
                    self.current_reflection["governance"] = governance
                except Exception as e:
                    logger.error(f"[Self-Improvement] governance proposal failed: {e}")

                # Counsel System (Phase 2): reflection mistakes also become constitution
                # amendments so the council upgrades itself from yesterday's errors.
                try:
                    from core.counsel.meta import meta_counsel

                    meta_counsel.propose_from_reflection(reflection, improvements_result)
                except Exception as e:
                    logger.error(f"[Counsel] amendment proposal from reflection failed: {e}")

                # Lessons loop (Phase 3): reflection mistakes also become prompt lessons
                try:
                    from core.reasoning.lessons import lessons_store

                    lessons_store.distill_reflection(reflection)
                except Exception as e:
                    logger.error(f"[Lessons] reflection distillation failed: {e}")

                self._save_seen(self._load_seen() | set(fresh_fps))

            self.current_reflection["stage"] = "fixed"
            self.current_reflection["fixes"] = fixes_result.get("fixes_applied", [])
            self.current_reflection["fixes_count"] = len(fixes_result.get("fixes_applied", []))
            self.current_reflection["message"] = (
                f"Fixed {len(fixes_result.get('fixes_applied', []))} mistakes in background - self-improved!"
            )

            task_tracker.update_task(
                task_id, progress=f"Fixed {len(fixes_result.get('fixes_applied', []))} mistakes - self-improved!", status="done"
            )

            # Save to history
            final_reflection = {
                "timestamp": datetime.now().isoformat(),
                "task_id": task_id,
                "reflection": reflection,
                "improvements": improvements,
                "fixes": fixes_result.get("fixes_applied", []),
                "status": "completed",
                "message": f"Self-improvement completed: {reflection['mistakes_count']} mistakes -> {len(improvements)} improvements -> {len(fixes_result.get('fixes_applied', []))} fixes in background",
            }

            if fresh_fps:
                history = self._load_history()
                history.append(final_reflection)
                self._save_history(history)

            self.last_reflection = final_reflection
            self.current_reflection = {
                "status": "completed",
                "stage": "completed",
                "last_reflection": final_reflection,
                "message": final_reflection["message"],
            }

            task_tracker.complete_task(task_id, status="done", result=final_reflection["message"])
            from core.task_tracker import task_tracker as tt

            tt.remove_agent(task_id, final_status="done")

            return final_reflection

        except Exception as e:
            error_result = {"status": "failed", "error": str(e), "timestamp": datetime.now().isoformat()}
            self.current_reflection = error_result
            if task_id:
                try:
                    from core.task_tracker import task_tracker

                    task_tracker.complete_task(task_id, status="failed", result=str(e)[:200])
                    task_tracker.remove_agent(task_id, final_status="failed")
                except Exception:
                    pass
            return error_result
        finally:
            self.is_reflecting = False
            try:
                self._run_lock.release()
            except RuntimeError:
                pass

    def check_if_idle_and_reflect(self) -> bool:
        """Check if agent is idle and trigger reflection if idle - for background thread"""
        try:
            from core.task_tracker import task_tracker

            status = task_tracker.get_status()
            # Consider idle if no active agents (excluding self-improvement-agent) and no active tasks (excluding self-improvement)
            active_agents = [
                a
                for a in status.get("active_agents", [])
                if "self-improvement" not in a.get("name", "") and "self-improvement" not in a.get("agent_id", "")
            ]
            active_tasks = [t for t in status.get("active_tasks", []) if t.get("type") != "self-improvement"]

            is_idle = len(active_agents) == 0 and len(active_tasks) == 0

            if is_idle:
                # Check last activity time - if idle for threshold, reflect
                # For simplicity, we trigger reflection if idle and last reflection was more than 5 minutes ago or never
                last_reflection_time = None
                if self.last_reflection:
                    try:
                        last_reflection_time = datetime.fromisoformat(self.last_reflection.get("timestamp", ""))
                    except Exception:
                        pass

                should_reflect = False
                if last_reflection_time is None:
                    should_reflect = True
                else:
                    if datetime.now() - last_reflection_time > timedelta(minutes=5):
                        should_reflect = True

                if should_reflect:
                    logger.info("[Self-Improvement] Agent is idle, starting reflection...")
                    # Run in background thread so not blocking
                    thread = threading.Thread(target=self.run_idle_reflection, daemon=True)
                    thread.start()
                    return True

            return False
        except Exception as e:
            logger.error(f"[Self-Improvement] Idle check failed: {e}")
            return False

    def start_background_idle_checker(self):
        """Start background thread that checks if idle every 30 sec and reflects - free"""
        if self.background_thread and self.background_thread.is_alive():
            return {"status": "already_running"}

        self.should_stop = False

        def idle_checker_loop():
            while not self.should_stop:
                try:
                    self.check_if_idle_and_reflect()
                except Exception as e:
                    logger.error(f"[Self-Improvement] Background idle checker error: {e}")
                time.sleep(self.idle_check_interval)

        self.background_thread = threading.Thread(target=idle_checker_loop, daemon=True)
        self.background_thread.start()

        return {"status": "started", "interval": self.idle_check_interval, "threshold": self.idle_threshold}

    def stop_background_checker(self):
        self.should_stop = True
        return {"status": "stopped"}

    def get_status(self) -> dict:
        """Get status for hideable panel to show what it is doing"""
        history = self._load_history()
        return {
            "is_reflecting": self.is_reflecting,
            "current_reflection": self.current_reflection,
            "last_reflection": self.last_reflection,
            "history_count": len(history),
            "history": history[-5:][::-1],  # Last 5 most recent first
            "background_checker_running": self.background_thread.is_alive() if self.background_thread else False,
            "idle_check_interval": self.idle_check_interval,
            "message": self.current_reflection.get("message", "Idle" if not self.is_reflecting else "Reflecting..."),
        }

    def get_for_panel(self) -> str:
        """Get formatted text for hideable panel"""
        status = self.get_status()
        lines = []
        lines.append(f"⏱️ {datetime.now().strftime('%H:%M:%S')} | Self-Improvement Agent | Reflecting: {status['is_reflecting']}")
        lines.append(
            f"Background checker: {'Running' if status['background_checker_running'] else 'Stopped'} (checks every {status['idle_check_interval']}s)"
        )

        current = status.get("current_reflection", {})
        if current:
            lines.append(f"\nCurrent: {current.get('stage', 'idle')} - {current.get('message', 'Idle')}")
            if current.get("stage") == "reflection":
                lines.append("  Going through reflections and seeing what mistakes it did...")
            elif current.get("stage") == "searching_improvements":
                lines.append("  Searching how to improve itself...")
            elif current.get("stage") == "fixing":
                lines.append("  Fixing itself in background...")

        last = status.get("last_reflection")
        if last:
            lines.append(f"\nLast Reflection ({last.get('timestamp', '')[:19]}):")
            lines.append(f"  {last.get('reflection', {}).get('reflection', '')}")
            lines.append(
                f"  Mistakes: {last.get('reflection', {}).get('mistakes_count', 0)}, Tool failures: {last.get('reflection', {}).get('tool_failures_count', 0)}"
            )
            lines.append(f"  Improvements searched: {len(last.get('improvements', []))}")
            lines.append(f"  Fixes applied: {len(last.get('fixes', []))} in background")
            if last.get("fixes"):
                for fix in last["fixes"][:3]:
                    lines.append(f"    - Fixed: {fix.get('mistake', '')[:50]} -> {fix.get('fix', '')[:50]}")

        history = status.get("history", [])
        if history:
            lines.append(f"\nHistory ({status['history_count']} total, last 3):")
            for h in history[:3]:
                lines.append(
                    f"  - {h.get('timestamp', '')[:19]}: {h.get('reflection', {}).get('mistakes_count', 0)} mistakes -> {len(h.get('fixes', []))} fixes - {h.get('message', '')[:60]}"
                )

        if not current and not last and not history:
            lines.append("\n💤 No self-improvement yet - idle")
            lines.append("When given work is done and agent goes idle, it will:")
            lines.append("1. Go through reflections and see what mistakes it did during work")
            lines.append("2. Search how to improve itself (web_search free)")
            lines.append("3. Fix itself in background (curate memory, improve skills)")

        return "\n".join(lines)


# Global self-improvement instance free
self_improvement = SelfImprovement()
