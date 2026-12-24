"""Checkpoint retention and backup exclusion.

* a checkpoint no longer copies Rover's own runtime directories (logs, memory,
  undo, uploads) - they were 99% of every mission snapshot;
* prune() keeps the newest N, caps total size, never removes the newest
  checkpoint, and dry_run deletes nothing;
* checkpoint() only auto-prunes when retention is configured;
* a backup skips the checkpoints store.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from core.config import config
from core.rollback import RollbackManager
from tools.backup import create_backup


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "logs").mkdir(parents=True)
    (root / "memory").mkdir()
    (root / "undo").mkdir()
    (root / "uploads").mkdir()
    (root / "logs" / "permissions.jsonl").write_text("x" * 4096, encoding="utf-8")
    (root / "memory" / "approval_grants.json").write_text("{}", encoding="utf-8")
    (root / "undo" / "entry.json").write_text("{}", encoding="utf-8")
    (root / "uploads" / "notes.docx").write_text("doc", encoding="utf-8")
    (root / "projects").mkdir()
    (root / "projects" / "plan.txt").write_text("keep in the snapshot", encoding="utf-8")
    return root


def test_checkpoint_skips_rover_runtime_dirs(tmp_path):
    root = _workspace(tmp_path)
    rm = RollbackManager(storage_dir=tmp_path / "checkpoints", workspace_dir=root)
    cp = rm.checkpoint(label="mission_start")
    recorded = {k.replace("\\", "/") for k in cp.files}
    assert "projects/plan.txt" in recorded
    for skipped in (
        "logs/permissions.jsonl",
        "memory/approval_grants.json",
        "undo/entry.json",
        "uploads/notes.docx",
    ):
        assert skipped not in recorded, skipped
    snap = Path(cp.snapshot_dir)
    for ignored in ("logs", "memory", "undo", "uploads"):
        assert not (snap / ignored).exists(), ignored


def test_prune_keeps_newest_and_reports(tmp_path):
    root = _workspace(tmp_path)
    rm = RollbackManager(storage_dir=tmp_path / "checkpoints", workspace_dir=root)
    cps = [rm.checkpoint(label=f"cp{i}") for i in range(5)]
    out = rm.prune(keep=2, max_bytes=0)
    assert out["success"] is True
    assert out["deleted"] == 3 and out["kept"] == 2
    assert out["freed_bytes"] > 0
    remaining = {c.id for c in rm.list_checkpoints()}
    assert remaining == {cps[-1].id, cps[-2].id}


def test_prune_dry_run_deletes_nothing(tmp_path):
    root = _workspace(tmp_path)
    rm = RollbackManager(storage_dir=tmp_path / "checkpoints", workspace_dir=root)
    cps = [rm.checkpoint(label=f"cp{i}") for i in range(4)]
    out = rm.prune(keep=1, max_bytes=0, dry_run=True)
    assert out["dry_run"] is True
    assert out["deleted"] == 3 and out["kept"] == 1
    assert len(out["ids"]) == 3
    assert len(rm.list_checkpoints()) == 4
    for cp in cps:
        assert (rm.storage_dir / cp.id).is_dir()


def test_prune_size_cap_never_removes_newest_and_drops_orphans_first(tmp_path):
    root = _workspace(tmp_path)
    rm = RollbackManager(storage_dir=tmp_path / "checkpoints", workspace_dir=root)
    orphan = rm.storage_dir / "chk_orphan_no_meta"
    orphan.mkdir(parents=True)
    (orphan / "junk.bin").write_bytes(b"x" * 2048)
    cps = [rm.checkpoint(label=f"cp{i}") for i in range(3)]

    # 1 byte cap: every older checkpoint goes, the newest stays even though the
    # store is still above the cap.
    out = rm.prune(keep=0, max_bytes=1)
    assert out["kept"] == 1
    assert out["remaining_bytes"] > 1
    remaining = rm.list_checkpoints()
    assert [c.id for c in remaining] == [cps[-1].id]
    assert not orphan.exists()
    assert out["deleted"] == 3


def test_checkpoint_auto_prunes_only_when_configured(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    monkeypatch.setattr(config, "checkpoint_keep", 2, raising=False)
    monkeypatch.setattr(config, "checkpoint_max_mb", 0, raising=False)
    rm = RollbackManager(storage_dir=tmp_path / "cp_on", workspace_dir=root)
    cps = [rm.checkpoint(label=f"cp{i}") for i in range(4)]
    remaining = [c.id for c in rm.list_checkpoints()]
    assert remaining == [cps[-1].id, cps[-2].id]

    monkeypatch.setattr(config, "checkpoint_keep", 0, raising=False)
    rm2 = RollbackManager(storage_dir=tmp_path / "cp_off", workspace_dir=root)
    for i in range(4):
        rm2.checkpoint(label=f"cp{i}")
    assert len(rm2.list_checkpoints()) == 4


def test_backup_skips_checkpoints_store(tmp_path):
    home = tmp_path / ".rover"
    (home / "data").mkdir(parents=True)
    (home / "data" / "note.txt").write_text("keep me", encoding="utf-8")
    store = home / "checkpoints" / "chk_123" / "files"
    store.mkdir(parents=True)
    (store / "blob.bin").write_bytes(b"x" * 1024)
    result = create_backup(home=home, out_dir=tmp_path / "backups")
    with zipfile.ZipFile(result["path"]) as zf:
        names = zf.namelist()
    assert any(n.endswith("note.txt") for n in names), names
    assert not any("checkpoints" in n.split("/") for n in names), names
