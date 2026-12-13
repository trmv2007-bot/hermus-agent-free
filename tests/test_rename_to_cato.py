"""The product is called Cato now: old names keep working, new ones are the product.

Three contracts, each with a way for it to fail that a person would feel:

* a setting exported as ``HERMUS_*`` still takes effect, ``CATO_*`` wins when
  both are set, and the person is told once - in one line - that an old name
  is in use;
* the home moved to ``~/.cato`` and the first start copies ``~/.hermus`` into it
  instead of asking anyone to move data; the old folder is never moved, never
  deleted, and a home that already holds data is never written over;
* the ``hermus`` command still runs, forwarding to ``cato`` and saying so in one
  line on stderr, so a script parsing stdout is unaffected.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from core import env_alias, home_migration

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _fresh_alias_state():
    env_alias.reset_for_tests()
    home_migration.reset_for_tests()
    yield
    env_alias.reset_for_tests()
    home_migration.reset_for_tests()


def run_cli(script: str, *args: str, home: Path, env: dict[str, str] | None = None):
    """Run one of the checkout's launchers against a temp home, as a person would."""
    base = {k: v for k, v in os.environ.items() if not k.startswith(("CATO_", "HERMUS_"))}
    base.update(
        {
            "CATO_HOME": str(home),
            "CATO_DATA_DIR": str(home / "data"),
            "CATO_NO_DOTENV": "1",
            "PYTHONPATH": str(ROOT),
        }
    )
    base.update(env or {})
    return subprocess.run(
        [sys.executable, str(ROOT / script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=base,
        timeout=120,
        cwd=str(ROOT),
    )


# -- environment --------------------------------------------------------


def test_a_legacy_name_is_copied_to_the_new_one_and_reported():
    env = {"HERMUS_MODEL": "mock/mock"}
    mapped = env_alias.install_env_aliases(env)

    assert mapped == ["HERMUS_MODEL"]
    assert env["CATO_MODEL"] == "mock/mock"
    assert env_alias.legacy_names() == ["HERMUS_MODEL"]
    assert "HERMUS_MODEL" in env_alias.legacy_notice()


def test_the_new_name_wins_when_both_are_set():
    env = {"HERMUS_MODEL": "old", "CATO_MODEL": "new"}

    assert env_alias.install_env_aliases(env) == []
    assert env["CATO_MODEL"] == "new"
    assert env_alias.legacy_notice() == ""


def test_the_warning_is_one_line_and_is_printed_once():
    env = {"HERMUS_MODEL": "mock/mock", "HERMUS_POOLED_API_KEY": "k"}
    env_alias.install_env_aliases(env)

    notice = env_alias.legacy_notice()
    assert "\n" not in notice
    assert "HERMUS_MODEL" in notice and "HERMUS_POOLED_API_KEY" in notice

    first, second = [], []
    assert env_alias.print_legacy_notice(type("S", (), {"write": lambda self, s: first.append(s)})()) is True
    assert env_alias.print_legacy_notice(type("S", (), {"write": lambda self, s: second.append(s)})()) is False
    assert len(first) == 1 and second == []


def test_a_legacy_pooled_key_is_used_untouched(monkeypatch):
    """His KeyPool is configured with HERMUS_POOLED_API_KEY and must not need re-issuing."""
    from core import key_sources

    monkeypatch.delenv("CATO_POOLED_API_KEY", raising=False)
    monkeypatch.setenv("HERMUS_POOLED_API_KEY", "pooled-key-value")
    env_alias.install_env_aliases()

    assert os.environ["CATO_POOLED_API_KEY"] == "pooled-key-value"
    assert ("pooled-key-value", "your environment") in key_sources.sources("pooled")
    assert "HERMUS_POOLED_API_KEY" in env_alias.legacy_names()


def test_the_configured_home_is_the_new_folder(monkeypatch):
    from core.config import Config

    monkeypatch.delenv("CATO_HOME", raising=False)
    assert str(Config().workspace_dir).endswith(".cato")


# -- home migration -----------------------------------------------------


def _legacy_home(tmp_path: Path) -> Path:
    old = tmp_path / "old-home"
    (old / "memory").mkdir(parents=True)
    (old / "memory" / "facts.json").write_text('{"fact": "the sky is blue"}', encoding="utf-8")
    (old / "onboarding.json").write_text('{"done": true}', encoding="utf-8")
    return old


def test_the_first_start_copies_the_old_home_and_leaves_it_alone(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "new-home"
    monkeypatch.setenv("HERMUS_HOME", str(old))
    monkeypatch.setenv("CATO_HOME", str(new))

    line = home_migration.migrate_legacy_home()

    assert line and str(old) in line and str(new) in line
    assert "\n" not in line
    assert (new / "memory" / "facts.json").read_text(encoding="utf-8") == '{"fact": "the sky is blue"}'
    assert (old / "memory" / "facts.json").exists(), "the old folder was moved or emptied"
    assert (old / "onboarding.json").exists()


def test_a_home_that_already_has_data_is_never_overwritten(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "new-home"
    new.mkdir()
    (new / "onboarding.json").write_text('{"done": false, "who": "cato"}', encoding="utf-8")
    monkeypatch.setenv("HERMUS_HOME", str(old))
    monkeypatch.setenv("CATO_HOME", str(new))

    assert home_migration.migrate_legacy_home() is None
    assert (new / "onboarding.json").read_text(encoding="utf-8") == '{"done": false, "who": "cato"}'
    assert not (new / "memory" / "facts.json").exists()


def test_migration_is_done_once_per_process(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "new-home"
    monkeypatch.setenv("HERMUS_HOME", str(old))
    monkeypatch.setenv("CATO_HOME", str(new))

    line = home_migration.migrate_legacy_home()
    assert line
    (new / "memory" / "facts.json").unlink()
    assert home_migration.migrate_legacy_home() == line, "a second call copied again"
    assert not (new / "memory" / "facts.json").exists()


def test_an_alternate_home_is_not_handed_the_real_folder(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "scratch"
    monkeypatch.setenv("HERMUS_HOME", str(old))
    monkeypatch.setenv("CATO_HOME", str(new))
    monkeypatch.setattr(home_migration, "_may_migrate", lambda: False)

    assert home_migration.migrate_legacy_home() is None
    assert not new.exists()


def test_an_empty_old_home_migrates_nothing(tmp_path, monkeypatch):
    old = tmp_path / "old-home"
    old.mkdir()
    new = tmp_path / "new-home"
    monkeypatch.setenv("HERMUS_HOME", str(old))
    monkeypatch.setenv("CATO_HOME", str(new))

    assert home_migration.migrate_legacy_home() is None
    assert not new.exists()


# -- the command name ---------------------------------------------------


def test_the_new_command_prints_its_own_name(tmp_path):
    proc = run_cli("cato.py", "--help", home=tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert "usage: cato" in proc.stdout
    assert "hermus" not in proc.stderr.lower()


def test_the_old_command_forwards_and_says_the_name_changed_once(tmp_path):
    proc = run_cli("hermus.py", "--help", home=tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert "usage: cato" in proc.stdout, "the shim did not reach the cato parser"
    lines = [line for line in proc.stderr.splitlines() if "cato" in line.lower()]
    assert lines, proc.stderr
    assert sum("name changed" in line for line in proc.stderr.splitlines()) == 1
