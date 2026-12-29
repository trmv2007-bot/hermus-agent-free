"""Shared test fixtures / isolation.

The suite keeps runtime configuration and process-wide state isolated. Hosted
CI is now part of the repository, so the former local-only CI contract is
explicitly retired instead of being allowed to fail every hosted run.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ["ROVER_NO_DOTENV"] = "1"

# Model availability is probed by real requests in production (see
# core/model_health.py). A test must never reach a provider, so probing is off
# for the whole suite; the tests that exercise it inject a fake transport and
# switch it back on themselves.
os.environ["ROVER_MODEL_PROBE"] = "0"

import tempfile  # noqa: E402

import pytest  # noqa: E402
from _real_home_guard import refuse_real_home  # noqa: E402

# No test may run against the person's own installation. `_real_home_guard`
# refuses a session whose home resolves into it; this hands a bare `pytest` a
# temporary home as well, so the safe case needs no discipline from whoever runs
# it while the unsafe one is still refused in `pytest_sessionstart`.
if os.environ.get("ROVER_ALLOW_REAL_HOME") != "1":
    if not os.environ.get("ROVER_HOME"):
        os.environ["ROVER_HOME"] = tempfile.mkdtemp(prefix="rover-test-home-")
    os.environ.setdefault("ROVER_DATA_DIR", str(Path(os.environ["ROVER_HOME"]) / "data"))


from core.computer.task_control import get_task_control  # noqa: E402


def pytest_sessionstart(session: pytest.Session) -> None:
    """Refuse a session that would write into the person's own home.

    The suite destroyed a real ``~/.rover/onboarding.json`` on 2026-11-23,
    because nothing here checked where the home resolved to. This does: an
    unset ``ROVER_HOME`` means the product's own ``~/.rover``, which is not a
    place a test may run, so the session stops before any test does.
    """
    refuse_real_home(os.environ.get("ROVER_HOME") or str(Path.home() / ".rover"), "ROVER_HOME")
    data_dir = os.environ.get("ROVER_DATA_DIR")
    if data_dir:
        refuse_real_home(data_dir, "ROVER_DATA_DIR")


@pytest.fixture()
def no_model_backend(monkeypatch):
    """Make "there is no model backend" true instead of inherited.

    Several tests pin the honest no-backend contract: a mission reports the
    blocker instead of faking work, and a turn still answers. On the machine
    this product is developed on, Ollama is usually running, so the same code
    path ran a real inference and the test measured the developer's PC instead
    of the contract. A closed port makes the precondition explicit and
    machine-independent; the empty key store above finishes the job.

    It must be listed *before* ``client`` in a test's arguments: the gateway
    resolves its model while the ``TestClient`` starts, and the keyless rung is
    picked without spending a request, so a machine with internet reached
    OVHcloud and ran a real mission until the test's deadline.
    """
    from core import free_tier, model_catalog
    from core.config import config

    monkeypatch.setattr(config, "ollama_base_url", "http://127.0.0.1:1")
    monkeypatch.setattr(config, "nollama_port", 1)
    # A gateway started by an earlier test in the same process resolves the
    # keyless rung and leaves ``config.model`` pointing at it (e.g.
    # pollinations/openai-fast). The bound agent for this test then used that
    # model and reached the internet even though the rungs are down below.
    # Pin the model to the unreachable local one, which is what "no backend"
    # means to the agent's availability check.
    monkeypatch.setattr(config, "model", "ollama/llama3.1:8b")
    # A closed local port is not enough on a machine with internet: the keyless
    # rung (OVHcloud, Pollinations) is picked without spending a request, so
    # resolution returned a real hosted model and the "blocked mission" test ran
    # a live multi-agent mission over the network until its 90 s deadline.
    # Both keyless rungs are down for the length of this fixture.
    for provider in model_catalog.KEYLESS_PROVIDERS:
        free_tier.mark_down(provider, "no model backend in this test")
    try:
        yield
    finally:
        free_tier.reset_health()


@pytest.fixture(autouse=True)
def _isolate_model_preferences(tmp_path_factory):
    """Every test gets its own model preferences, in memory and on disk.

    ``model_preferences`` is a process-wide singleton loaded once at import
    time. A test that saves a default role (through ``/models/select`` or the
    Room brain chooser) otherwise left that selection for every later test in the
    session, so which model the state endpoint resolved depended on test order.
    The product is unchanged; the store points at a test's own file and starts
    empty, and the previous copy is put back afterwards.
    """
    import json

    from core.models.model_preferences import model_preferences

    previous_path = model_preferences.path
    with model_preferences._lock:
        saved = json.loads(json.dumps(model_preferences._data))
        model_preferences.path = tmp_path_factory.mktemp("model-prefs") / "model_preferences.json"
        model_preferences._data = {"version": 1, "selections": {}}
    try:
        yield
    finally:
        with model_preferences._lock:
            model_preferences.path = previous_path
            model_preferences._data = saved


@pytest.fixture(autouse=True)
def _isolate_permission_policy(tmp_path_factory, monkeypatch):
    """Every test gets its own tool policy, in memory and on disk.

    The policy store outlives a test: an onboarding profile or a granted approval
    written by one test was read by the next in the same process, which then saw
    `web_search` denied or `credential_access` allowed. Eleven tests failed in a
    full run and passed alone for exactly this reason.

    The store lives in its own directory rather than the test's `tmp_path`, so a
    test that asserts what it wrote there still sees only its own files.
    """
    from core.approval import ApprovalStore
    from core.permissions import permission_manager

    store = tmp_path_factory.mktemp("policy")
    monkeypatch.setattr(permission_manager, "overrides_path", store / "permissions.json", raising=False)
    monkeypatch.setattr(
        permission_manager, "overrides", {"tools": {}, "agents": {}, "allowlist": [], "denylist": []}, raising=False
    )
    monkeypatch.setattr(permission_manager, "approvals", ApprovalStore(store / "approval_grants.json"), raising=False)


@pytest.fixture(autouse=True)
def _isolate_acknowledgements(tmp_path_factory, monkeypatch):
    """Every test gets its own acceptance store.

    The store is a process singleton on disk, so a request one test accepted
    stayed readable by the next: a leftover acceptance for the same argument
    digest would have unlocked a call a later test expected to be refused, and a
    refusal's recorded request would leak into whatever came next. The product is
    unchanged; only the file the store points at is a test's own.
    """
    from core import acknowledgement

    store = acknowledgement.AcknowledgementStore(tmp_path_factory.mktemp("acknowledgements") / "acknowledgements.json")
    monkeypatch.setattr(acknowledgement, "_store", store, raising=False)
    yield
    acknowledgement.reset_acknowledgements()


@pytest.fixture(autouse=True)
def _reset_presence_interactions():
    """PC-interaction holds are process-wide; never let one test leak into the next."""

    def _reset():
        try:
            from core import presence_notify

            presence_notify.reset_interactions()
        except Exception:
            pass

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _no_key_store(monkeypatch):
    """No test may read a key that belongs to whoever's machine it runs on.

    Model resolution asks every configured key a real question in production; in
    a test run that would both reach a provider and make the result depend on the
    machine, so the store is empty for every test and each one opts in instead.

    The same holds for a provider key exported in the developer's shell. A host
    carrying ``OPENAI_API_KEY`` for unrelated work outranks the ``GROQ_API_KEY``
    a test pins, so six provider-resolver and custom-key cases failed on Rishi's
    PC while staying green in CI. Every credential the presets know about is
    removed here, and the ``Config`` singleton is cleared of the same keys: it is
    built when the package is first imported, which is before this fixture can
    clean the environment, and the resolver still reads ``config.openai_api_key``
    as a fallback. A test that wants a key sets it in its own body or fixture,
    after this runs, and gets it back untouched.
    """
    from core import env_alias, key_sources, ladder
    from core.config import config
    from core.providers import PROVIDER_PRESETS

    ladder.reset(clear_file=True)
    monkeypatch.setattr(key_sources, "store_keys", lambda provider: [])
    for preset in PROVIDER_PRESETS.values():
        env_key = preset.get("env_key")
        if not env_key:
            continue
        monkeypatch.delenv(env_key, raising=False)
        # Every spelling, not only ROVER_: a legacy rover_/rover_ variable left in
        # the developer's shell is copied back onto the ROVER_ name the next time
        # the config is read (core/env_alias.py), which put a live pooled key on
        # the "no model backend" fixture's PC and made three contract tests run a
        # real hosted mission until their deadlines.
        if env_key.startswith("ROVER_"):
            suffix = env_key[len("ROVER_") :]
            for prefix in env_alias.PREFIXES[1:]:
                monkeypatch.delenv(prefix + suffix, raising=False)
    for name in type(config).model_fields:
        if name.endswith(("_api_key", "_token")):
            monkeypatch.setattr(config, name, "", raising=False)
    key_sources.reset_cache()


@pytest.fixture(autouse=True)
def _isolate_task_control_state():
    """Reset the process-wide TaskControl singleton before each test."""
    get_task_control().reset()
    yield


@pytest.fixture(autouse=True)
def _isolate_run_bus_state():
    """Isolate the process-wide RunBus table between tests.

    Several tests start runs on the shared bus and never finish them. Presence
    now asks the bus whether *another* run is still active when a turn ends, so
    a leaked run from an earlier test would keep presence at "working" instead
    of "idle". The product is unchanged; only the in-memory run table is put
    back the way it was found after each test.
    """
    from core.run_events import run_bus

    with run_bus._lock:
        saved_runs = dict(run_bus._runs)
        saved_order = list(run_bus._order)
        run_bus._runs.clear()
        run_bus._order.clear()
    try:
        yield
    finally:
        with run_bus._lock:
            run_bus._runs.clear()
            run_bus._runs.update(saved_runs)
            run_bus._order.clear()
            run_bus._order.extend(saved_order)


@pytest.fixture(autouse=True)
def _isolate_queue_lifecycle_state():
    """A TestClient exit must not leave the shared queue draining for later tests.

    ``TestClient(gateway.app)`` exit runs ``realtime.shutdown()`` ->
    ``job_queue.stop()``, which sets ``_draining=True`` on the process-wide
    singleton. A later test that submits through AgentManager without booting
    the app then failed with "gateway is shutting down". Snapshot and restore
    the lifecycle flags around each test.
    """
    from gateway.queue import job_queue

    saved = (job_queue._started, job_queue._stopped, job_queue._draining)
    try:
        yield
    finally:
        job_queue._started, job_queue._stopped, job_queue._draining = saved


@pytest.fixture(scope="session")
def _ledger_tmp_path(tmp_path_factory: pytest.TempPathFactory):
    return tmp_path_factory.mktemp("capability_ledger") / "CAPABILITY_LEDGER.md"


@pytest.fixture(scope="session", autouse=True)
def _isolated_key_store(tmp_path_factory: pytest.TempPathFactory):
    """The control-room key store is a test's own file, never the checkout's.

    ``data/api_keys.json`` lives in the repository, so from a checkout every test
    that adds a key writes into the same store the next test reads — one custom
    key left behind by an earlier case is enough to change which provider a
    fallback picks. It is also the store a person's own keys would sit in. A
    session-wide temporary file keeps both claims intact: tests that want a key
    add it and see it, and no test can see one another did not add.
    """
    from core.multi_key import multi_key_manager

    previous = multi_key_manager.db_path
    multi_key_manager.db_path = tmp_path_factory.mktemp("key-store") / "api_keys.json"
    multi_key_manager._load_queues()
    yield
    multi_key_manager.db_path = previous
    multi_key_manager._load_queues()


@pytest.fixture(scope="session", autouse=True)
def _redirect_capability_ledger(_ledger_tmp_path):
    """Redirect capability-ledger writes to a temporary test file."""
    previous = os.environ.get("ROVER_CAPABILITY_LEDGER_PATH")
    os.environ["ROVER_CAPABILITY_LEDGER_PATH"] = str(_ledger_tmp_path)
    yield
    if previous is None:
        os.environ.pop("ROVER_CAPABILITY_LEDGER_PATH", None)
    else:
        os.environ["ROVER_CAPABILITY_LEDGER_PATH"] = previous


#: Exit status of a session that actually finished; None means it never did
#: (a sessionstart refusal, for instance) and pytest must choose its own.
_session_exitstatus: int | None = None


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    global _session_exitstatus
    _session_exitstatus = int(exitstatus)


def pytest_unconfigure(config: pytest.Config) -> None:
    """End the process instead of waiting on interpreter finalisation.

    Measured on this PC twice (2026-11-27): a full run printed its summary and
    then sat 17 and 23 minutes before being killed, while every surviving thread
    was a daemon — APScheduler, the awareness poller, tqdm's monitor and an
    asyncio loop — which Python does not join. So the wait was not a thread join;
    it was finalisation, and the last thing finalisation does is
    ``logging.shutdown()``, which takes each handler's lock and can wait behind a
    daemon that is mid-``emit`` into a stream pytest has already closed (this
    suite logs exactly those ``I/O operation on closed file`` tracebacks). Flush
    what is ours and leave with the session's own exit status.
    """
    if _session_exitstatus is None:
        return
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(_session_exitstatus)


def pytest_collection_modifyitems(config, items):
    """Retire the obsolete local-only CI assertion after hosted CI was added."""
    reason = "obsolete: ROVER now intentionally runs the committed hosted CI workflow"
    marker = pytest.mark.skip(reason=reason)
    for item in items:
        if item.name == "test_ci_is_local_not_hosted":
            item.add_marker(marker)


#: How long one test may run before every thread's stack is written out. A run of
#: this suite has twice gone quiet inside a browser test and been killed by hand,
#: which leaves nothing to read: no traceback, no test name, no stack. This does
#: not fail or stop the test — a stack says whether the product deadlocked or a
#: helper forgot a timeout, and that is the whole question. ``0`` disables it.
#:
#: The dump goes to ``ROVER_TEST_STALL_DUMP`` when it is set, because pytest's
#: capture takes fd 2 for the whole session and a test that never returns never
#: releases it: a dump written to stderr from a stalled test is thrown away with
#: the test. With the variable unset it still goes to stderr, which is enough
#: when pytest is run with ``-s``.
STALL_SECONDS = float(os.environ.get("ROVER_TEST_STALL_SECONDS", "300"))

_stall_timer = None


def pytest_runtest_setup(item):
    """Arm the stall dump for one test; `pytest_runtest_teardown` disarms it."""
    import faulthandler
    import threading

    global _stall_timer
    if _stall_timer is not None:
        _stall_timer.cancel()
        _stall_timer = None
    if STALL_SECONDS <= 0:
        return

    def dump() -> None:
        where = os.environ.get("ROVER_TEST_STALL_DUMP") or ""
        stream = sys.__stderr__
        opened = None
        if where:
            try:
                opened = open(where, "a", encoding="utf-8", buffering=1)
                stream = opened
            except OSError:
                stream = sys.__stderr__
        try:
            stream.write(f"\n== {item.nodeid} has run {STALL_SECONDS:.0f}s; stacks follow ==\n")
            stream.flush()
            faulthandler.dump_traceback(file=stream, all_threads=True)
        finally:
            if opened is not None:
                opened.close()

    _stall_timer = threading.Timer(STALL_SECONDS, dump)
    _stall_timer.daemon = True
    _stall_timer.start()


_DB_GUARD = os.environ.get("ROVER_DB_GUARD") == "1"
_DB_GUARD_LOG = os.environ.get("ROVER_DB_GUARD_LOG") or ""
_DB_GUARD_REPORTED: set[str] = set()


def _scratch_root(item) -> Path | None:
    """The pytest temp folder holding every test's own scratch directories."""
    funcargs = getattr(item, "funcargs", None)
    tmp = funcargs.get("tmp_path") if isinstance(funcargs, dict) else None
    if tmp is None:
        return None
    try:
        return Path(str(tmp)).resolve().parent
    except OSError:
        return None


