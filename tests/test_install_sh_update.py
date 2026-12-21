"""The update path of ``install.sh``, driven through bash.

The bash installer serves Linux, macOS and Android/Termux. Every test builds a
throwaway remote whose ``setup.sh`` is a stub, so the real installer runs its
real clone and update branches and then reports that the canonical setup was
reached, without installing anything or touching a person's checkout.

The reported defect was a shallow clone that could never update: a depth-1
checkout plus ``fetch --depth 1`` left the fetched tip grafted parentless, so
``pull --ff-only`` called a clean checkout diverged. These tests pin the
replacement contract, the same one ``install.ps1`` has: a checkout installed
once is updatable later, a shallow one deepens only the history it needs, an
already-current checkout is a no-op, and a real local edit is named instead of
being called divergence.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from _bash import find_bash

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"
GIT = shutil.which("git")
BASH = find_bash()

pytestmark = [
    pytest.mark.skipif(GIT is None, reason="git is not installed"),
    pytest.mark.skipif(BASH is None, reason="bash is not installed"),
]

TIMEOUT_SECONDS = 300

#: Stands in for the canonical setup so the installer can finish. It keeps the
#: same job the real setup.sh has after the repository is in place, and says one
#: line so a test can prove the installer reached it.
STUB_SETUP = '#!/usr/bin/env bash\necho "[stub] setup.sh reached"\nexit 0\n'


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


def _make_remote(root: Path, commits: int, *, executable: bool = True) -> tuple[Path, Path]:
    """A bare remote plus its seed clone, both alive for the whole test.

    The seed is advanced and pushed to simulate the upstream moving on after a
    person installed; ``setup.sh`` is in the tree from the first commit so any
    clone can reach it.
    """
    remote = root / "remote.git"
    seed = root / "seed"
    _git("init", "--bare", "-q", remote)
    _git("init", "-q", "-b", "main", seed)
    _git("config", "user.name", "HOME-297 fixture", cwd=seed)
    _git("config", "user.email", "home-297@example.invalid", cwd=seed)
    (seed / "setup.sh").write_text(STUB_SETUP, encoding="utf-8")
    # The repository commits ``setup.sh`` 100755, so a clone already has the
    # executable bit. A stub written 100644 would be chmodded by the installer
    # and then read back as ``M setup.sh``: a local edit the person never made.
    os.chmod(seed / "setup.sh", 0o755 if executable else 0o644)
    (seed / "history.txt").write_text("1\n", encoding="utf-8")
    _git("add", "setup.sh", "history.txt", cwd=seed)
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


def _file_url(path: Path) -> str:
    """A ``file://`` URL the installer's clone honours on both platforms.

    Git parses ``file:///C:/x`` as the POSIX path ``/C:/x`` on Windows, so the
    two-slash form carries a drive letter; POSIX needs the third slash.
    """
    return "file://" + path.as_posix()


def _run_installer(tmp_path: Path, install_dir: Path, remote: Path) -> subprocess.CompletedProcess[str]:
    """Run the real installer against the fixture remote, with its setup stubbed."""
    env = dict(os.environ)
    env.update(
        {
            "ROVER_INSTALL_DIR": install_dir.as_posix(),
            "ROVER_REF": "main",
            # A file:// URL keeps Git from taking its local-clone shortcut,
            # which ignores --depth; the installer's own shallow clone is then
            # observable exactly as it would be over https.
            "ROVER_REPO": _file_url(remote),
            # install.sh itself never touches a home, but the rule is the same
            # for every process a batch starts: no run may reach the real one.
            "ROVER_HOME": (tmp_path / "home").as_posix(),
            "ROVER_DATA_DIR": (tmp_path / "home" / "data").as_posix(),
        }
    )
    return subprocess.run(
        [BASH or "bash", INSTALL_SH.as_posix()],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SECONDS,
        env=env,
    )


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_a_shallow_checkout_that_is_behind_updates_to_the_tip(tmp_path: Path) -> None:
    remote, seed = _make_remote(tmp_path, commits=5)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    behind = _head(checkout)
    _advance(seed)
    tip = _head(seed)

    result = _run_installer(tmp_path, checkout, remote)

    assert result.returncode == 0, _output(result)
    assert _head(checkout) == tip != behind
    assert _status(checkout) == ""
    assert "later 3" in (checkout / "history.txt").read_text(encoding="utf-8")
    assert "[stub] setup.sh reached" in result.stdout


def test_a_fresh_install_is_shallow_and_can_update_later(tmp_path: Path) -> None:
    """The rule the defect broke: install once, update later, from the installer."""
    remote, seed = _make_remote(tmp_path, commits=5)
    checkout = tmp_path / "install"

    first = _run_installer(tmp_path, checkout, remote)

    assert first.returncode == 0, _output(first)
    assert (checkout / ".git").is_dir()
    assert _is_shallow(checkout) is True
    installed = _head(checkout)
    assert "[stub] setup.sh reached" in first.stdout

    _advance(seed)
    tip = _head(seed)
    second = _run_installer(tmp_path, checkout, remote)

    assert second.returncode == 0, _output(second)
    assert _head(checkout) == tip != installed
    assert _status(checkout) == ""
    assert "later 3" in (checkout / "history.txt").read_text(encoding="utf-8")


def test_a_local_edit_to_a_tracked_file_refuses_and_names_the_path(tmp_path: Path) -> None:
    remote, seed = _make_remote(tmp_path, commits=5)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    before = _head(checkout)
    _advance(seed)
    (checkout / "history.txt").write_text("edited on this machine\n", encoding="utf-8")

    result = _run_installer(tmp_path, checkout, remote)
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

    result = _run_installer(tmp_path, checkout, remote)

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

    result = _run_installer(tmp_path, checkout, remote)

    assert result.returncode == 0, _output(result)
    assert _head(checkout) == tip
    assert _is_shallow(checkout) is False


def test_a_shallow_update_fetches_only_the_history_it_needs(tmp_path: Path) -> None:
    remote, seed = _make_remote(tmp_path, commits=80)
    checkout = _clone(tmp_path, remote, "install", depth=1)
    _advance(seed)
    tip = _head(seed)

    result = _run_installer(tmp_path, checkout, remote)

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

    result = _run_installer(tmp_path, checkout, remote)
    output = _output(result)

    assert result.returncode != 0
    assert "my local work" in output, output
    assert _head(checkout) == before
    assert (checkout / "local.txt").read_text(encoding="utf-8") == "mine\n"


def test_a_setup_script_without_the_executable_bit_is_run_and_leaves_no_edit(tmp_path: Path) -> None:
    """The installer must not chmod the checkout it just updated.

    ``[ -x ./setup.sh ] || chmod +x ./setup.sh`` left ``M setup.sh`` behind on a
    Linux checkout, and the person's next update was then refused as a local
    change they never made. A ``setup.sh`` that is not executable is run through
    bash instead, so the tree keeps the modes the clone gave it.
    """
    remote, _seed = _make_remote(tmp_path, commits=5, executable=False)
    checkout = _clone(tmp_path, remote, "install", depth=1)

    result = _run_installer(tmp_path, checkout, remote)

    assert result.returncode == 0, _output(result)
    assert "[stub] setup.sh reached" in result.stdout
    assert _status(checkout) == ""


def test_the_installer_is_valid_bash() -> None:
    """A syntax error would only appear on the machine that cannot install otherwise."""
    completed = subprocess.run(
        [BASH or "bash", "-n", INSTALL_SH.as_posix()],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
