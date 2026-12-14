"""Runtime state must not land in the checkout that ships the code.

The checkout is code, and it is the thing a person pulls into and runs. Anything
the product records while it works - the capability ledger, the decisions log,
memory - belongs under the resolved home (``CATO_HOME``), because a checkout-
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
    """A temporary home and data dir, with no Cato/Hermus variable left over.

    The test session exports ``CATO_CAPABILITY_LEDGER_PATH`` for every test; the
    probe drops it on purpose so the default resolution is what gets exercised.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CATO_", "HERMUS_"))}
    env.update(
        {
            "CATO_HOME": str(tmp_path / "home"),
            "CATO_DATA_DIR": str(tmp_path / "data"),
            "HERMUS_HOME": str(tmp_path / "no-legacy-home"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "cato.py"), *argv],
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
