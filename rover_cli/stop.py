"""``rover stop`` — stop the room this checkout started, and nothing else.

The launcher detaches a gateway and returns to a prompt, so ``Ctrl+C`` stops
nothing; the trial's first quit had to match every Rover process on the
machine, which took Rishi's room on 8000 down for a minute. This command is the
scoped answer. It reads the record each gateway writes for itself (pid, port,
install id, checkout root), proves the process still belongs to this checkout,
and kills that tree. A room that answers on the configured port but belongs to
another install is refused in one sentence, never killed.

Exit status is part of the contract: 0 when at least one process of this
checkout was stopped (the room, its supervisor, or the floating character), 1
when nothing was. That is what lets a restart test prove a restart.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from core.config import config

ROOT = Path(__file__).resolve().parents[1]

#: How long a killed process may take to disappear from the kernel, and a port
#: to stop accepting. Windows taskkill is usually immediate; a slow disk can
#: hold the socket for a moment after the process is gone.
STOP_TIMEOUT_S = 12.0
PORT_TIMEOUT_S = 10.0


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(os.path.realpath(str(path))))


#: The script names this product has been launched by. A room started before a
#: rename upgrade is still this checkout's room: the path is the same folder and
#: only the argument's spelling changed, so ``rover stop`` must recognise the
#: launchers it shipped before (``rover.py``) and before that (``rover.py``).
LAUNCHER_SCRIPTS = ("rover.py", "rover.py", "rover.py")


def _belongs(pid: int | None, root: Path = ROOT) -> tuple[bool, dict | None]:
    """Is ``pid`` a process this checkout started? The command line proves it.

    ``rover.py`` is passed by absolute path to every launch this product makes
    (the launcher, the presence shell, the logon keeper), so the script argument
    is the one fact a copied checkout cannot share. The working directory is a
    second proof for ``python -m gateway.gateway``, which carries no script.
    """
    from gateway import ports

    if not pid or not ports.pid_alive(int(pid)):
        return False, None
    info = ports.process_info(int(pid))
    if not info:
        return False, None
    scripts = {_norm(root / name) for name in LAUNCHER_SCRIPTS}
    for arg in info.get("cmdline") or []:
        try:
            if _norm(arg) in scripts:
                return True, info
        except (OSError, ValueError):
            continue
    cwd = info.get("cwd")
    if cwd and _norm(cwd) == _norm(root):
        return True, info
    return False, info


def _looks_like_gateway(info: dict | None) -> bool:
    """The command line says this is a Rover gateway, not just a process here.

    A record names a gateway, but a pid can be recycled; a port can be held by
    something else launched from the same folder. Both launch shapes this
    product uses carry ``gateway`` in argv: ``rover.py gateway start`` and
    ``python -m gateway.gateway``. Anything else is refused rather than killed.
    """
    argv = [str(part).lower() for part in (info or {}).get("cmdline") or []]
    return any("gateway" in part for part in argv)


def _process_label(info: dict | None, pid: int | None = None) -> str:
    """The shortest true description of a process, for a refusal sentence."""
    if info:
        for arg in info.get("cmdline") or []:
            if str(arg).endswith(LAUNCHER_SCRIPTS):
                return str(Path(arg).resolve().parent)
        cwd = info.get("cwd")
        if cwd:
            return str(cwd)
    return f"pid {pid}" if pid else "a process this account cannot name"


def _kill_tree(pid: int) -> bool:
    """Stop one process and everything it started; True when the pid is gone."""
    from gateway import ports

    if not ports.pid_alive(pid):
        return True
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True,
                timeout=20,
                check=False,
            )
        else:
            try:
                os.killpg(os.getpgid(int(pid)), signal.SIGTERM)
            except (OSError, ProcessLookupError):
                os.kill(int(pid), signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        return False
    deadline = time.monotonic() + STOP_TIMEOUT_S
    while time.monotonic() < deadline:
        if not ports.pid_alive(pid):
            return True
        time.sleep(0.15)
    return not ports.pid_alive(pid)


def _keeper_for(port: int, root: Path = ROOT) -> int | None:
    """The logon supervisor watching ``port`` for this checkout, if it is up.

    A supervisor restarts the gateway the moment it exits, so stopping only the
    child would make ``rover stop`` look broken for anyone whose room starts at
    logon. The keeper's own command line names this checkout and the port; both
    must match, which is why a keeper serving another install or another port is
    never touched.
    """
    try:
        import psutil
    except ImportError:
        return None
    for proc in psutil.process_iter(["pid", "cmdline"]):
        argv = [str(part) for part in (proc.info.get("cmdline") or [])]
        if "gateway" not in argv or "service" not in argv:
            continue
        keeper_port = None
        if "--port" in argv:
            try:
                keeper_port = int(argv[argv.index("--port") + 1])
            except (IndexError, ValueError):
                keeper_port = None
        keeper_port = int(keeper_port or config.gateway_port)
        if keeper_port != int(port):
            continue
        belongs, _info = _belongs(int(proc.info["pid"]), root)
        if belongs:
            return int(proc.info["pid"])
    return None


def _wait_port_closed(port: int) -> bool:
    """True when nothing is accepting on ``port`` any more."""
    from gateway import ports

    deadline = time.monotonic() + PORT_TIMEOUT_S
    while time.monotonic() < deadline:
        if not ports.port_in_use(port):
            return True
        time.sleep(0.2)
    return not ports.port_in_use(port)


def _record_is_ours(record: dict, root: Path = ROOT) -> tuple[bool, dict | None, str]:
    """Validate one record against the kernel and this checkout.

    A record is a claim, not proof: the pid can be recycled, the file can be
    copied, and a taskkill leaves it behind. The kernel and the command line
    decide; the record only says where to look.
    """
    from gateway import ports

    pid = int(record.get("pid") or 0)
    port = int(record.get("port") or 0)
    if not ports.pid_alive(pid):
        return False, None, "gone"
    belongs, info = _belongs(pid, root)
    if not belongs:
        return False, info, f"pid {pid} on port {port} belongs to another checkout ({_process_label(info, pid)})"
    if not _looks_like_gateway(info):
        return False, info, f"pid {pid} on port {port} is not a gateway ({_process_label(info, pid)})"
    health = ports.live_gateway(port)
    if health is not None and health.get("install") != ports.install_id(root):
        return False, info, f"the room on port {port} belongs to another install"
    return True, info, ""


def stop_room(port: int | None = None) -> int:
    """Stop this checkout's room; return the process exit status."""
    from gateway import ports

    lines: list[str] = []
    stopped: list[tuple[str, int, int | None]] = []
    refused: list[str] = []
    stopped_pids: set[int] = set()
    target_ports: set[int] = set()

    records = [record for record in ports.instances() if port is None or int(record.get("port") or 0) == int(port)]
    # A stale record is not a refusal: it is a process that stopped without
    # being able to clean up (Windows taskkill, a power loss). Forget it when it
    # is this checkout's own, and leave another install's record alone.
    for record in records:
        rport = int(record.get("port") or 0)
        if not record.get("alive"):
            try:
                if record.get("install") == ports.install_id(ROOT):
                    ports.clear_instance(rport, ROOT, pid=int(record.get("pid") or 0))
            except (OSError, ValueError):
                pass

    for record in records:
        if not record.get("alive"):
            continue
        rport = int(record.get("port") or 0)
        ours, info, why = _record_is_ours(record, ROOT)
        if not ours:
            if why != "gone":
                refused.append(why)
            continue
        target_ports.add(rport)
        keeper = _keeper_for(rport)
        if keeper and _kill_tree(keeper):
            stopped.append(("supervisor", keeper, rport))
            stopped_pids.add(keeper)
        pid = int(record["pid"])
        if pid not in stopped_pids:
            if _kill_tree(pid):
                stopped.append(("room", pid, rport))
                stopped_pids.add(pid)
                ports.clear_instance(rport, ROOT, pid=pid)
            else:
                refused.append(f"pid {pid} on port {rport} did not stop")

    # No record (an older build, a copied data directory, or a room started
    # before this command existed): the port itself is the only lead. The
    # health answer still has to name this checkout before anything is killed.
    probe_ports: list[int] = []
    if port is not None:
        probe_ports.append(int(port))
    elif not target_ports and not refused:
        probe_ports.append(int(config.gateway_port))
    for probe in probe_ports:
        if probe in target_ports:
            continue
        health = ports.live_gateway(probe)
        listener = ports.listener_pid(probe)
        pid = (health or {}).get("pid") or listener
        if pid is None:
            if ports.port_in_use(probe):
                refused.append(f"port {probe} is held by a process this account cannot name")
            continue
        pid = int(pid)
        if health is not None and health.get("install") != ports.install_id(ROOT):
            refused.append(f"the room on port {probe} belongs to another install")
            continue
        ours, info = _belongs(pid, ROOT)
        if not ours:
            refused.append(f"pid {pid} on port {probe} belongs to another checkout ({_process_label(info, pid)})")
            continue
        if health is None and not _looks_like_gateway(info):
            refused.append(f"port {probe} is held by {_process_label(info, pid)}, not a gateway this checkout started")
            continue
        target_ports.add(probe)
        keeper = _keeper_for(probe)
        if keeper and _kill_tree(keeper):
            stopped.append(("supervisor", keeper, probe))
            stopped_pids.add(keeper)
        if pid not in stopped_pids:
            if _kill_tree(pid):
                stopped.append(("room", pid, probe))
                stopped_pids.add(pid)
                try:
                    ports.clear_instance(probe, ROOT, pid=pid)
                except (OSError, ValueError):
                    pass
            else:
                refused.append(f"pid {pid} on port {probe} did not stop")

    # The floating character is a window this checkout started, recorded in its
    # own data directory. Closing it is part of stopping the room a person sees,
    # but a command pointed at a foreign room must not quietly succeed by closing
    # a window instead.
    if not refused:
        try:
            from presence_app import shell

            shell_result = shell.stop_shell()
            if shell_result.get("stopped"):
                stopped.append(("floating character", int(shell_result["pid"]), None))
                stopped_pids.add(int(shell_result["pid"]))
            # A gateway the presence command started carries its own pid file; the
            # record above usually catches it, but this is the fallback for a room
            # started by an older build. The pid is checked against this checkout
            # first: a copied data directory is not a licence to kill its pointer.
            gpid = shell.read_pid(shell.GATEWAY_PID_FILE)
            if gpid and _belongs(int(gpid), ROOT)[0]:
                presence_gateway = shell.stop_gateway()
                if presence_gateway.get("stopped"):
                    gpid = int(presence_gateway["pid"])
                    if gpid not in stopped_pids:
                        stopped.append(("room", gpid, None))
                        stopped_pids.add(gpid)
        except Exception:  # noqa: BLE001 - presence is optional; its absence is not a failure
            pass

    for kind, pid, pid_port in stopped:
        where = f" on 127.0.0.1:{pid_port}" if pid_port else ""
        lines.append(f"Stopped the {kind} this checkout started: pid {pid}{where}.")
    for why in refused:
        lines.append(f"Nothing was stopped: {why}.")
    open_ports = sorted(port for port in target_ports if ports.port_in_use(port))
    if open_ports:
        lines.append("The port is still answering after the stop: " + ", ".join(str(p) for p in open_ports) + ".")
        stopped = [entry for entry in stopped if entry[2] not in open_ports]
    if not stopped:
        if not refused:
            lines.append("Nothing was stopped: this checkout has no running room.")
        print("\n".join(lines))
        return 1
    print("\n".join(lines))
    return 0


__all__ = ["ROOT", "stop_room"]
