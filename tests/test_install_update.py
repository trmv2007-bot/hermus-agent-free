"""The update path of ``install.ps1``, driven through Windows PowerShell.

Every test builds a throwaway remote whose ``setup.ps1`` is a stub, so the real
installer runs its real update branch and then reports that the canonical setup
was reached, without installing anything or touching a person's checkout.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_PS1 = REPO_ROOT / "install.ps1"
GIT = shutil.which("git")
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="install.ps1 is the Windows installer"),
    pytest.mark.skipif(GIT is None, reason="git is not installed"),
    pytest.mark.skipif(POWERSHELL is None, reason="Windows PowerShell is not installed"),
]

TIMEOUT_SECONDS = 300

#: Stands in for the canonical setup so the update branch can finish. It keeps
#: the same switches install.ps1 forwards, and says one line so a test can prove
#: the installer reached it.
STUB_SETUP = (
    "param([switch]$Repair,[switch]$VerifyOnly,[switch]$SkipSystem,[switch]$SkipOptional)\r\n"
    'Write-Host "[stub] setup.ps1 reached"\r\n'
    "exit 0\r\n"
)


def _git(*args: object, cwd: Path | None = None) -> str:
    """Run git, returning its trimmed stdout; a non-zero exit is a test bug."""
    completed = subprocess.run(
        [GIT or "git", *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SECONDS,
    )
    assert completed.returncode == 0, f"git {' '.join(map(str, args))} failed:\n{completed.stdout}\n{completed.stderr}"
    return completed.stdout.strip()


def _make_remote(root: Path, commits: int) -> tuple[Path, Path]:
    """A bare remote plus its seed clone, both alive for the whole test.

    The seed is advanced and pushed to simulate the upstream moving on after a
    person installed; ``setup.ps1`` is in the tree from the first commit so any
    clone can reach it.
    """
    remote = root / "remote.git"
    seed = root / "seed"
    _git("init", "--bare", "-q", remote)
    _git("init", "-q", "-b", "main", seed)
    _git("config", "user.name", "HOME-297 fixture", cwd=seed)
    _git("config", "user.email", "home-297@example.invalid", cwd=seed)
    (seed / "setup.ps1").write_text(STUB_SETUP, encoding="utf-8")
    (seed / "history.txt").write_text("1\n", encoding="utf-8")
    _git("add", "setup.ps1", "history.txt", cwd=seed)
    _git("commit", "-qm", "c1", cwd=seed)
    for number in range(2, commits + 1):
        _git("commit", "-q", "--allow-empty", "-m", f"c{number}", cwd=seed)
    _git("remote", "add", "origin", remote, cwd=seed)
    _git("push", "-q", "origin", "main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=remote)
    return remote, seed


def _advance(seed: Path, commits: int = 3) -> None:
    """Move the remote tip forward, changing a tracked file as well."""
    for number in range(1, commits + 1):
        with (seed / "history.txt").open("a", encoding="utf-8") as history:
            history.write(f"later {number}\n")
        _git("commit", "-qam", f"later {number}", cwd=seed)
    _git("push", "-q", "origin", "main", cwd=seed)


def _clone(root: Path, remote: Path, name: str, depth: int | None = None) -> Path:
    """Clone the fixture remote; a depth makes the checkout shallow."""
    destination = root / name
    args: list[object] = ["clone", "-q", "--no-local"]
    if depth is not None:
        args += ["--depth", depth]
    args += [remote, destination]
    _git(*args)
    return destination


def _head(repo: Path) -> str:
    return _git("rev-parse", "HEAD", cwd=repo)


def _is_shallow(repo: Path) -> bool:
    return _git("rev-parse", "--is-shallow-repository", cwd=repo) == "true"


def _status(repo: Path) -> str:
    return _git("status", "--porcelain", cwd=repo)


def _run_installer(install_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            POWERSHELL or "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(INSTALL_PS1),
            "-InstallDir",
            str(install_dir),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SECONDS,
    )


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_a_shallow_checkout_that_is_behind_updates_to_the_tip(tmp_path: Path) -> None:
    remote, seed = _make_remote(tmp_path, commits=5)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    behind = _head(checkout)
    _advance(seed)
    tip = _head(seed)

    result = _run_installer(checkout)

    assert result.returncode == 0, _output(result)
    assert _head(checkout) == tip != behind
    assert _status(checkout) == ""
    assert "later 3" in (checkout / "history.txt").read_text(encoding="utf-8")
    assert "[stub] setup.ps1 reached" in result.stdout


def test_a_local_edit_to_a_tracked_file_refuses_and_names_the_path(tmp_path: Path) -> None:
    remote, seed = _make_remote(tmp_path, commits=5)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    before = _head(checkout)
    _advance(seed)
    (checkout / "history.txt").write_text("edited on this machine\n", encoding="utf-8")

    result = _run_installer(checkout)
    output = _output(result)

    assert result.returncode != 0
    assert "history.txt" in output, output
    assert "local/diverged changes" not in output, output
    assert _head(checkout) == before
    assert (checkout / "history.txt").read_text(encoding="utf-8") == "edited on this machine\n"


def test_a_checkout_that_is_already_current_is_a_no_op(tmp_path: Path) -> None:
    remote, _seed = _make_remote(tmp_path, commits=5)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    before = _head(checkout)

    result = _run_installer(checkout)

    assert result.returncode == 0, _output(result)
    assert "Already up to date" in result.stdout
    assert _head(checkout) == before
    assert _status(checkout) == ""


def test_a_full_checkout_updates_and_stays_full(tmp_path: Path) -> None:
    remote, seed = _make_remote(tmp_path, commits=5)
    checkout = _clone(tmp_path, remote, "install")
    assert _is_shallow(checkout) is False
    _advance(seed)
    tip = _head(seed)

    result = _run_installer(checkout)

    assert result.returncode == 0, _output(result)
    assert _head(checkout) == tip
    assert _is_shallow(checkout) is False


def test_a_shallow_update_fetches_only_the_history_it_needs(tmp_path: Path) -> None:
    remote, seed = _make_remote(tmp_path, commits=80)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    _advance(seed)
    tip = _head(seed)

    result = _run_installer(checkout)

    assert result.returncode == 0, _output(result)
    assert _head(checkout) == tip
    # The fix deepens the shallow history instead of unshallowing the whole
    # repository, so the checkout stays shallow and knows far fewer than 80
    # commits after updating.
    assert _is_shallow(checkout) is True
    assert int(_git("rev-list", "--count", "HEAD", cwd=checkout)) < 80


def test_a_local_commit_ahead_is_named_and_not_dropped(tmp_path: Path) -> None:
    remote, _seed = _make_remote(tmp_path, commits=5)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    _git("config", "user.name", "HOME-297 fixture", cwd=checkout)
    _git("config", "user.email", "home-297@example.invalid", cwd=checkout)
    (checkout / "local.txt").write_text("mine\n", encoding="utf-8")
    _git("add", "local.txt", cwd=checkout)
    _git("commit", "-qm", "my local work", cwd=checkout)
    before = _head(checkout)

    result = _run_installer(checkout)
    output = _output(result)

    assert result.returncode != 0
    assert "my local work" in output, output
    assert _head(checkout) == before
    assert (checkout / "local.txt").read_text(encoding="utf-8") == "mine\n"
