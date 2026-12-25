"""Lessons Store — the experience feedback loop (Phase 3).

Closes the half-open self-improvement loop: reflections, user corrections, tool
failures and skill failures are distilled into small reusable LESSONS, and the
top relevant lessons are injected into every system prompt so the agent stops
repeating its own past mistakes at the moment it is reasoning.

Storage: `lessons` table in the existing data/memory.db (SQLite, free, WAL).
Relevance: keyword-overlap scoring (zero tokens), recency tie-break.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import config
from ..db_registry import using
from ..sqlite_compat import journal_mode

_CORRECTION_WORDS = (
    "wrong",
    "incorrect",
    "that's not",
    "thats not",
    "that is not",
    "not what i",
    "no,",
    "not that",
    "fix it",
    "fix this",
    "stop",
    "don't do that",
    "dont do that",
    "actually",
    "you missed",
    "you forgot",
    "i meant",
    "never mind that",
)

_STOPWORDS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "for",
    "with",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "it",
    "this",
    "that",
    "i",
    "you",
    "we",
    "they",
    "he",
    "she",
    "not",
    "no",
    "but",
    "do",
    "does",
    "did",
    "have",
    "has",
    "will",
    "would",
    "should",
    "can",
    "could",
    "from",
    "at",
    "by",
    "as",
    "your",
    "my",
    "our",
    "their",
    "please",
    "about",
    "what",
    "when",
    "where",
    "how",
}


class LessonsStore:
    """SQLite-backed store of distilled lessons + relevance retrieval."""

    def __init__(self, db_path: str | None = None):
        self.db_path = Path(db_path or config.resolve_path(config.memory_db_path))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(f"PRAGMA journal_mode={journal_mode()};")
        except Exception:
            pass
        return conn

    @contextmanager
    def _db(self):
        """Commit-on-success transaction on a *closed-after-use* connection.

        The previous shape (``with self._conn() as conn``) relied on sqlite3's
        connection context manager, which commits but never closes — so every
        lesson read/write leaked a handle for the life of the process and
        Python reported each one as an unclosed database at shutdown.
        """
        with using(self.db_path, owner="lessons") as conn:
            try:
                conn.execute(f"PRAGMA journal_mode={journal_mode()};")
            except Exception:
                pass
            try:
                yield conn
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def _init_db(self):
        with self._db() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lessons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lesson TEXT NOT NULL,
                    category TEXT DEFAULT 'general',
                    keywords TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    times_applied INTEGER DEFAULT 0,
                    outcome_improved INTEGER DEFAULT 0,
                    created_at TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_lessons_category ON lessons(category);")

    # ---------------------------------------------------------------- write

    def add(
        self,
        lesson: str,
        category: str = "general",
        keywords: str = "",
        source: str = "",
        dedupe: bool = True,
        signature: str = "",
    ) -> dict[str, Any]:
        """Add a lesson. dedupe=True skips near-identical lessons added recently."""
        lesson = (lesson or "").strip()
        if len(lesson) < 10:
            return {"success": False, "error": "lesson too short"}
        if not keywords:
            keywords = " ".join(self._tokens(lesson)[:12])
        if signature:
            token = f"sig:{signature}"
            if dedupe and self._has_signature(token):
                return {"success": False, "error": "duplicate lesson signature", "duplicate": True}
            if token not in keywords.split():
                keywords = (keywords + " " + token).strip()
        if dedupe and self._exists_recent(lesson, category):
            return {"success": False, "error": "duplicate recent lesson", "duplicate": True}
        with self._db() as conn:
            cur = conn.execute(
                "INSERT INTO lessons (lesson, category, keywords, source, created_at) VALUES (?,?,?,?,?)",
                (lesson, category, keywords, source, datetime.now().isoformat()),
            )
            lesson_id = cur.lastrowid
        return {"success": True, "id": lesson_id, "lesson": lesson, "category": category}

    def _exists_recent(self, lesson: str, category: str, window: int = 50) -> bool:
        norm = self._normalize(lesson)
        try:
            with self._db() as conn:
                rows = conn.execute(
                    "SELECT lesson FROM lessons WHERE category=? ORDER BY id DESC LIMIT ?",
                    (category, window),
                ).fetchall()
            for (existing,) in rows:
                if norm and self._normalize(existing) == norm:
                    return True
        except Exception:
            pass
        return False

    def _has_signature(self, token: str) -> bool:
        try:
            with self._db() as conn:
                row = conn.execute(
                    "SELECT 1 FROM lessons WHERE keywords LIKE ? LIMIT 1",
                    (f"%{token}%",),
                ).fetchone()
            return bool(row)
        except Exception:
            return False

    @staticmethod
    def _normalize(text: str) -> str:
        return re.sub(r"[^a-z0-9 ]", "", (text or "").lower())

    @staticmethod
    def _tokens(text: str) -> list[str]:
        words = re.findall(r"[a-z0-9']{3,}", (text or "").lower())
        return [w for w in words if w not in _STOPWORDS]

    # ---------------------------------------------------------------- read

    def relevant(self, text: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Top lessons for the current task: keyword-overlap score + recency."""
        limit = limit or getattr(config, "lessons_in_prompt", 8)
        tokens = set(self._tokens(text))
        try:
            with self._db() as conn:
                rows = conn.execute(
                    "SELECT id, lesson, category, keywords, times_applied, outcome_improved, created_at FROM lessons ORDER BY id DESC LIMIT 200"
                ).fetchall()
        except Exception:
            return []
        scored = []
        for rid, lesson, category, keywords, applied, improved, created in rows:
            kw = set((keywords or "").split())
            score = len(tokens & kw)
            # decay: recent lessons rank slightly higher on ties
            scored.append(
                {
                    "id": rid,
                    "lesson": lesson,
                    "category": category,
                    "keywords": keywords,
                    "times_applied": applied,
                    "outcome_improved": improved,
                    "created_at": created,
                    "score": score,
                }
            )
        scored.sort(key=lambda r: (r["score"], r["created_at"]), reverse=True)
        top = [r for r in scored if r["score"] > 0][:limit]
        return top

    def mark_applied(self, lesson_id: int):
        try:
            with self._db() as conn:
                conn.execute(
                    "UPDATE lessons SET times_applied = times_applied + 1 WHERE id=?",
                    (lesson_id,),
                )
        except Exception:
            pass

    def mark_improved(self, lesson_id: int):
        try:
            with self._db() as conn:
                conn.execute(
                    "UPDATE lessons SET outcome_improved = outcome_improved + 1 WHERE id=?",
                    (lesson_id,),
                )
        except Exception:
            pass

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            with self._db() as conn:
                rows = conn.execute(
                    "SELECT id, lesson, category, times_applied, outcome_improved, created_at FROM lessons ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [
                {
                    "id": rid,
                    "lesson": lesson,
                    "category": category,
                    "times_applied": applied,
                    "outcome_improved": improved,
                    "created_at": created,
                }
                for rid, lesson, category, applied, improved, created in rows
            ]
        except Exception:
            return []

    def stats(self) -> dict[str, Any]:
        try:
            with self._db() as conn:
                total = conn.execute("SELECT COUNT(*) FROM lessons").fetchone()[0]
                by_cat = conn.execute("SELECT category, COUNT(*) FROM lessons GROUP BY category").fetchall()
                applied = conn.execute("SELECT COALESCE(SUM(times_applied),0) FROM lessons").fetchone()[0]
            return {
                "total": total,
                "by_category": {c: n for c, n in by_cat},
                "times_applied_total": applied,
            }
        except Exception as e:
            return {"error": str(e)}

    # ---------------------------------------------------------------- distillers

    def distill_user_correction(self, user_message: str) -> dict[str, Any] | None:
        """User pushed back on the previous answer -> lesson."""
        low = (user_message or "").lower()
        if not any(w in low for w in _CORRECTION_WORDS):
            return None
        keywords = " ".join(self._tokens(user_message)[:10])
        return self.add(
            lesson=(
                f"User correction: '{user_message[:160]}' — verify this area carefully "
                "before answering again; do not repeat the previous mistake."
            ),
            category="user_correction",
            keywords=keywords,
            source="agent_chat",
        )

    @staticmethod
    def _signature(*parts: str) -> str:
        import hashlib

        raw = "|".join(re.sub(r"\s+", " ", str(p or "").lower()).strip() for p in parts)
        return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:12]

    @staticmethod
    def _error_hint(text: str) -> str:
        low = (text or "").lower()
        if any(
            w in low
            for w in (
                "no such file",
                "not found",
                "does not exist",
                "cannot find",
                "could not find",
                "path not found",
                "no such process",
            )
        ):
            return "resolve the real path or location from the system (registry/config/search) instead of guessing a default"
        if any(w in low for w in ("access is denied", "permission denied", "access denied", "not allowed", "unauthorized", "forbidden")):
            return "use the permitted route or the right tool for that target"
        if any(w in low for w in ("timed out", "timeout", "deadline")):
            return "retry with a simpler or shorter call"
        if "unknown tool" in low or "not registered" in low:
            return "use a registered tool name from the tool list"
        if any(w in low for w in ("json", "parse", "argument", "invalid", "schema", "unexpected keyword")):
            return "send arguments that match the tool schema exactly"
        if any(w in low for w in ("returncode': 1", "exit 1", "exit code 1", "failed", "error")):
            return "read the error text and adapt the arguments before retrying"
        return "read the error and change the approach before retrying"

    @staticmethod
    def _short_args(args: Any) -> str:
        if not args:
            return ""
        try:
            if isinstance(args, dict):
                return ", ".join(f"{k}={str(v)[:60]}" for k, v in args.items())[:180]
            return str(args)[:160]
        except Exception:
            return ""

    def distill_tool_failure(
        self, tool_name: str, error_text: str, args: Any = None, task: str = ""
    ) -> dict[str, Any] | None:
        """Record a failed tool call as a lesson findable from the task text.

        The old lesson was one generic sentence for every failure and its
        keywords never overlapped a task, so relevance() never surfaced it and
        the agent repeated the mistake. Now the lesson carries the failing
        arguments, an error-class hint, the task's own words as keywords and a
        signature, so the same failure for the same task is stored once.
        """
        if not error_text:
            return None
        err = str(error_text).strip()[:160]
        hint = self._error_hint(err)
        arg_text = self._short_args(args)
        task_snip = re.sub(r"\s+", " ", str(task or "")).strip()[:100]
        where = f" for {task_snip!r}" if task_snip else ""
        called = f" with {arg_text}" if arg_text else ""
        lesson = f"Tool {tool_name}{called} failed{where}: {err}. Lesson: {hint}; verify the target exists before acting."
        keywords = " ".join(self._tokens(f"{task} {tool_name} {hint}")[:14])
        tokens = (keywords + " " + tool_name + " failed " + " ".join(self._tokens(err)[:4])).strip()
        sig = self._signature("tool_failure", tool_name, hint, " ".join(self._tokens(task)[:4]))
        return self.add(
            lesson=lesson,
            category="tool_failure",
            keywords=tokens,
            source="agent_chat",
            signature=sig,
        )

    def distill_unverified(self, receipt: Any, task: str, tool_results: Any = None) -> list[dict[str, Any]]:
        """Turn an unverified turn's failures into lessons before the repair turn.

        Called at the end of the first attempt so the repair turn's system prompt
        already contains the lesson it needs. Failed tool calls become
        tool-failure lessons (at most two); a turn that claimed work with no
        failed call behind it gets one 'no proof' lesson.
        """
        out: list[dict[str, Any]] = []
        task_snip = re.sub(r"\s+", " ", str(task or "")).strip()[:100]
        for entry in tool_results or []:
            if len(out) >= 2:
                break
            if not isinstance(entry, dict):
                continue
            result = entry.get("result")
            if not isinstance(result, dict):
                continue
            blob = ""
            if "error" in result:
                blob = str(result.get("error") or "")
            elif result.get("success") is False or result.get("returncode") not in (None, 0):
                blob = str(result.get("stderr") or json.dumps(result, default=str)[:160])
            if not blob.strip():
                continue
            res = self.distill_tool_failure(
                str(entry.get("tool") or "tool"), blob[:160], args=entry.get("args"), task=task
            )
            if res and res.get("success"):
                out.append(res)
        if not out:
            problems = list(getattr(receipt, "problems", []) or [])
            why = (problems[0] if problems else getattr(receipt, "claim", "no evidence"))[:140]
            lesson = (
                f"When asked {task_snip!r}, the turn finished without proof: {why}. "
                "Lesson: run the tool and verify the outcome before answering; never narrate steps as if they were results."
            )
            keywords = " ".join(self._tokens(f"{task} unverified evidence proof")[:14])
            sig = self._signature("unverified", why, " ".join(self._tokens(task)[:4]))
            res = self.add(
                lesson=lesson,
                category="tool_failure",
                keywords=keywords or "unverified evidence proof",
                source="agent_chat",
                signature=sig,
            )
            if res and res.get("success"):
                out.append(res)
        return out

    def distill_reflection(self, reflection: dict[str, Any]) -> list[dict[str, Any]]:
        """Self-improvement reflection mistakes -> lessons."""
        out = []
        for m in reflection.get("mistakes", [])[:5]:
            res = self.add(
                lesson=f"Reflection: {m[:180]}",
                category="reflection",
                source="self_improvement",
            )
            if res.get("success"):
                out.append(res)
        return out

    def distill_skill_failure(self, skill_name: str, feedback: str) -> dict[str, Any] | None:
        if not feedback:
            return None
        return self.add(
            lesson=f"Skill {skill_name} failed: {feedback[:140]}. Improve the skill or avoid this path.",
            category="skill_failure",
            keywords=f"{skill_name} skill failed",
            source="skill_use",
        )

    def to_prompt_block(self, text: str) -> str:
        """Render relevant lessons for system-prompt injection."""
        lessons = self.relevant(text)
        if not lessons:
            return ""
        for lesson in lessons:
            self.mark_applied(lesson["id"])
        return "Lessons learned (from past sessions):\n" + "\n".join(
            f"- [{lesson['category']}] {lesson['lesson'][:220]}" for lesson in lessons
        )


lessons_store = LessonsStore()
