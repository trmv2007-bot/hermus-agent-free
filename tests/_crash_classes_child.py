"""A process that journals an action and is killed before it can seal it.

One per action class, so the crash tests can kill the real writer rather than
mock a crash. The parent kills this process with SIGKILL-equivalent abruptness and
then recovers from the journal alone.

    python _crash_classes_child.py <journal_root> <marker> <mode> [path]

``mode`` is ``settings`` (a settings key changed and never sealed), ``layout``
(a dashboard panel added and never sealed), ``missions`` (a mission record written
under ``path`` and never sealed), ``speech`` (an audio file written under
``path``), ``resume`` (an existing mission record rewritten), ``watcher`` (a background
checker started), ``memory`` (a typed memory row), ``embedding`` (one index
chunk) or ``acknowledged`` (a tool the inventory calls acknowledged, called
without the person's acceptance).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        raise SystemExit(f"usage: {Path(argv[0]).name} <journal_root> <marker> <mode> [path]")
    journal_root, marker, mode = argv[1], argv[2], argv[3]
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from core.undo import UndoJournal, journal_setting

    journal = UndoJournal(Path(journal_root))
    extra: dict[str, str] = {}

    if mode == "settings":
        path = Path(argv[4])
        prior = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        had_key = "accent" in (prior.get("companion") or {})
        journal_setting(
            journal,
            tool="setting_set",
            description="set companion.accent",
            path=path,
            keys=["companion", "accent"],
            value=(prior.get("companion") or {}).get("accent"),
            present=had_key,
        )
        data = prior
        data.setdefault("companion", {})["accent"] = "violet"
        path.write_text(json.dumps(data), encoding="utf-8")
    elif mode == "layout":
        path = Path(argv[4])
        from core.dashboard_state import dashboard_state

        dashboard_state.path = path
        dashboard_state._state = dashboard_state._load()
        from core.undo import begin_tool

        begin_tool(journal, "dashboard_add_panel", {"title": "Crash panel"})
        dashboard_state.add_panel(title="Crash panel", content="", kind="text", width=6, source="agent")
    elif mode == "missions":
        from core.mission import MissionReport, mission_engine
        from core.undo import begin_tool

        mission_engine.storage_dir = Path(argv[4])
        mission_engine.storage_dir.mkdir(parents=True, exist_ok=True)
        begin_tool(journal, "mission_start", {"goal": "the crashed mission"})
        mission_engine._save_mission(MissionReport(mission_id="msn_crash_1", goal="the crashed mission"))
    elif mode == "speech":
        from core.speech import speech_engine
        from core.undo import begin_tool

        root = Path(argv[4])
        root.mkdir(parents=True, exist_ok=True)
        speech_engine.root = root
        speech_engine.root.mkdir(parents=True, exist_ok=True)
        speech_engine._discover = lambda requested=None, needs_advanced=False: ("piper", {"module": "s", "model": "s"})
        speech_engine._piper_in_process = lambda text, model, path, voice: Path(path).write_bytes(b"RIFF" + bytes(80))
        begin_tool(journal, "speech_synthesize", {"text": "the crashed sentence"})
        speech_engine.synthesize("the crashed sentence")
    elif mode == "resume":
        from core.mission import MissionReport, mission_engine
        from core.undo import begin_tool

        mission_engine.storage_dir = Path(argv[4])
        mission_engine.storage_dir.mkdir(parents=True, exist_ok=True)
        mission_engine._save_mission(MissionReport(mission_id="msn_crash_resume", goal="g", state="blocked"))
        begin_tool(journal, "mission_resume", {"mission_id": "msn_crash_resume"})
        mission_engine._save_mission(MissionReport(mission_id="msn_crash_resume", goal="g", state="executing"))
    elif mode == "watcher":
        from core.undo import begin_tool

        begin_tool(journal, "start_self_improvement_background_checker", {})
    elif mode == "memory":
        from core.integrations import resolve_active_project
        from core.memory import memory
        from core.undo import begin_tool

        begin_tool(journal, "memory2_remember", {"kind": "semantic", "content": "the crashed memory"})
        # The same project the tool resolves, so the journaled pre-state and the
        # row the call writes share one dedupe key.
        memory.remember("semantic", "the crashed memory", project=resolve_active_project())
        # The typed row store's own database: the facade's db_path property is the
        # legacy session/curated one, and the row this test cares about is typed.
        extra["db"] = str(memory.store.store.db_path)
    elif mode == "embedding":
        from core.embeddings import embedding_store
        from core.undo import begin_tool

        embedding_store._backend = "hash"
        begin_tool(journal, "embeddings_add", {"text": "the crashed index line", "source": "manual"})
        embedding_store.add_text("the crashed index line", source="manual")
        extra["db"] = str(embedding_store.db_path)
    elif mode == "acknowledged":
        from core.tool_registry import tool_registry

        tool_registry.load()
        tool_registry.executors["delegate_tasks"] = lambda **kw: {"success": True, "ran": True}
        from core.undo import get_undo_journal

        result = tool_registry.execute("delegate_tasks", {"prompt": "the refused work"})
        out = {
            "result": result,
            "journal_entries": len(get_undo_journal()._load_all()),
            "data_dir": str(Path(os.environ.get("HERMUS_DATA_DIR") or "")),
        }
        Path(argv[4]).write_text(json.dumps(out), encoding="utf-8")
    else:
        raise SystemExit(f"unknown mode {mode!r}")

    Path(marker).write_text(json.dumps({"pid": os.getpid(), "db": extra.get("db", "")}), encoding="utf-8")
    time.sleep(120)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
