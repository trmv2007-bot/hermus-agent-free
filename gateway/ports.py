"""Who holds the gateway's port, and whether this start may take it.

When the port was already bound, ``rover gateway start`` used to get as far as
uvicorn, fail to bind, and exit with its threads still alive and no listener — so a
launcher clicked twice, or a second start for a test, left a process nobody could
see or account for. The port is now tested before anything is imported or bound, so
a collision is one printed line and a non-zero exit.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import socket
import urllib.error
import urllib.request

#: How long a health probe waits for the gateway to answer before trying elsewhere.
PROBE_TIMEOUT_S = 1.0

#: How long a connect probe waits. A local answer or refusal is immediate.
CONNECT_TIMEOUT_S = 0.2

#: The address a start binds when nothing names one, as `gateway start` resolves it.
#: Loopback: a listener nobody asked to expose must not be reachable from the network.
DEFAULT_HOST = "127.0.0.1"

#: The wildcard address, kept named for callers that mean "every interface" on purpose.
#: Binding it (or any other non-loopback address) needs ROVER_GATEWAY_TOKEN.
ANY_INTERFACE = "0.0.0.0"

#: "Someone already holds this port": POSIX EADDRINUSE and WIN32's WSAEADDRINUSE.
ADDRESS_IN_USE = {errno.EADDRINUSE, 10048}

#: "This account may not listen here": POSIX EACCES and EPERM.
PERMISSION_DENIED = {errno.EACCES, errno.EPERM}

#: Windows' WSAEACCES, which it also uses for a port inside an excluded range
#: (Hyper-V, WSL2 and Docker reserve blocks via winnat). Changing account rights
#: never clears that, so it gets its own sentence and its own advice.
RESERVED_PORT = {10013}

#: The addresses a probe asks, in order: this machine, whichever interface it bound.
LOOPBACK = ("127.0.0.1", "::1")


def _accepts(port: int) -> bool:
    """True when something on this machine is accepting connections on ``port``.

    Loopback and every interface address, so a listener bound only to a LAN address
    is found here rather than only in the OS table — psutil refuses that table to a
    normal user on macOS, and a gateway must not read as absent because of it.
    """
    for host in _probe_hosts():
        try:
            with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S):
                return True
        except OSError:
            continue
    return False


def _problem_from(exc: OSError) -> str:
    """Which of the three bind failures ``exc`` is, in a word the caller can print."""
    codes = {exc.errno, getattr(exc, "winerror", None)}
    if codes & ADDRESS_IN_USE:
        return "taken"
    if codes & RESERVED_PORT:
        return "reserved"
    if codes & PERMISSION_DENIED:
        return "denied"
    return "unavailable"


def _bind_problem(host: str, port: int) -> str | None:
    """None when this machine would grant the bind, else why it would not.

    ``taken`` is another socket holding it; ``denied`` is a port this account may not
    listen on; ``reserved`` is a Windows excluded-range port nothing may bind;
    ``unavailable`` is an address or family this machine does not have — a stale
    ``ROVER_GATEWAY_HOST`` after a DHCP change, or IPv6 switched off. None of them is
    a free port, and each has its own sentence and its own next step.
    """
    try:
        family, _, _, _, sockaddr = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
    except socket.gaierror:
        return "unavailable"
    try:
        probe = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return "unavailable"
    with probe:
        if os.name != "nt":
            # uvicorn sets this too; without it a socket in TIME_WAIT refuses a bind.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(sockaddr)
        except OSError as exc:
            return _problem_from(exc)
    return None


def install_id(root: str | os.PathLike[str]) -> str:
    """A short, opaque name for one install folder.

    Two Rover installs on one machine share every endpoint, so "is the room on
    this port mine?" cannot be answered by the health check alone. The launcher
    compares this name instead of opening whatever happens to answer on the
    default port, which is how a second install used to take over the first
    one's room without saying anything.
    """
    import hashlib

    resolved = os.path.abspath(os.path.realpath(root))
    return hashlib.sha256(resolved.encode("utf-8", "replace")).hexdigest()[:12]


def listener_pid(port: int) -> int | None:
    """The process listening on ``port``, when the OS will name it."""
    try:
        import psutil
    except ImportError:
        return None
    try:
        for conn in psutil.net_connections(kind="inet"):
            if conn.status == psutil.CONN_LISTEN and getattr(conn.laddr, "port", None) == port and conn.pid:
                return int(conn.pid)
    except (OSError, psutil.Error):
        return None
    return None


def process_info(pid: int) -> dict | None:
    """``{pid, name, cmdline}`` for a live process, or None when the OS will not say.

    A pid the table names but the kernel has already reaped is not a process: it is
    the answer a kill leaves behind for a moment, and a caller that believed it would
    wait for a port nobody holds.
    """
    try:
        import psutil
    except ImportError:
        return None
    try:
        proc = psutil.Process(pid)
        try:
            cwd = proc.cwd()
        except (psutil.Error, OSError):
            # A process this account may not inspect is still a process; the
            # command line is the part `rover stop` needs, and cwd is only a
            # second way to prove it belongs to this checkout.
            cwd = None
        return {"pid": int(pid), "name": proc.name(), "cmdline": proc.cmdline(), "cwd": cwd}
    except (psutil.Error, OSError):
        return None


def pid_alive(pid: int) -> bool:
    """Whether the kernel still has this process; a table row alone is not enough."""
    try:
        import psutil
    except ImportError:
        return True
    try:
        return psutil.pid_exists(int(pid))
    except (psutil.Error, OSError):
        return True


def holder(port: int) -> dict | None:
    """Who holds ``port``: ``{pid, name, cmdline}``, or None when nothing does.

    ``pid`` is None when something answers but this account may not name it, so a
    caller can tell "a process we cannot identify" from "the port is free". Asking
    the process table first keeps the common case cheap: a listener there means the
    connect probe and its timeouts are not needed.
    """
    pid = listener_pid(port)
    if pid is not None and pid_alive(pid):
        return process_info(pid) or {"pid": int(pid), "name": None, "cmdline": []}
    if _accepts(port):
        return {"pid": None, "name": None, "cmdline": []}
    return None


def resolve_host(host: str | None = None) -> str:
    """The interface a start binds: explicit host, then ROVER_GATEWAY_HOST, then loopback."""
    return host or os.environ.get("ROVER_GATEWAY_HOST") or DEFAULT_HOST


def is_loopback_host(host: str | None) -> bool:
    """True when every address ``host`` names is this machine (127.0.0.0/8 included)."""
    from core.turn_origin import is_loopback

    name = str(host or "").strip().strip("[]").lower()
    return is_loopback(name) or name.startswith("127.")


def gateway_token_configured() -> bool:
    """Is a gateway token configured (environment or config)? Same source auth reads."""
    if os.getenv("ROVER_GATEWAY_TOKEN"):
        return True
    try:
        from core.config import config
    except Exception:
        return False
    return bool(getattr(config, "gateway_api_token", None))


def bind_blocker(port: int, host: str | None = None) -> str | None:
    """Why this machine would refuse to listen on ``host:port`` — see ``_bind_problem``.

    None is a port this start may take. Anything else is not a held port: it is the
    machine saying no, and a caller must not report that as another process.
    """
    return _bind_problem(resolve_host(host), port)


def port_in_use(port: int, host: str | None = None) -> bool:
    """Is something already serving or holding this port?

    Three questions, because one is not enough: a connect catches a gateway serving
    somewhere this check can reach, the listening table catches one bound anywhere
    at all, and the bind answers for a holder that refuses connections. Windows in
    particular lets a socket bind the wildcard address while another already holds a
    loopback one, so a bind probe alone would call a busy port free.
    """
    if _accepts(port):
        return True
    if listener_pid(port) is not None:
        return True
    # A bind this machine would refuse is not a free port: a start that proceeded
    # would meet uvicorn's own error instead of our one line.
    return _bind_problem(resolve_host(host), port) is not None


def require_free(port: int, host: str | None = None) -> None:
    """Refuse to start when this start is unsafe or impossible: one line, then exit 1.

    Two rules, in this order: a non-loopback bind needs a gateway token (otherwise
    the room would be exposed to the network with nothing guarding it), and the port
    must be free where this machine would bind it.
    """
    host = resolve_host(host)
    if not is_loopback_host(host) and not gateway_token_configured():
        print(
            f"Rover gateway did not start: binding {host}:{port} exposes the room to your network with no token. "
            "Set ROVER_GATEWAY_TOKEN, or bind 127.0.0.1.",
            flush=True,
        )
        raise SystemExit(1)
    if not port_in_use(port, host):
        return
    pid = listener_pid(port)
    problem = _bind_problem(host, port)
    if pid is not None:
        print(f"Rover gateway did not start: {host}:{port} is already in use by pid {pid}.", flush=True)
    elif problem == "denied":
        print(
            f"Rover gateway did not start: listening on {host}:{port} needs a permission this account does not have.",
            flush=True,
        )
    elif problem == "reserved":
        print(
            f"Rover gateway did not start: Windows reserves port {port}, so nothing can listen there; "
            "pick another port (netsh interface ipv4 show excludedportrange protocol=tcp lists them).",
            flush=True,
        )
    elif problem == "unavailable":
        print(
            f"Rover gateway did not start: this machine cannot listen on {host}:{port} (the address is not available here).",
            flush=True,
        )
    else:
        print(f"Rover gateway did not start: {host}:{port} is already in use.", flush=True)
    raise SystemExit(1)


def _own_addresses() -> list[str]:
    """This machine's own interface addresses, as the resolver and the kernel know them.

    Two sources on purpose: the resolver answers for the host name even when psutil
    is absent, and psutil knows every interface (a VPN, a second NIC) the resolver
    has never heard of.
    """
    hosts: list[str] = []
    try:
        hosts.extend(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:
        import psutil
    except ImportError:
        return hosts
    try:
        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if addr.family in (socket.AF_INET, socket.AF_INET6) and addr.address and "%" not in addr.address:
                    hosts.append(addr.address)
    except (OSError, psutil.Error):
        pass
    return hosts


def _probe_hosts() -> list[str]:
    """Loopback, then this machine's own interface addresses - the whole allowlist.

    A gateway bound to a LAN address answers on that address and not on loopback, so
    status must ask where it might actually be listening instead of assuming. The
    list is built from this machine's own addresses and nothing else: it is never
    a URL, a person's input or a name resolved for the purpose.
    """
    return list(dict.fromkeys([*LOOPBACK, *_own_addresses()]))


def is_probe_host(host: str) -> bool:
    """True only for loopback or an address this machine owns.

    The health probe fetches ``http://<host>:<port>/healthz``, which is the same
    shape as an SSRF. It is not one because the host may only ever be this
    machine: this predicate is that promise, and :func:`_health_url` enforces it
    before any socket is opened, so a host from anywhere else cannot be probed
    even by mistake - including by a probe list that has gone wrong.
    """
    return host in LOOPBACK or host in _own_addresses()


def _health_url(host: str, port: int) -> str | None:
    """The health URL for a host this machine owns, or None for any other host."""
    if not is_probe_host(host):
        return None
    return f"http://[{host}]:{port}/healthz" if ":" in host else f"http://{host}:{port}/healthz"


def live_gateway(port: int) -> dict | None:
    """The gateway's own liveness answer, or None when nothing answers on ``port``."""
    for host in _probe_hosts():
        url = _health_url(host, port)
        if url is None:
            continue
        try:
            with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_S) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            # Not HTTP at all is still an answer: it is not this gateway.
            continue
        if isinstance(body, dict) and body.get("status") == "ok":
            return body
    return None


