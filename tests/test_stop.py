"""``hermus stop``: exactly this checkout's room, or a polite refusal.

The trial's quit had to match every Hermus process on the machine; it stopped
Rishi's room on 8000 for a minute. These tests hold the replacement: a record
is a lead, the kernel and the command line are the proof, and a room that
belongs to another checkout is never killed.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

os.environ["HERMUS_HOME"] = tempfile.mkdtemp(prefix="hermus_stop_home_")
os.environ["HERMUS_DATA_DIR"] = tempfile.mkdtemp(prefix="hermus_stop_data_")
os.environ["HERMUS_NO_DOTENV"] = "1"

from gateway import ports  # noqa: E402
from hermus_cli import stop  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def never_touch_the_real_presence_shell(monkeypatch):
    """Presence is optional; a unit test must never close the person's window."""
    monkeypatch.setattr("presence_app.shell.stop_shell", lambda: {"ok": True, "stopped": False})
    monkeypatch.setattr("presence_app.shell.stop_gateway", lambda: {"ok": True, "stopped": False})


def _record(pid=4242, port=8123, install=None, alive=True):
    return {
        "pid": pid,
        "port": port,
        "install": install or ports.install_id(ROOT),
        "root": str(ROOT),
        "alive": alive,
    }


def _nothing_else(monkeypatch):
    monkeypatch.setattr(ports, "live_gateway", lambda port: None)
    monkeypatch.setattr(ports, "listener_pid", lambda port: None)
    monkeypatch.setattr(ports, "port_in_use", lambda port: False)
    monkeypatch.setattr(ports, "clear_instance", lambda *args, **kwargs: None)


def test_it_stops_the_room_recorded_for_this_checkout(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [_record()])
    monkeypatch.setattr(stop, "_record_is_ours", lambda record, root: (True, {"cmdline": [str(ROOT / "hermus.py")]}, ""))
    monkeypatch.setattr(stop, "_keeper_for", lambda port: None)
    killed = []
    monkeypatch.setattr(stop, "_kill_tree", lambda pid: killed.append(pid) or True)
    _nothing_else(monkeypatch)

    assert stop.stop_room() == 0
    assert killed == [4242]
    assert "Stopped the room this checkout started: pid 4242 on 127.0.0.1:8123." in capsys.readouterr().out


def test_it_stops_the_supervisor_before_the_room_it_would_restart(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [_record()])
    monkeypatch.setattr(stop, "_record_is_ours", lambda record, root: (True, {"cmdline": [str(ROOT / "hermus.py")]}, ""))
    monkeypatch.setattr(stop, "_keeper_for", lambda port: 5555)
    killed = []
    monkeypatch.setattr(stop, "_kill_tree", lambda pid: killed.append(pid) or True)
    _nothing_else(monkeypatch)

    assert stop.stop_room() == 0
    assert killed == [5555, 4242]
    out = capsys.readouterr().out
    assert "Stopped the supervisor this checkout started: pid 5555 on 127.0.0.1:8123." in out
    assert "Stopped the room this checkout started: pid 4242 on 127.0.0.1:8123." in out


def test_a_foreign_room_on_the_named_port_is_refused_not_killed(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [])
    monkeypatch.setattr(ports, "live_gateway", lambda port: {"status": "ok", "pid": 9999, "install": "000000000000"})
    monkeypatch.setattr(ports, "listener_pid", lambda port: 9999)
    monkeypatch.setattr(ports, "port_in_use", lambda port: True)
    killed = []
    monkeypatch.setattr(stop, "_kill_tree", lambda pid: killed.append(pid) or True)

    assert stop.stop_room(port=8123) == 1
    assert killed == []
    assert "Nothing was stopped: the room on port 8123 belongs to another install." in capsys.readouterr().out


def test_a_record_whose_process_belongs_to_another_checkout_is_refused(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [_record()])
    monkeypatch.setattr(
        stop,
        "_record_is_ours",
        lambda record, root: (
            False,
            {"cmdline": [r"C:\Other\hermus.py"]},
            r"pid 4242 on port 8123 belongs to another checkout (C:\Other)",
        ),
    )
    killed = []
    monkeypatch.setattr(stop, "_kill_tree", lambda pid: killed.append(pid) or True)
    _nothing_else(monkeypatch)

    assert stop.stop_room() == 1
    assert killed == []
    assert r"Nothing was stopped: pid 4242 on port 8123 belongs to another checkout (C:\Other)." in capsys.readouterr().out


def test_nothing_running_is_a_nonzero_exit(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [])
    _nothing_else(monkeypatch)

    assert stop.stop_room() == 1
    assert "Nothing was stopped: this checkout has no running room." in capsys.readouterr().out


def test_a_stale_record_is_forgotten_and_still_stops_nothing(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [_record(alive=False)])
    _nothing_else(monkeypatch)
    forgotten = []
    monkeypatch.setattr(ports, "clear_instance", lambda port, root, pid=None: forgotten.append((port, pid)))

    assert stop.stop_room() == 1
    assert forgotten == [(8123, 4242)]
    assert "no running room" in capsys.readouterr().out


def test_stopping_only_the_floating_character_is_a_success(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [])
    _nothing_else(monkeypatch)
    monkeypatch.setattr("presence_app.shell.stop_shell", lambda: {"ok": True, "stopped": True, "pid": 777})

    assert stop.stop_room() == 0
    assert "Stopped the floating character this checkout started: pid 777." in capsys.readouterr().out


def test_a_room_without_a_record_is_stopped_only_when_its_health_names_this_install(monkeypatch, capsys):
    monkeypatch.setattr(ports, "instances", lambda: [])
    monkeypatch.setattr(
        ports, "live_gateway", lambda port: {"status": "ok", "pid": 321, "install": ports.install_id(ROOT)}
    )
    monkeypatch.setattr(ports, "listener_pid", lambda port: 321)
    monkeypatch.setattr(ports, "port_in_use", lambda port: False)
    monkeypatch.setattr(ports, "clear_instance", lambda *args, **kwargs: None)
    monkeypatch.setattr(stop, "_belongs", lambda pid, root=ROOT: (True, {"cmdline": [str(ROOT / "hermus.py")]}))
    monkeypatch.setattr(stop, "_keeper_for", lambda port: None)
    killed = []
    monkeypatch.setattr(stop, "_kill_tree", lambda pid: killed.append(pid) or True)

    assert stop.stop_room(port=8123) == 0
    assert killed == [321]
    assert "Stopped the room this checkout started: pid 321 on 127.0.0.1:8123." in capsys.readouterr().out
