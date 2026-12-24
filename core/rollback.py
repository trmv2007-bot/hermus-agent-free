"""Transactional Rollback & Checkpoint Manager for Rover.

Provides deterministic recovery points and transaction boundaries for agent development,
refactoring, and autonomous tasks. Features an explicit Git transaction state machine
(CREATED → ACTIVE → TESTING → VERIFIED → COMMITTING → MERGING → COMMITTED)
with crash recovery and automatic rollback on abort.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any

from .workspace import workspace


class GitTxState(str, Enum):
    CREATED = "created"
    ACTIVE = "active"
    TESTING = "testing"
    VERIFIED = "verified"
    COMMITTING = "committing"
    MERGING = "merging"
    COMMITTED = "committed"
    ABORTING = "aborting"
    ABORTED = "aborted"


def _compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


@dataclass
class Checkpoint:
    id: str
    label: str
    timestamp: str
    workspace_path: str
    files: dict[str, str] = field(default_factory=dict)  # rel_path -> sha256
    snapshot_dir: str | None = None
    git_branch: str | None = None
    git_commit: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Checkpoint:
        return cls(**data)


class RollbackManager:
    """Manages workspace snapshots, state recovery, and transactional Git workflows."""

    def __init__(
        self,
        storage_dir: Path | None = None,
        workspace_dir: Path | None = None,
    ):
        self.storage_dir = storage_dir or (workspace.root / "checkpoints")
        self.workspace_dir = workspace_dir or workspace.root
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self._active_tx_file = self.storage_dir / "git_tx_active.json"
        self._active_git_tx: dict[str, Any] | None = self._load_active_tx()

    def _load_active_tx(self) -> dict[str, Any] | None:
        if self._active_tx_file.exists():
            try:
                return json.loads(self._active_tx_file.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def _save_active_tx(self, tx: dict[str, Any] | None) -> None:
        if tx is None:
            if self._active_tx_file.exists():
                try:
                    self._active_tx_file.unlink()
                except Exception:
                    pass
        else:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            self._active_tx_file.write_text(json.dumps(tx, indent=2), encoding="utf-8")

    def _ensure_git_exclude(self, root: Path) -> None:
        exclude_file = root / ".git" / "info" / "exclude"
        if exclude_file.parent.exists():
            try:
                existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
                needed = ["checkpoints/", "git_tx_active.json", "artifacts/", "missions/", ".rover/"]
                to_add = [item for item in needed if item not in existing]
                if to_add:
                    exclude_file.write_text(existing.rstrip() + "\n" + "\n".join(to_add) + "\n", encoding="utf-8")
            except Exception:
                pass

    def _ignore_file(self, rel_path: Path) -> bool:
        parts = rel_path.parts
        ignored_names = {
            ".git",
            "__pycache__",
            ".venv",
            "venv",
            "node_modules",
            ".mypy_cache",
            ".pytest_cache",
            ".tox",
            "dist",
            "build",
            ".rover",
            "checkpoints",
            "artifacts",
            "missions",
            # Rover's own runtime state under the home - logs, memory, undo and
            # uploads grew every mission checkpoint to ~1.7 MB (99% logs/*.jsonl)
            # and are not what a restore of the person's workspace is for.
            "logs",
            "memory",
            "undo",
            "uploads",
        }
        return any(p in ignored_names or p.endswith(".pyc") for p in parts)

    def checkpoint(
        self,
        label: str,
        target_dir: Path | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Checkpoint:
        root = target_dir or self.workspace_dir
        cid = f"chk_{int(time.time())}_{os.urandom(3).hex()}"
        snapshot_path = self.storage_dir / cid
        snapshot_path.mkdir(parents=True, exist_ok=True)

        files_map: dict[str, str] = {}
        if root.exists():
            for p in root.rglob("*"):
                if p.is_file():
                    try:
                        rel = p.relative_to(root)
                        if self._ignore_file(rel):
                            continue
                        sha = _compute_sha256(p)
                        files_map[str(rel)] = sha

                        dest = snapshot_path / "files" / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(p, dest)
                    except Exception:
                        continue

        git_branch = None
        git_commit = None
        try:
            # External-tool output is bytes, not the locale's text: decode UTF-8, replace undecodable bytes.
            res = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            if res.returncode == 0:
                git_branch = res.stdout.strip()
            res2 = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            if res2.returncode == 0:
                git_commit = res2.stdout.strip()
        except Exception:
            pass

        cp = Checkpoint(
            id=cid,
            label=label,
            timestamp=datetime.now().isoformat(),
            workspace_path=str(root),
            files=files_map,
            snapshot_dir=str(snapshot_path / "files"),
            git_branch=git_branch,
            git_commit=git_commit,
            metadata=metadata or {},
        )

        meta_file = snapshot_path / "meta.json"
        meta_file.write_text(json.dumps(cp.to_dict(), indent=2), encoding="utf-8")

        # Retention runs only when configured (ROVER_CHECKPOINT_KEEP /
        # ROVER_CHECKPOINT_MAX_MB); both default to 0 so an existing backlog is
        # never deleted without the person opting in.
        try:
            from .config import config as _cfg

            if int(getattr(_cfg, "checkpoint_keep", 0) or 0) > 0 or int(getattr(_cfg, "checkpoint_max_mb", 0) or 0) > 0:
                self.prune()
        except Exception:
            pass
        return cp

    def list_checkpoints(self) -> list[Checkpoint]:
        checkpoints: list[Checkpoint] = []
        if not self.storage_dir.exists():
            return checkpoints

        for p in self.storage_dir.iterdir():
            if p.is_dir():
                meta = p / "meta.json"
                if meta.exists():
                    try:
                        data = json.loads(meta.read_text(encoding="utf-8"))
                        checkpoints.append(Checkpoint.from_dict(data))
                    except Exception:
                        continue
        checkpoints.sort(key=lambda c: c.timestamp, reverse=True)
        return checkpoints

    def get_checkpoint(self, checkpoint_id: str) -> Checkpoint | None:
        meta = self.storage_dir / checkpoint_id / "meta.json"
        if not meta.exists():
            return None
        try:
            return Checkpoint.from_dict(json.loads(meta.read_text(encoding="utf-8")))
        except Exception:
            return None

    def diff(self, checkpoint_id: str) -> dict[str, Any]:
        cp = self.get_checkpoint(checkpoint_id)
        if not cp:
            return {"success": False, "error": f"Checkpoint {checkpoint_id} not found"}

        root = Path(cp.workspace_path)
        current_files: dict[str, str] = {}
        if root.exists():
            for p in root.rglob("*"):
                if p.is_file():
                    try:
                        rel = p.relative_to(root)
                        if self._ignore_file(rel):
                            continue
                        current_files[str(rel)] = _compute_sha256(p)
                    except Exception:
                        continue

        old_files = set(cp.files.keys())
        new_files = set(current_files.keys())

        added = list(new_files - old_files)
        deleted = list(old_files - new_files)
        modified = [f for f in (old_files & new_files) if cp.files[f] != current_files[f]]
        unchanged = [f for f in (old_files & new_files) if cp.files[f] == current_files[f]]

        return {
            "success": True,
            "checkpoint_id": checkpoint_id,
            "label": cp.label,
            "added": added,
            "deleted": deleted,
            "modified": modified,
            "unchanged_count": len(unchanged),
            "has_changes": bool(added or deleted or modified),
        }

    def restore(self, checkpoint_id: str) -> dict[str, Any]:
        cp = self.get_checkpoint(checkpoint_id)
        if not cp:
            return {"success": False, "error": f"Checkpoint {checkpoint_id} not found"}

        root = Path(cp.workspace_path)
        snapshot_files_dir = Path(cp.snapshot_dir) if cp.snapshot_dir else (self.storage_dir / checkpoint_id / "files")
        if not snapshot_files_dir.exists():
            return {"success": False, "error": f"Snapshot directory {snapshot_files_dir} missing"}

        diff_info = self.diff(checkpoint_id)
        restored_files = []
        deleted_files = []

        for rel in diff_info.get("added", []):
            target = root / rel
            if target.exists():
                try:
                    target.unlink()
                    deleted_files.append(rel)
                except Exception:
                    pass

        for rel in list(cp.files.keys()):
            source = snapshot_files_dir / rel
            dest = root / rel
            if source.exists():
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, dest)
                    restored_files.append(rel)
                except Exception:
                    continue

        return {
            "success": True,
            "checkpoint_id": checkpoint_id,
            "label": cp.label,
            "restored_count": len(restored_files),
            "deleted_count": len(deleted_files),
            "restored_files": restored_files,
            "deleted_files": deleted_files,
        }

    def delete_checkpoint(self, checkpoint_id: str) -> bool:
        path = self.storage_dir / checkpoint_id
        if path.exists():
            try:
                shutil.rmtree(path)
                return True
            except Exception:
                return False
        return False

    @staticmethod
    def _dir_size(path: Path) -> int:
        total = 0
        try:
            for f in path.rglob("*"):
                try:
                    if f.is_file():
                        total += f.stat().st_size
                except OSError:
                    continue
        except OSError:
            pass
        return total

    def prune(
        self,
        keep: int | None = None,
        max_bytes: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Checkpoint retention: keep the newest ``keep`` and cap the store size.

        The newest ``keep`` checkpoints are never candidates for the count cap,
        and the newest checkpoint is never removed by the size cap. Orphan
        directories without ``meta.json`` sort below real checkpoints and are
        the first to go. ``0``/``None`` for both limits disables that limit;
        ``None`` falls back to the config values (``checkpoint_keep``,
        ``checkpoint_max_mb``). ``dry_run`` reports what would go without
        deleting anything.
        """
        if keep is None or max_bytes is None:
            try:
                from .config import config as _cfg

                if keep is None:
                    keep = int(getattr(_cfg, "checkpoint_keep", 0) or 0)
                if max_bytes is None:
                    mb = int(getattr(_cfg, "checkpoint_max_mb", 0) or 0)
                    max_bytes = mb * 1024 * 1024 if mb > 0 else 0
            except Exception:
                keep = keep or 0
                max_bytes = max_bytes or 0
        keep = max(0, int(keep or 0))
        max_bytes = max(0, int(max_bytes or 0))
        if not self.storage_dir.exists():
            return {
                "success": True,
                "total": 0,
                "kept": 0,
                "deleted": 0,
                "freed_bytes": 0,
                "remaining_bytes": 0,
                "dry_run": bool(dry_run),
                "ids": [],
            }

        entries: list[dict[str, Any]] = []
        for p in self.storage_dir.iterdir():
            if not p.is_dir():
                continue
            meta = p / "meta.json"
            has_meta = meta.exists()
            ts = ""
            if has_meta:
                try:
                    ts = str(json.loads(meta.read_text(encoding="utf-8")).get("timestamp") or "")
                except Exception:
                    ts = ""
            try:
                mtime = meta.stat().st_mtime if has_meta else p.stat().st_mtime
            except OSError:
                mtime = 0.0
            entries.append(
                {
                    "path": p,
                    "id": p.name,
                    "ts": ts,
                    "mtime": mtime,
                    "has_meta": has_meta,
                    "size": self._dir_size(p),
                }
            )
        entries.sort(key=lambda x: (x["has_meta"], x["ts"], x["mtime"]), reverse=True)
        total = len(entries)

        victims: list[dict[str, Any]] = []
        if keep > 0 and len(entries) > keep:
            victims.extend(entries[keep:])
            entries = entries[:keep]
        if max_bytes > 0:
            remaining = sum(x["size"] for x in entries)
            cut = len(entries)
            while remaining > max_bytes and cut > 1:
                cut -= 1
                victims.append(entries[cut])
                remaining -= entries[cut]["size"]
            entries = entries[:cut]

        if dry_run:
            removed = [x["id"] for x in victims]
            freed = sum(x["size"] for x in victims)
        else:
            removed = []
            freed = 0
            for x in victims:
                try:
                    shutil.rmtree(x["path"])
                    removed.append(x["id"])
                    freed += x["size"]
                except Exception:
                    continue
        return {
            "success": True,
            "total": total,
            "kept": len(entries),
            "deleted": len(removed),
            "freed_bytes": freed,
            "remaining_bytes": sum(x["size"] for x in entries),
            "dry_run": bool(dry_run),
            "ids": removed[:50],
        }

    # -- Hardened Git-aware transactional state machine -----------------
    def start_git_transaction(
        self,
        repo_dir: Path | None = None,
        transaction_name: str | None = None,
    ) -> dict[str, Any]:
        root = repo_dir or self.workspace_dir
        self._ensure_git_exclude(root)
        tx_id = transaction_name or f"tx_{int(time.time())}_{os.urandom(2).hex()}"
        branch_name = f"rover/{tx_id}"

        try:
            res = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=True,
            )
            original_branch = res.stdout.strip()

            subprocess.run(
                ["git", "checkout", "-b", branch_name],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=True,
            )

            self._active_git_tx = {
                "id": tx_id,
                "state": GitTxState.ACTIVE.value,
                "branch": branch_name,
                "original_branch": original_branch,
                "repo_dir": str(root),
                "started_at": datetime.now().isoformat(),
            }
            self._save_active_tx(self._active_git_tx)
            return {"success": True, "transaction": self._active_git_tx}
        except Exception as e:
            return {"success": False, "error": f"Failed to start git transaction: {e}"}

    def transition_state(self, new_state: GitTxState) -> None:
        if self._active_git_tx:
            self._active_git_tx["state"] = new_state.value
            self._save_active_tx(self._active_git_tx)

    def commit_git_transaction(
        self,
        message: str = "Apply verified changes from Rover agent",
    ) -> dict[str, Any]:
        if not self._active_git_tx:
            return {"success": False, "error": "No active git transaction"}

        tx = self._active_git_tx
        root = Path(tx["repo_dir"])
        tx_branch = tx["branch"]
        target_branch = tx["original_branch"]
        self._ensure_git_exclude(root)

        try:
            self.transition_state(GitTxState.COMMITTING)
            subprocess.run(["git", "add", "-A"], cwd=str(root), check=True, timeout=10)
            subprocess.run(
                ["git", "commit", "-m", message],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )

            self.transition_state(GitTxState.MERGING)
            subprocess.run(["git", "checkout", target_branch], cwd=str(root), check=True, timeout=10)
            res_merge = subprocess.run(
                ["git", "merge", "--no-ff", tx_branch, "-m", f"Merge {tx_branch}: {message}"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            subprocess.run(["git", "branch", "-D", tx_branch], cwd=str(root), capture_output=True)

            self.transition_state(GitTxState.COMMITTED)
            self._active_git_tx = None
            self._save_active_tx(None)

            return {
                "success": res_merge.returncode == 0,
                "target_branch": target_branch,
                "merged_branch": tx_branch,
                "output": res_merge.stdout + res_merge.stderr,
            }
        except Exception as e:
            self.abort_git_transaction()
            return {"success": False, "error": f"Failed to commit git transaction: {e}"}

    def abort_git_transaction(self) -> dict[str, Any]:
        if not self._active_git_tx:
            return {"success": False, "error": "No active git transaction"}

        tx = self._active_git_tx
        root = Path(tx["repo_dir"])
        tx_branch = tx["branch"]
        target_branch = tx["original_branch"]
        self._ensure_git_exclude(root)

        try:
            self.transition_state(GitTxState.ABORTING)
            subprocess.run(["git", "checkout", target_branch], cwd=str(root), check=True, timeout=10)
            subprocess.run(["git", "branch", "-D", tx_branch], cwd=str(root), capture_output=True)

            self.transition_state(GitTxState.ABORTED)
            self._active_git_tx = None
            self._save_active_tx(None)

            return {
                "success": True,
                "restored_branch": target_branch,
                "discarded_branch": tx_branch,
            }
        except Exception as e:
            self._active_git_tx = None
            self._save_active_tx(None)
            return {"success": False, "error": f"Failed to abort git transaction: {e}"}


rollback_manager = RollbackManager()