def gateway_status(port: int) -> tuple[bool, str]:
    """``(running, one line)`` for ``rover gateway status``."""
    health = live_gateway(port)
    if health is not None:
        return True, f"Rover gateway: running on port {port} (pid {health.get('pid', 'unknown')})"
    pid = listener_pid(port)
    if pid is not None:
        return False, f"Rover gateway: not answering on port {port}; a listener holds it (pid {pid})"
    if port_in_use(port):
        return False, f"Rover gateway: not answering on port {port}; the port is in use by a process we cannot name"
    return False, f"Rover gateway: not running on port {port}"


# ---------------------------------------------------------------------------
# Which room this checkout started
# ---------------------------------------------------------------------------
#: One record per gateway, beside the data it serves. The launcher used to start
#: a detached process and remember nothing, so the only way to stop a room was
#: to match every Rover process on the machine - which is how a second install
#: took the first one's room down. The record is the scoped answer: pid, port,
#: install id and checkout root, written by the gateway itself at startup.
INSTANCE_PREFIX = "gateway-"


def instance_path(port: int):
    """The record for one gateway on ``port``, under this run's data directory."""
    from core.config import config

    return config.resolve_path(f"data/{INSTANCE_PREFIX}{int(port)}.json")


def record_instance(port: int, root, *, pid: int | None = None) -> dict:
    """Write this gateway's own record; called by the process that serves it."""
    import time
    from pathlib import Path as _Path

    root = _Path(root).resolve()
    payload = {
        "pid": int(pid or os.getpid()),
        "port": int(port),
        "install": install_id(root),
        "root": str(root),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    path = instance_path(port)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # A read-only data directory must not stop a gateway from serving; the
        # record is for `rover stop`, not a precondition for the room.
        pass
    return payload


def clear_instance(port: int, root, *, pid: int | None = None) -> None:
    """Forget a record this process owns, and never one it does not."""
    path = instance_path(port)
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if pid is not None and int(body.get("pid") or 0) != int(pid):
        return
    try:
        if body.get("install") == install_id(root):
            path.unlink()
    except OSError:
        pass


def instances() -> list[dict]:
    """Every gateway record in this run's data directory, dead ones included.

    ``alive`` is the kernel's answer, not the record's: a taskkill leaves the
    file behind, and a stale pid must never be presented as a running room.
    """
    from core.config import config

    data = config.resolve_path("data")
    out: list[dict] = []
    try:
        paths = sorted(data.glob(f"{INSTANCE_PREFIX}*.json"))
    except OSError:
        return out
    for path in paths:
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(body, dict) or not body.get("pid") or not body.get("port"):
            continue
        body["path"] = str(path)
        body["alive"] = pid_alive(int(body["pid"]))
        out.append(body)
    return out
