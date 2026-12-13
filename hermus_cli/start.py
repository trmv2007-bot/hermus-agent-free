"""``hermus`` on its own: the one command that gets a person into the product.

``bin/hermus`` installs when the runtime is missing, so by the time this runs the
install half is already done. What is left is the other half of the promise: open
a gateway if one is not answering, then put the room in front of them. Nothing
here downloads, asks a question, or changes a setting.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from core.config import config

if TYPE_CHECKING:
    from ._common import CLIContext

ROOT = Path(__file__).resolve().parents[1]

#: How long a cold gateway may take before the CLI stops promising and says so.
READY_TIMEOUT_S = 180.0

#: The companion launch listens on this machine only. `hermus gateway start` keeps
#: binding every interface for the people who want webhooks or a LAN fleet, but a
#: listener nobody asked for is not something the default command should open to the
#: network, and it must not outlive the terminal without that being the safe case.
LOOPBACK = "127.0.0.1"


def room_url(port: int) -> str:
    return f"http://{LOOPBACK}:{port}/"


def room_link(port: int) -> str:
    """The address to open: the root, with the gateway token when one is configured.

    The root always leads to the room, and it keeps its query through the
    redirect, so the token still arrives. The token is percent-encoded:
    a key may hold `+`, `&` or `#`, and the browser's query parser would read those
    as a space, a separator or a fragment and send a value that cannot match.
    """
    token = os.environ.get("HERMUS_GATEWAY_TOKEN") or ""
    return room_url(port) + (f"?token={quote(token, safe='')}" if token else "")


def answering(port: int, timeout: float = 1.5) -> bool:
    """True when something on this port is really a Hermus gateway.

    ``/readyz`` is the same answer the boot line prints, so a stale process or a
    different server on the port is not mistaken for the product.
    """
    try:
        with urllib.request.urlopen(room_url(port) + "readyz", timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _health(port: int, timeout: float = 1.0) -> dict | None:
    """The gateway's own liveness answer on ``port``, or None when nothing there is one."""
    try:
        with urllib.request.urlopen(room_url(port) + "healthz", timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return body if isinstance(body, dict) and body.get("status") == "ok" else None


def my_room(port: int) -> bool:
    """Is the gateway on this port *this* install's room?

    A room of another install answers the same health check, so the answer is
    the install name beside it: opening the wrong install's room on a busy
    default port is the silent race this check exists to stop.
    """
    body = _health(port)
    if not body:
        return False
    from gateway.ports import install_id

    return body.get("install") == install_id(ROOT)


def _holder(port: int) -> str:
    """A short, plain account of what is on a taken port."""
    from gateway import ports

    pid = ports.listener_pid(port)
    return f"pid {pid}" if pid else "another program"


def choose_port(preferred: int, *, explicit: bool) -> tuple[int, str]:
    """The port the room should use, and the one line that explains a change.

    A person who named a port gets that port or a refusal; a person who did not
    gets the next free one, named out loud, instead of a silent race with
    whatever already held 8000. Nothing here can start a second room beside a
    working one without saying so.
    """
    from gateway import ports

    if not ports.port_in_use(preferred):
        return preferred, ""
    holder = _holder(preferred)
    if explicit:
        raise SystemExit(
            f"Port {preferred} is already in use ({holder}). "
            f"Choose another one: hermus --port {preferred + 1} (or stop what holds it)."
        )
    for candidate in range(preferred + 1, preferred + 20):
        if not ports.port_in_use(candidate):
            return candidate, (
                f"Port {preferred} is already in use ({holder}), so the room opened on {candidate}. "
                f"Pin it with: hermus --port {candidate}"
            )
    raise SystemExit(
        f"Ports {preferred}-{preferred + 19} are all in use; nothing was started. Choose a free one: hermus --port <number>"
    )


def spawn_gateway(port: int) -> subprocess.Popen:
    """Start the gateway on its own, so it outlives the terminal that asked."""
    command = [
        sys.executable,
        str(ROOT / "hermus.py"),
        "gateway",
        "start",
        "--port",
        str(port),
        "--host",
        LOOPBACK,
    ]
    kwargs: dict = {"cwd": str(ROOT), "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(command, **kwargs)


#: What waiting for a start ended with. ``FOREIGN`` is the race this launcher
#: exists to lose safely: the port was free when it was chosen and another
#: install took it before our gateway could bind.
READY = "ready"
FOREIGN = "foreign"
EXITED = "exited"
TIMEOUT = "timeout"

#: A port race is retried this many times before the launcher gives up. A
#: machine with two installs and a supervisor can lose one race; it cannot
#: lose five in the same second without something being wrong.
START_ATTEMPTS = 5


def wait_until_ready(
    port: int, timeout: float = READY_TIMEOUT_S, proc: subprocess.Popen | None = None
) -> str:
    """Wait for *this install's* room, and say how the wait ended.

    The old wait accepted any server on the port. During the trial that meant a
    launcher whose own gateway had just failed to bind saw the other install's
    healthy room answering and printed "Hermus is running at 8000" - claiming a
    room it did not own. Only ``/healthz`` naming this checkout's install is
    readiness; any other answer is somebody else's room, never ours.
    """
    deadline = time.monotonic() + timeout
    unidentified_since: float | None = None
    while time.monotonic() < deadline:
        body = _health(port, timeout=2.0)
        if body and body.get("install") == _install_id():
            return READY
        if body:
            # A real health answer naming another install: never ours.
            return FOREIGN
        if answering(port):
            # /readyz answered but /healthz has not yet. During a cold boot the
            # first import can outlast a one-second probe, and treating that as
            # somebody else's room made the launcher start a second gateway
            # beside its own. Give an unidentified answer a boot's grace; if the
            # process we started is already gone, the port is not ours either.
            if proc is not None and proc.poll() is not None:
                from gateway import ports

                return FOREIGN if ports.port_in_use(port) else EXITED
            now = time.monotonic()
            if unidentified_since is None:
                unidentified_since = now
            elif now - unidentified_since > 8.0:
                return FOREIGN
            time.sleep(0.5)
            continue
        unidentified_since = None
        if proc is not None and proc.poll() is not None:
            # Our gateway stopped. If the port is now held, it stopped because
            # somebody took it, which is the retry case, not a broken install.
            from gateway import ports

            return FOREIGN if ports.port_in_use(port) else EXITED
        time.sleep(0.5)
    return TIMEOUT


def _install_id() -> str:
    from gateway.ports import install_id

    return install_id(ROOT)


def _stop_spawned(proc: subprocess.Popen | None) -> None:
    """Stop a gateway this launch started and no longer trusts.

    A port race can leave our own process alive on a port we have decided not
    to claim (most often because a slow cold boot made it look unidentified).
    Leaving it there is a second room from one install, so it is killed before
    the next attempt rather than after the person notices.
    """
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.kill()
    except OSError:
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def run(args, ctx: CLIContext) -> None:
    explicit = getattr(args, "port", None)
    port = int(explicit or os.environ.get("HERMUS_GATEWAY_PORT") or config.gateway_port)

    if my_room(port):
        print(f"Hermus is already running at {room_url(port)}")
    else:
        port, note = choose_port(port, explicit=explicit is not None)
        if note:
            print(note)
        print("Starting Hermus...")
        for _attempt in range(START_ATTEMPTS):
            proc = spawn_gateway(port)
            ended = wait_until_ready(port, proc=proc)
            if ended == READY:
                break
            if ended == TIMEOUT:
                print(
                    f"Hermus did not come up at {room_url(port)}. Run it in a terminal to see why: hermus gateway start --port {port}"
                )
                raise SystemExit(1)
            if ended == EXITED:
                print(
                    f"Hermus did not come up at {room_url(port)}. Run it in a terminal to see why: hermus gateway start --port {port}"
                )
                raise SystemExit(1)
            # FOREIGN: the port was taken between choosing it and binding it.
            # A named port gets one sentence and a refusal; an unnamed one gets
            # the next free port, named out loud, never the other install's room.
            # Whatever we spawned here must not become a second room beside the
            # one we are about to start.
            _stop_spawned(proc)
            if explicit is not None:
                raise SystemExit(
                    f"Port {port} is already in use ({_holder(port)}). "
                    f"Choose another one: hermus --port {port + 1} (or stop what holds it)."
                )
            port, note = choose_port(port, explicit=False)
            if note:
                print(note)
        else:
            raise SystemExit(
                f"Ports {port}-{port + START_ATTEMPTS - 1} kept being taken; nothing was started. "
                "Choose a free one: hermus --port <number>"
            )
        print(f"Hermus is running at {room_url(port)}")

    url = room_url(port)
    link = room_link(port)
    print(f"The room is open in your browser, listening on {LOOPBACK} only.")
    print("To stop it later: hermus stop")
    print("Close this window whenever you like; Hermus keeps running.")
    if os.environ.get("HERMUS_NO_BROWSER", "") in ("1", "true", "True", "yes"):
        print(f"Open {link} yourself.")
    else:
        try:
            webbrowser.open(link)
        except Exception:  # noqa: BLE001 - a headless machine has no browser to open
            print(f"Open {link} yourself.")
