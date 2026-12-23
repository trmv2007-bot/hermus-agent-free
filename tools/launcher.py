"""Rover launcher — the no-terminal way in.

Double-click ``Rover.cmd`` (or the desktop shortcut it makes) and this opens:

* if the room is already answering, the browser goes straight to it;
* if it is not, the gateway service starts (detached, supervised by the
  keeper) and the browser opens once ``/healthz`` answers.

``--stop`` stops the gateway this install started (read from its own
instance record, never by matching processes by name — that once let one
install take another's room down). ``--status`` prints one line. Anything
else is forwarded to ``rover.py`` untouched.

Stdlib only, no network beyond loopback health checks.
"""

from __future__ import annotations

import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8000


def _gateway_status() -> tuple[bool, str]:
    sys.path.insert(0, str(ROOT))
    from gateway.ports import gateway_status

    return gateway_status(PORT)


def _start() -> None:
    python = ROOT / ".venv" / "Scripts" / "python.exe"
    exe = str(python if python.exists() else sys.executable)
    subprocess.Popen(
        [exe, str(ROOT / "rover.py"), "gateway", "service", "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )


def _stop() -> int:
    sys.path.insert(0, str(ROOT))
    from gateway.ports import instances

    mine = [r for r in instances() if r.get("alive") and str(r.get("root", "")).lower() == str(ROOT).lower()]
    if not mine:
        print("Rover is not running (no live gateway record for this install).")
        return 0
    for record in mine:
        pid = record.get("pid")
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        print(f"Rover gateway stopped (pid {pid}).")
    return 0


def _open_room() -> None:
    for _ in range(60):
        running, _line = _gateway_status()
        if running:
            webbrowser.open(f"http://127.0.0.1:{PORT}/")
            return
        time.sleep(1)
    webbrowser.open(f"http://127.0.0.1:{PORT}/")
    print("The gateway is taking a while to answer; the room may need a refresh.")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--status":
        running, line = _gateway_status()
        # ASCII only: a cp1252 console must never crash on the status line.
        print(f"{'RUNNING' if running else 'STOPPED'} - {line}")
        return 0 if running else 1
    if argv and argv[0] == "--stop":
        return _stop()
    if argv and argv[0] == "--tray":
        from tools.tray import main as tray_main

        return tray_main()
    if argv:
        # Anything unrecognised belongs to the CLI; hand it straight over.
        proc = subprocess.run([sys.executable, str(ROOT / "rover.py"), *argv], cwd=str(ROOT))
        return proc.returncode
    running, _line = _gateway_status()
    if not running:
        _start()
    _open_room()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