def _check_product_databases(item) -> None:
    """Record the first test after which a product SQLite database is corrupt.

    Off unless ROVER_DB_GUARD=1. The CI runner turns it on so a malformed
    database names the test that left it, instead of surfacing many tests later
    as `database disk image is malformed`. The check opens the file with its own
    connection and asks SQLite for a quick integrity check; it never writes.

    Databases inside pytest's own temp folder are a test's scratch fixture, not
    the product database: tests that prove graceful handling of a corrupt store
    deliberately write garbage there, and that intentional damage is not a leak
    the guard exists to catch.
    """
    if not _DB_GUARD or not _DB_GUARD_LOG:
        return
    import sqlite3

    scratch = _scratch_root(item)
    module = sys.modules.get("core.memory")
    facade = getattr(module, "memory", None) if module is not None else None
    candidates = [getattr(getattr(facade, "_v1", None), "db_path", None)]
    data_dir = os.environ.get("ROVER_DATA_DIR")
    if data_dir:
        candidates.append(str(Path(data_dir) / "memory.db"))
    for text in dict.fromkeys(str(path) for path in candidates if path):
        if text in _DB_GUARD_REPORTED or not Path(text).exists():
            continue
        if scratch is not None:
            try:
                if Path(text).resolve().is_relative_to(scratch):
                    continue
            except OSError:
                pass
        result = "no result"
        transient = (
            "unable to get the page",
            "error code=522",
            "disk i/o error",
            "database is locked",
            "database table is locked",
        )
        # A WAL checkpoint can make one quick_check read short (SQLITE_IOERR_SHORT_READ).
        # That is not a malformed database; retry the read, but never retry the malformed
        # message itself, so real corruption still records on the first check.
        for attempt in range(8):
            try:
                conn = sqlite3.connect(text, timeout=0.5)
                try:
                    row = conn.execute("PRAGMA quick_check(1)").fetchone()
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                result = f"error: {exc}"
                if "malformed" in str(exc).lower() or "not a database" in str(exc).lower():
                    break
            else:
                result = str(row[0]) if row else "no result"
                if result == "ok":
                    break
            if not any(marker in result.lower() for marker in transient):
                break
            time.sleep(0.25)
        if result != "ok":
            _DB_GUARD_REPORTED.add(text)
            with open(_DB_GUARD_LOG, "a", encoding="utf-8") as stream:
                stream.write(item.nodeid + chr(9) + text + chr(9) + result + chr(10))


def pytest_runtest_teardown(item, nextitem):
    global _stall_timer
    if _stall_timer is not None:
        _stall_timer.cancel()
        _stall_timer = None
    _check_product_databases(item)
