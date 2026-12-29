"""The product is called Rover now: both older names keep working, the new one is the product.

Three contracts, each with a way for it to fail that a person would feel:

* a setting exported as ``rover_*`` or ``rover_*`` still takes effect,
  ``ROVER_*`` wins over both and ``rover_*`` over ``rover_*``, and the person is
  told once - in one line - which old name is in use;
* the home moved to ``~/.rover`` and the first start copies ``~/.rover`` into it
  (``~/.rover`` when there is no ``~/.rover``) instead of asking anyone to move
  data; the old folder is never moved, never deleted, and a home that already
  holds data is never written over;
* the ``rover`` and ``rover`` commands still run, forwarding to ``rover`` and
  saying so in one line on stderr, so a script parsing stdout is unaffected.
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
    base = {k: v for k, v in os.environ.items() if not k.startswith(("ROVER_", "rover_", "rover_"))}
    base.update(
        {
            "ROVER_HOME": str(home),
            "ROVER_DATA_DIR": str(home / "data"),
            "ROVER_NO_DOTENV": "1",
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


def test_a_rover_name_is_copied_to_the_new_one_and_reported():
    env = {"rover_MODEL": "mock/mock"}
    mapped = env_alias.install_env_aliases(env)

    assert mapped == ["rover_MODEL"]
    assert env["ROVER_MODEL"] == "mock/mock"
    assert env_alias.legacy_names() == ["rover_MODEL"]
    assert "rover_MODEL" in env_alias.legacy_notice()


def test_a_rover_name_is_copied_to_the_new_one_too():
    env = {"rover_MODEL": "mock/mock"}
    mapped = env_alias.install_env_aliases(env)

    assert mapped == ["rover_MODEL"]
    assert env["ROVER_MODEL"] == "mock/mock"
    assert "rover_MODEL" in env_alias.legacy_notice()


def test_the_newest_name_in_effect_wins():
    """ROVER_ beats rover_ beats rover_, and the notice names only what was read."""
    env = {"rover_MODEL": "oldest", "rover_MODEL": "newer", "ROVER_MODEL": "newest"}
    assert env_alias.install_env_aliases(env) == []
    assert env["ROVER_MODEL"] == "newest"
    assert env_alias.legacy_notice() == ""

    env = {"rover_MODEL": "oldest", "rover_MODEL": "newer"}
    assert env_alias.install_env_aliases(env) == ["rover_MODEL"]
    assert env["ROVER_MODEL"] == "newer"
    assert "rover_MODEL" in env_alias.legacy_notice()


def test_the_warning_is_one_line_and_is_printed_once():
    env = {"rover_MODEL": "mock/mock", "rover_POOLED_API_KEY": "k"}
    env_alias.install_env_aliases(env)

    notice = env_alias.legacy_notice()
    assert "\n" not in notice
    assert "rover_MODEL" in notice and "rover_POOLED_API_KEY" in notice

    first, second = [], []
    assert env_alias.print_legacy_notice(type("S", (), {"write": lambda self, s: first.append(s)})()) is True
    assert env_alias.print_legacy_notice(type("S", (), {"write": lambda self, s: second.append(s)})()) is False
    assert len(first) == 1 and second == []


def test_a_legacy_pooled_key_is_used_untouched(monkeypatch):
    """His KeyPool is configured with rover_POOLED_API_KEY and must not need re-issuing."""
    from core import key_sources

    monkeypatch.delenv("ROVER_POOLED_API_KEY", raising=False)
    monkeypatch.delenv("rover_POOLED_API_KEY", raising=False)
    monkeypatch.setenv("rover_POOLED_API_KEY", "pooled-key-value")
    env_alias.install_env_aliases()

    assert os.environ["ROVER_POOLED_API_KEY"] == "pooled-key-value"
    assert ("pooled-key-value", "your environment") in key_sources.sources("pooled")
    assert "rover_POOLED_API_KEY" in env_alias.legacy_names()


def test_the_configured_home_is_the_new_folder(monkeypatch):
    from core.config import Config

    for name in ("ROVER_HOME", "rover_HOME", "rover_HOME"):
        monkeypatch.delenv(name, raising=False)
    assert str(Config().workspace_dir).endswith(".rover")


# -- home migration -----------------------------------------------------


def _legacy_home(parent: Path, name: str = "old-home", who: str = "rover") -> Path:
    old = parent / name
    (old / "memory").mkdir(parents=True)
    (old / "memory" / "facts.json").write_text('{"fact": "the sky is blue"}', encoding="utf-8")
    (old / "onboarding.json").write_text(f'{{"done": true, "who": "{who}"}}', encoding="utf-8")
    return old


def test_the_first_start_copies_the_rover_home_and_leaves_it_alone(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))

    line = home_migration.migrate_legacy_home()

    assert line and str(old) in line and str(new) in line
    assert "\n" not in line
    assert (new / "memory" / "facts.json").read_text(encoding="utf-8") == '{"fact": "the sky is blue"}'
    assert (old / "memory" / "facts.json").exists(), "the old folder was moved or emptied"
    assert (old / "onboarding.json").exists()


def test_the_rover_home_is_preferred_over_the_rover_one(tmp_path, monkeypatch):
    newer = _legacy_home(tmp_path, "rover-home", who="rover")
    older = _legacy_home(tmp_path, "rover-home", who="rover")
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(newer))
    monkeypatch.setenv("rover_HOME", str(older))
    monkeypatch.setenv("ROVER_HOME", str(new))

    line = home_migration.migrate_legacy_home()

    assert line and str(newer) in line and str(older) not in line
    assert (new / "onboarding.json").read_text(encoding="utf-8") == '{"done": true, "who": "rover"}'
    assert (older / "onboarding.json").exists()


def test_with_no_rover_home_the_rover_one_is_copied(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path, "rover-home", who="rover")
    new = tmp_path / "new-home"
    monkeypatch.delenv("rover_HOME", raising=False)
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))

    line = home_migration.migrate_legacy_home()

    assert line and str(old) in line
    assert (new / "onboarding.json").exists()
    assert (old / "onboarding.json").exists()


def test_a_home_that_already_has_data_is_never_overwritten(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "new-home"
    new.mkdir()
    (new / "onboarding.json").write_text('{"done": false, "who": "rover"}', encoding="utf-8")
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))

    line = home_migration.migrate_legacy_home()
    assert line and "Nothing was copied" in line, line
    assert str(old) in line and str(new) in line
    assert (new / "onboarding.json").read_text(encoding="utf-8") == '{"done": false, "who": "rover"}'
    assert not (new / "memory" / "facts.json").exists()


def test_migration_is_done_once_per_process(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))

    line = home_migration.migrate_legacy_home()
    assert line
    (new / "memory" / "facts.json").unlink()
    assert home_migration.migrate_legacy_home() == line, "a second call copied again"
    assert not (new / "memory" / "facts.json").exists()


def test_an_alternate_home_is_not_handed_the_real_folder(tmp_path, monkeypatch):
    old = _legacy_home(tmp_path)
    new = tmp_path / "scratch"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))
    monkeypatch.setattr(home_migration, "_may_migrate", lambda: False)

    line = home_migration.migrate_legacy_home()
    assert line and "alternate home" in line, line
    assert not new.exists()


def test_an_empty_old_home_migrates_nothing(tmp_path, monkeypatch):
    old = tmp_path / "old-home"
    old.mkdir()
    new = tmp_path / "new-home"
    monkeypatch.setenv("rover_HOME", str(old))
    monkeypatch.setenv("ROVER_HOME", str(new))

    line = home_migration.migrate_legacy_home()
    assert line and "empty" in line, line
    assert not new.exists()


# -- the command name ---------------------------------------------------


def test_the_new_command_prints_its_own_name(tmp_path):
    proc = run_cli("rover.py", "--help", home=tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert "usage: rover" in proc.stdout
    assert "rover" not in proc.stderr.lower()


@pytest.mark.parametrize("script", ["rover.py", "rover.py"])
def test_an_old_command_forwards_and_says_the_name_changed_once(script, tmp_path):
    proc = run_cli(script, "--help", home=tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert "usage: rover" in proc.stdout, "the shim did not reach the rover parser"
    assert sum("name changed" in line for line in proc.stderr.splitlines()) == 1
    assert script.split(".")[0] in proc.stderr, "the notice does not say which old name it is"


# -- the Android companion carries the same name -------------------------


def test_the_android_companion_is_packaged_as_rover():
    """A phone app still called Hermus would show the old name in Settings and its
    notification, and two apps with different ids cannot share one bridge."""
    android = ROOT / "android_companion"
    files = [
        p
        for p in android.rglob("*")
        if p.is_file() and p.suffix in {".kt", ".gradle", ".xml", ".properties", ".md"}
    ]
    assert files, "android_companion has no source files"
    stale = [
        f"{p.relative_to(ROOT)}"
        for p in files
        if any(old in p.read_text(encoding="utf-8").lower() for old in ("rover", "rover"))
    ]
    assert not stale, f"old product name left in the Android companion: {stale}"

    gradle = (android / "app" / "build.gradle").read_text(encoding="utf-8")
    assert "namespace 'com.rover.companion'" in gradle
    assert 'applicationId "com.rover.companion"' in gradle

    # The Kotlin package tree, the manifest and every import agree on the id.
    package_dir = android / "app" / "src" / "main" / "java" / "com" / "rover" / "companion"
    assert package_dir.is_dir(), "Kotlin sources are not under com/rover/companion"
    manifest = (android / "app" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert "com.rover.companion.BRIDGE" in manifest
    assert "RoverAccessibilityService" in manifest and "RoverBridgeService" in manifest
    for kt in package_dir.rglob("*.kt"):
        assert "package com.rover.companion" in kt.read_text(encoding="utf-8"), kt.name


def test_the_license_names_rover():
    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Rover contributors" in license_text
    assert "rover" not in license_text.lower()
