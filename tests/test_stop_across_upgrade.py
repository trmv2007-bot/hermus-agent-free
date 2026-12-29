"""``rover stop`` after an upgrade: the room it started yesterday is still its room.

A room started by the previous build carries that build's launcher name in its
command line (``rover.py``, then ``rover.py``, now ``rover.py``). The sweep that
renamed the product changed the name the check looked for, so an upgraded
checkout refused to stop the room it had started itself - the exact thing the
command exists to do. These three hold the boundary:

* same install, older build -> stopped;
* same install, current build -> stopped;
* a different install -> refused, and nothing is killed.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

os.environ["ROVER_HOME"] = tempfile.mkdtemp(prefix="rover_stop_upgrade_home_")
os.environ["ROVER_DATA_DIR"] = tempfile.mkdtemp(prefix="rover_stop_upgrade_data_")
os.environ["ROVER_NO_DOTENV"] = "1"

from gateway import ports  # noqa: E402
from rover_cli import stop  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def never_touch_the_real_presence_shell(monkeypatch):
    monkeypatch.setattr("presence_app.shell.stop_shell", lambda: {"ok": True, "stopped": False})
    monkeypatch.setattr("presence_app.shell.stop_gateway", lambda: {"ok": True, "stopped": False})


def _gateway_process(monkeypatch, *, script: Path, port: int = 8124, cwd: str | None = None):
    """A live gateway whose command line names ``script``, as the kernel reports it.

    The working directory is deliberately neutral by default: a room started from
    a shortcut or a logon task runs wherever the person was, so the script name in
    the command line is the only proof there is.
    """
    monkeypatch.setattr(ports, "pid_alive", lambda pid: True)
    monkeypatch.setattr(
        ports,
        "process_info",
        lambda pid: {
            "pid": pid,
            "name": "python.exe",
            "cmdline": [sys.executable, str(script), "gateway", "start", "--port", str(port)],
            "cwd": cwd if cwd is not None else str(Path(tempfile.gettempdir())),
        },
    )


def _record(port: int = 8124, install: str | None = None):
    return {"pid": 4321, "port": port, "install": install or ports.install_id(ROOT), "root": str(ROOT), "alive": True}


def _stop_with(monkeypatch, *, health_install: str):
    monkeypatch.setattr(ports, "instances", lambda: [_record()])
    monkeypatch.setattr(ports, "live_gateway", lambda port: {"status": "ok", "install": health_install})
    monkeypatch.setattr(ports, "listener_pid", lambda port: None)
    monkeypatch.setattr(ports, "port_in_use", lambda port: False)
    monkeypatch.setattr(ports, "clear_instance", lambda *args, **kwargs: None)
    monkeypatch.setattr(stop, "_keeper_for", lambda port: None)
    killed: list[int] = []
    monkeypatch.setattr(stop, "_kill_tree", lambda pid: killed.append(pid) or True)
    return killed


@pytest.mark.parametrize("launcher", ["rover.py", "rover.py", "rover.py"])
def test_a_room_started_by_any_generation_of_this_checkout_is_stopped(monkeypatch, capsys, launcher):
    _gateway_process(monkeypatch, script=ROOT / launcher)
    killed = _stop_with(monkeypatch, health_install=ports.install_id(ROOT))

    assert stop.stop_room() == 0
    assert killed == [4321]
    assert "Stopped the room this checkout started: pid 4321" in capsys.readouterr().out


def test_a_room_belonging_to_another_install_is_refused(monkeypatch, capsys):
    """Same folder, different install id in the health answer: never killed."""
    _gateway_process(monkeypatch, script=ROOT / "rover.py")
    killed = _stop_with(monkeypatch, health_install="0" * 12)

    assert stop.stop_room() == 1
    assert killed == [], "another install's room was killed"
    out = capsys.readouterr().out
    assert "Nothing was stopped" in out
    assert "another install" in out


def test_a_room_started_from_another_checkout_is_refused(monkeypatch, capsys, tmp_path):
    other = tmp_path / "another-install"
    other.mkdir()
    (other / "rover.py").write_text("", encoding="utf-8")
    _gateway_process(monkeypatch, script=other / "rover.py")
    killed = _stop_with(monkeypatch, health_install=ports.install_id(other))

    assert stop.stop_room() == 1
    assert killed == []
    out = capsys.readouterr().out
    assert "another checkout" in out and str(other) in out


def test_a_record_written_by_the_previous_build_is_read_as_this_checkout(monkeypatch):
    """The record names this install and a legacy launcher: proof, not a refusal."""
    _gateway_process(monkeypatch, script=ROOT / "rover.py")
    monkeypatch.setattr(ports, "live_gateway", lambda port: {"status": "ok", "install": ports.install_id(ROOT)})

    ours, info, why = stop._record_is_ours({"pid": 4321, "port": 8124}, ROOT)

    assert ours is True, why
    assert info and str(info["cmdline"][1]).endswith("rover.py")
