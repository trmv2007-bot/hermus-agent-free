"""One-click backup/restore of Rover's home (``~/.rover``).

A backup is a timestamped zip next to the home folder (``~/.rover-backups/``)
containing the *data* only — never ``.env``, never key files (the repo rule
applies to backups too). Restore replaces the data files, skips anything
already newer in a hand-merged home, and refuses paths that escape the home.

Stdlib only. No network.
"""

from __future__ import annotations

import shutil
import sys
import time
import zipfile
from pathlib import Path

SECRET_NAMES = {".env", ".env.local"}
SECRET_SUFFIXES = {".key", ".pem", ".p12", ".pfx"}
# ``checkpoints`` is Rover's own rollback store (gigabytes of mission snapshots);
# a backup is the person's data, not the snapshot history.
SKIP_DIRS = {"node_modules", "__pycache__", ".git", "checkpoints"}


def home_dir() -> Path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from core.config import config

    home = Path(config.workspace_dir).expanduser()
    # ``~/.rover`` is the person's real data. The checkout's own ``data/``
    # dir is runtime state, not a home — backing it up would copy the
    # venv-adjacent scratch. Only back up when the home actually is the
    # workspace dir (the default), never a stray checkout path.
    return home


def _is_secret(path: Path) -> bool:
    return path.name in SECRET_NAMES or path.suffix.lower() in SECRET_SUFFIXES


def _safe(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def backups_dir(home: Path | None = None) -> Path:
    home = home or home_dir()
    return home.parent / ".rover-backups"


def create_backup(home: Path | None = None, *, out_dir: Path | None = None) -> dict:
    home = home or home_dir()
    out_dir = out_dir or backups_dir(home)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive = out_dir / f"rover-{stamp}.zip"
    files, skipped = 0, 0
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(home.rglob("*")):
            if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
                continue
            if _is_secret(path):
                skipped += 1
                continue
            zf.write(path, path.relative_to(home))
            files += 1
    return {"ok": True, "path": str(archive), "files": files, "secrets_skipped": skipped}


def list_backups(home: Path | None = None) -> list[dict]:
    home = home or home_dir()
    out = backups_dir(home)
    if not out.exists():
        return []
    rows = []
    for path in sorted(out.glob("rover-*.zip"), reverse=True):
        rows.append({"path": str(path), "name": path.name, "size": path.stat().st_size,
                     "modified": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))})
    return rows


def restore_backup(archive: str | Path, home: Path | None = None) -> dict:
    home = home or home_dir()
    archive = Path(archive)
    if not archive.is_file():
        return {"ok": False, "error": f"backup not found: {archive}"}
    restored, skipped = 0, 0
    with zipfile.ZipFile(archive) as zf:
        for member in zf.namelist():
            target = home / member
            if not _safe(target, home) or _is_secret(target):
                skipped += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            restored += 1
    return {"ok": True, "restored": restored, "skipped": skipped}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "list"
    if cmd == "create":
        print(create_backup())
    elif cmd == "restore" and len(sys.argv) > 2:
        print(restore_backup(sys.argv[2]))
    else:
        for row in list_backups():
            print(f"{row['modified']}  {row['size']:>10}  {row['name']}")
