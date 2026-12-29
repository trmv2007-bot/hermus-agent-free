"""Pins for the backup module and the doctor's safe-fix path.

* a backup never carries a secret (``.env`` / key files are skipped),
* restore refuses any path that escapes the home folder,
* ``apply_fixes`` on a healthy machine reports skips, never fake applies.
"""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

from tools.backup import _safe, create_backup, list_backups, restore_backup


def _home(tmp_path: Path) -> Path:
    home = tmp_path / ".rover"
    (home / "data").mkdir(parents=True)
    (home / "data" / "note.txt").write_text("keep me", encoding="utf-8")
    (home / ".env").write_text("SECRET=1", encoding="utf-8")
    (home / "data" / "id.key").write_text("SECRETKEY", encoding="utf-8")
    return home


def test_backup_never_carries_secrets(tmp_path):
    home = _home(tmp_path)
    result = create_backup(home=home, out_dir=tmp_path / "backups")
    assert result["files"] >= 1
    archive = Path(result["path"])
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert not any(n.endswith(".env") for n in names), names
    assert not any(n.endswith(".key") for n in names), names
    assert any(n.endswith("note.txt") for n in names), names


def test_restore_refuses_paths_outside_home(tmp_path):
    home = _home(tmp_path)
    assert _safe(home / "data" / "note.txt", home)
    assert not _safe(tmp_path / "elsewhere.txt", home)
    assert not _safe(home / ".." / "elsewhere.txt", home)


def test_restore_roundtrip(tmp_path):
    home = _home(tmp_path)
    result = create_backup(home=home, out_dir=tmp_path / "backups")
    (home / "data" / "note.txt").write_text("changed", encoding="utf-8")
    out = restore_backup(Path(result["path"]), home=home)
    assert out["ok"] is True
    assert (home / "data" / "note.txt").read_text(encoding="utf-8") == "keep me"
    # list_backups reads the default backups dir beside the home; the
    # fixture put the archive in an explicit out_dir, so check that file
    # directly instead of the listing.
    assert Path(result["path"]).parent == tmp_path / "backups"


def test_doctor_apply_fixes_on_healthy_machine_skips(tmp_path, monkeypatch):
    from core.doctor import RoverDoctor

    # No legacy names set: every fix is an honest skip, never a fake apply.
    monkeypatch.delenv("rover_POOLED_API_KEY", raising=False)
    monkeypatch.delenv("rover_POOLED_API_KEY", raising=False)
    result = RoverDoctor().apply_fixes()
    assert result["applied"] == []
    skipped = {s.get("fix") for s in result["skipped"]}
    assert "legacy_env_names" in skipped


def test_doctor_apply_fixes_maps_legacy_names_without_leaking(tmp_path, monkeypatch):
    import sys

    from core.doctor import RoverDoctor

    # apply_fixes persists mapped names into the Windows User environment on
    # Windows. Patch the registry calls so running the suite never writes the
    # real HKCU\Environment: a test value there once shadowed the person's
    # real ROVER_POOLED_API_KEY and pushed Rover onto a keyless fallback.
    persisted: list[tuple[str, str]] = []

    class _Key:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    if sys.platform.startswith("win"):
        import winreg

        monkeypatch.setattr(winreg, "OpenKey", lambda *a, **k: _Key())
        monkeypatch.setattr(
            winreg, "SetValueEx", lambda key, name, reserved, typ, value: persisted.append((name, value))
        )

    monkeypatch.setenv("rover_POOLED_API_KEY", "test-value-xyz")
    monkeypatch.delenv("ROVER_POOLED_API_KEY", raising=False)
    result = RoverDoctor().apply_fixes()
    applied = {a.get("fix") for a in result["applied"]}
    assert "legacy_env_names" in applied
    # the fix must never print the secret value anywhere in its report
    assert "test-value-xyz" not in str(result)
    if sys.platform.startswith("win"):
        # the persistence attempt targets the ROVER_ name, not the legacy one
        assert persisted == [("ROVER_POOLED_API_KEY", "test-value-xyz")]


def test_backup_routes_exist(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from gateway.gateway import app

    client = TestClient(app)
    res = client.get("/api/v1/backup")
    assert res.status_code == 200, res.text[:200]
    assert "backups" in res.json()
