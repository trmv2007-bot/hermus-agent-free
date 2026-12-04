"""A process that journals an action and is killed before it can seal it.

One per action class, so the crash tests can kill the real writer rather than
mock a crash. The parent kills this process with SIGKILL-equivalent abruptness and
then recovers from the journal alone.

    python _crash_classes_child.py <journal_root> <marker> <mode> [path]

``mode`` is ``settings`` (a settings key changed and never sealed) or ``layout``
(a dashboard panel added and never sealed). ``path`` is the settings/layout file.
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
    else:
        raise SystemExit(f"unknown mode {mode!r}")

    Path(marker).write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(120)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
