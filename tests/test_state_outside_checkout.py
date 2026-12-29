"""Runtime state must not land in the checkout that ships the code.

The checkout is code, and it is the thing a person pulls into and runs. Anything
the product records while it works - the capability ledger, the decisions log,
memory - belongs under the resolved home (``ROVER_HOME``), because a checkout-
resident record is dirty source control on the next pull, invisible to backup,
and shared between two installs of the same tree.

This drives the real CLI from the checkout with a temporary home and data dir and
checks the tree is exactly what it was: same files, same sizes, same mtimes.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Directories that belong to the interpreter or the test tools, not to the
#: product's runtime state. The probe sets PYTHONDONTWRITEBYTECODE, so a bytecode
#: file appearing here would mean that was lost, not that state leaked.
_NOT_PRODUCT_STATE = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".ipynb_checkpoints",
    "node_modules",
    ".venv",
    "venv",
}


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """Every file in the checkout with its size and mtime, relative to the root."""
    files: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _NOT_PRODUCT_STATE]
        for name in filenames:
            if name.endswith((".pyc", ".pyo")):
                continue
            path = Path(dirpath) / name
            try:
                st = path.stat()
            except OSError:
                continue
            files[str(path.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return files


def _probe_env(tmp_path: Path) -> dict[str, str]:
    """A temporary home and data dir, with no Rover/Hermus variable left over.

    The test session exports ``ROVER_CAPABILITY_LEDGER_PATH`` for every test; the
    probe drops it on purpose so the default resolution is what gets exercised.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ROVER_", "rover_"))}
    env.update(
        {
            "ROVER_HOME": str(tmp_path / "home"),
            "ROVER_DATA_DIR": str(tmp_path / "data"),
            "rover_HOME": str(tmp_path / "no-legacy-home"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "rover.py"), *argv],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_a_probe_turn_records_its_state_in_the_home_and_not_in_the_checkout(tmp_path):
    before = _snapshot(ROOT)
    env = _probe_env(tmp_path)
    for argv in (
        ["powers", "add", "Checkout purity probe", "--use", "prove runtime state stays out of the checkout"],
        ["powers", "propose", "Agent wallet", "--write"],
    ):
        done = _run(argv, env)
        assert done.returncode == 0, (argv, done.stdout[-1500:], done.stderr[-1500:])
    after = _snapshot(ROOT)

    created = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    modified = sorted(path for path in set(before) & set(after) if before[path] != after[path])
    assert (created, modified, removed) == ([], [], []), (created, modified, removed)

    # ...and the state is where it was moved to, including the rows the shipped
    # ledger already carried over from the checkout.
    home = tmp_path / "home"
    ledger = home / "CAPABILITY_LEDGER.md"
    text = ledger.read_text(encoding="utf-8")
    assert "## Discovered possible powers" in text
    assert "Checkout purity probe" in text
    assert (home / "capability_proposals" / "agent-wallet.md").is_file()
    assert (home / "logs" / "capability_ledger.jsonl").is_file()


def test_register_a_scan_and_a_safety_report_write_into_the_home(tmp_path):
    """The three stores that still resolved to the checkout now resolve to the home.

    ``rover powers register`` wrote ``data/capabilities/registry.json``, a saved
    scan wrote ``data/local_defense_reports/``, and ``rover safety report --write``
    wrote ``docs/safety_reports/`` — all inside the install directory. Each is
    driven here from the checkout with a temporary home, and the whole tree must
    be exactly what it was.
    """
    before = _snapshot(ROOT)
    env = _probe_env(tmp_path)
    scan_target = tmp_path / "scan-target"
    scan_target.mkdir()
    (scan_target / "note.txt").write_text("nothing suspicious\n", encoding="utf-8")

    for argv in (
        ["powers", "register", "Checkout purity capability", "--status", "configured"],
        ["safety", "report", "--write"],
    ):
        done = _run(argv, env)
        assert done.returncode == 0, (argv, done.stdout[-1500:], done.stderr[-1500:])

    # ``rover safety scan-folder`` refuses without an approval in a cold home, so
    # the report store is driven through the same call the CLI makes after the
    # gate admits it.
    probe = tmp_path / "probe_scan.py"
    probe.write_text(
        "import sys\n"
        "from core.local_defense_scanner import scan_folder\n"
        "result = scan_folder(sys.argv[1], save_report=True)\n"
        "raise SystemExit(0 if result.get('report_saved') else 1)\n",
        encoding="utf-8",
    )
    saved = subprocess.run(
        [sys.executable, str(probe), str(scan_target)],
        cwd=ROOT,
        env={**env, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert saved.returncode == 0, (saved.stdout[-1500:], saved.stderr[-1500:])
    after = _snapshot(ROOT)

    created = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    modified = sorted(path for path in set(before) & set(after) if before[path] != after[path])
    assert (created, modified, removed) == ([], [], []), (created, modified, removed)

    home = tmp_path / "home"
    registry = home / "capabilities" / "registry.json"
    assert "Checkout purity capability" in registry.read_text(encoding="utf-8")
    assert list((home / "local_defense_reports").glob("local-defense-scan-*.md"))
    assert list((home / "safety_reports").glob("autonomy-safety-report-*.md"))


def test_a_checkout_registry_is_copied_into_the_home_once(tmp_path):
    from core.capability_registry import _migrate_checkout_registry

    legacy = tmp_path / "checkout" / "data" / "capabilities" / "registry.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"capabilities": [{"id": "cap_checkout"}]}', encoding="utf-8")
    target = tmp_path / "home" / "capabilities" / "registry.json"

    assert _migrate_checkout_registry(target, legacy) == target
    assert "cap_checkout" in target.read_text(encoding="utf-8")
    assert legacy.is_file()

    target.write_text('{"capabilities": [{"id": "cap_home"}]}', encoding="utf-8")
    assert _migrate_checkout_registry(target, legacy) is None
    assert "cap_home" in target.read_text(encoding="utf-8")
    assert "cap_checkout" not in target.read_text(encoding="utf-8")


def test_checkout_reports_are_copied_into_the_home_without_overwriting(tmp_path):
    from core.local_defense_scanner import _migrate_checkout_reports as migrate_scan_reports
    from core.safety_report import _migrate_checkout_reports as migrate_safety_reports

    legacy_scan = tmp_path / "checkout" / "data" / "local_defense_reports"
    legacy_scan.mkdir(parents=True)
    (legacy_scan / "local-defense-scan-manual-20260101-000000.md").write_text("scan\n", encoding="utf-8")
    legacy_safety = tmp_path / "checkout" / "docs" / "safety_reports"
    legacy_safety.mkdir(parents=True)
    (legacy_safety / "autonomy-safety-report-20260101-000000.md").write_text("report\n", encoding="utf-8")

    scan_home = tmp_path / "home" / "local_defense_reports"
    safety_home = tmp_path / "home" / "safety_reports"
    assert len(migrate_scan_reports(scan_home, legacy_scan)) == 1
    assert len(migrate_safety_reports(safety_home, legacy_safety)) == 1
    assert (scan_home / "local-defense-scan-manual-20260101-000000.md").is_file()
    assert (safety_home / "autonomy-safety-report-20260101-000000.md").is_file()

    # A report already in the home wins; the checkout copy is left untouched.
    (scan_home / "local-defense-scan-manual-20260101-000000.md").write_text("home\n", encoding="utf-8")
    assert migrate_scan_reports(scan_home, legacy_scan) == []
    assert (scan_home / "local-defense-scan-manual-20260101-000000.md").read_text(encoding="utf-8") == "home\n"
    assert (legacy_scan / "local-defense-scan-manual-20260101-000000.md").is_file()
