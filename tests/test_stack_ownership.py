"""Architecture gate: the overlapping stacks keep the owners named in
``docs/STACK_OWNERSHIP.md``.

Four areas have more than one module that can look like it owns the same job -
memory, model selection, agent delegation and events. These tests pin the parts a
rename or a new import would silently break:

* the canonical memory singleton is the facade, not a second legacy writer;
* only the memory facade imports the typed / legacy backends;
* the model-preference shim re-exports and defines nothing of its own;
* hardware detection does not become an answer selector;
* the dashboard event bridge publishes into the canonical bus;
* there is still exactly one durable event bus;
* every module path and every owner name in the ownership doc exists.

They do not require any stack to be merged or deleted.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "STACK_OWNERSHIP.md"

#: Production roots a backend import may never come from.
PROD_ROOTS = ("core", "gateway", "rover_cli", "tools", "subagents", "presence_app")


def _production_py() -> list[Path]:
    out: list[Path] = []
    for name in PROD_ROOTS:
        base = REPO / name
        if not base.is_dir():
            continue
        out.extend(p for p in base.rglob("*.py") if "__pycache__" not in p.parts)
    return out


def _imported_modules(path: Path) -> set[str]:
    """Every absolute module named by an ``import x`` / ``from x import y`` in one file.

    Relative imports are resolved against the file's package so ``from ..memory2``
    in ``core/foo.py`` counts as ``core.memory2``.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = list(path.relative_to(REPO).with_suffix("").parts[:-1])
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            if module:
                names.add(module)
    return names


def _importers_of(module: str) -> list[str]:
    hits: list[str] = []
    for path in _production_py():
        rel = path.relative_to(REPO).as_posix()
        if rel.startswith("core/memory/") and module in {"core.memory2", "core.compat.legacy_memory"}:
            continue  # the facade's own package owns both backends
        names = _imported_modules(path)
        if module in names or any(n.startswith(module + ".") for n in names):
            hits.append(rel)
    return hits


# --------------------------------------------------------------------------- doc
def test_the_ownership_doc_exists_and_names_every_stack() -> None:
    assert DOC.is_file(), "docs/STACK_OWNERSHIP.md is the contract these gates enforce"
    text = DOC.read_text(encoding="utf-8")
    for heading in ("## Memory", "## Model selection", "## Agents and delegation", "## Events"):
        assert heading in text, f"the ownership doc lost its {heading!r} section"


def test_every_module_the_doc_names_exists() -> None:
    import re

    text = DOC.read_text(encoding="utf-8")
    named = sorted(
        {p for p in re.findall(r"`((?:core|gateway|rover_cli|tools|subagents|docs|tests)/[^`]+?)`", text) if "*" not in p}
    )
    assert named, "the ownership doc names no modules"
    missing = [p for p in named if not (REPO / p).exists()]
    assert not missing, f"the ownership doc names modules that do not exist: {missing}"


def test_every_canonical_owner_file_parses() -> None:
    """Every module path the doc calls an owner is a real, syntactically valid file."""
    text = DOC.read_text(encoding="utf-8")
    owners = [
        "core/memory/store.py",
        "core/memory2.py",
        "core/compat/legacy_memory.py",
        "core/harness/memory_graph.py",
        "core/executive_memory.py",
        "core/brain.py",
        "core/ladder.py",
        "core/models/gateway.py",
        "core/models/model_catalog.py",
        "core/model_measurement.py",
        "core/models/model_preferences.py",
        "core/free_tier.py",
        "core/multi_key.py",
        "core/providers.py",
        "core/provider_resolver.py",
        "core/key_sources.py",
        "core/local_first.py",
        "core/free_keys.py",
        "core/model_fleet.py",
        "core/router2.py",
        "core/agent.py",
        "core/delegation.py",
        "subagents/subagent.py",
        "core/agent_dag.py",
        "core/agent_delegation.py",
        "core/harness/runtime.py",
        "core/events/bus.py",
        "core/dashboard_events.py",
        "core/run_events.py",
        "core/computer/events.py",
        "core/agents/messaging.py",
        "core/orchestrator.py",
        "core/rover_engine.py",
    ]
    broken = []
    for rel in owners:
        path = REPO / rel
        if not path.is_file():
            broken.append(f"{rel}: missing")
            continue
        assert path.name in text, f"{rel} is not named in docs/STACK_OWNERSHIP.md"
        try:
            ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as exc:  # pragma: no cover - reported, not swallowed
            broken.append(f"{rel}: {exc}")
    assert not broken, f"canonical owner files that are missing or broken: {broken}"


# ------------------------------------------------------------------------ memory
def test_the_memory_singleton_is_the_facade_not_a_second_legacy_writer() -> None:
    import core.memory as memory_pkg
    from core.memory.store import MemoryFacade

    assert isinstance(memory_pkg.memory, MemoryFacade)
    assert type(memory_pkg.memory).__name__ == "MemoryFacade"
    assert memory_pkg.get_memory() is memory_pkg.memory


def test_only_the_memory_package_imports_the_typed_backend() -> None:
    stray = _importers_of("core.memory2")
    assert stray == [], (
        "core.memory2 is the typed backend of the canonical facade; import core.memory "
        f"instead (docs/STACK_OWNERSHIP.md). Offenders: {stray}"
    )


def test_only_the_memory_package_imports_the_legacy_backend() -> None:
    stray = _importers_of("core.compat.legacy_memory")
    assert stray == [], (
        "core.compat.legacy_memory is a private backend of core.memory.MemoryFacade. "
        f"Offenders: {stray}"
    )


def test_the_facade_exposes_the_operations_the_cli_uses() -> None:
    from core.memory.store import MemoryFacade

    for name in (
        "remember",
        "recall",
        "hybrid_recall",
        "explain",
        "recall_context",
        "forget",
        "pin",
        "update",
        "compact_working_memory",
        "sweep",
        "reindex",
        "index_stats",
        "graph",
        "overview",
    ):
        assert callable(getattr(MemoryFacade, name, None)), f"MemoryFacade lost {name}()"


def test_the_memory_cli_goes_through_the_facade() -> None:
    src = (REPO / "rover_cli" / "g_memory.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run_mem2"]
    assert funcs, "rover_cli/g_memory.py lost _run_mem2"
    imported: set[str] = set()
    for node in ast.walk(funcs[0]):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    assert "core.memory" in imported, "the memory CLI must import core.memory"
    assert "core.memory2" not in imported, "the memory CLI must not import the typed backend directly"


def test_the_per_turn_recall_owner_is_one_module() -> None:
    owners = []
    for path in _production_py():
        src = path.read_text(encoding="utf-8")
        if "def cascade_recall" in src:
            owners.append(path.relative_to(REPO).as_posix())
    assert owners == ["core/harness/memory_graph.py"], f"second per-turn recall owner: {owners}"


# ------------------------------------------------------------------------ models
def test_the_model_preferences_shim_defines_nothing_of_its_own() -> None:
    path = REPO / "core" / "model_preferences.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    definitions = [n for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))]
    assert definitions == [], "core/model_preferences.py must stay a pure re-export shim"
    assert any(
        isinstance(n, ast.ImportFrom) and n.module == "models.model_preferences" for n in tree.body
    ), "the shim must import core.models.model_preferences"


def test_hardware_detection_is_not_an_answer_selector() -> None:
    names = _imported_modules(REPO / "core" / "local_first.py")
    forbidden = {
        "core.brain",
        "core.ladder",
        "core.models",
        "core.models.gateway",
        "core.llm",
        "core.model_fleet",
        "core.router2",
        "core.multi_key",
    }
    offenders = sorted(n for n in names if n in forbidden or n.startswith("core.models"))
    assert not offenders, (
        "core.local_first.py is hardware/capability detection only; which model answers is "
        f"core.brain + core.ladder + core.models.ModelGateway (docs/STACK_OWNERSHIP.md). Offenders: {offenders}"
    )


def test_the_orchestrator_facade_delegates_to_the_engine() -> None:
    names = _imported_modules(REPO / "core" / "orchestrator.py")
    assert "core.rover_engine" in names, "core/orchestrator.py must delegate to core.rover_engine"
    forbidden = {"core.router2", "core.model_fleet", "core.providers", "core.multi_key"}
    assert not (names & forbidden), f"the orchestrator facade grew its own model stack: {sorted(names & forbidden)}"


# -------------------------------------------------------------------------- events
def test_the_dashboard_event_bridge_publishes_into_the_canonical_bus() -> None:
    names = _imported_modules(REPO / "core" / "dashboard_events.py")
    assert any(n == "events" or n.startswith("core.events") for n in names), (
        "core/dashboard_events.py is a migration bridge: every publish must also reach "
        "core.events.EventBus (docs/STACK_OWNERSHIP.md)"
    )
    src = (REPO / "core" / "dashboard_events.py").read_text(encoding="utf-8")
    assert "get_bus()" in src and ".publish(" in src, "the bridge must publish to the canonical bus"


def test_there_is_exactly_one_durable_event_bus() -> None:
    owners = []
    for path in _production_py():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "EventBus":
                owners.append(path.relative_to(REPO).as_posix())
    assert owners == ["core/events/bus.py"], f"a second durable EventBus appeared: {owners}"


def test_every_bus_class_has_exactly_one_definition_and_owner() -> None:
    """One definition per bus, in the module the ownership doc names."""
    expected = {
        "EventBus": "core/events/bus.py",
        "DashboardEventBus": "core/dashboard_events.py",
        "RunBus": "core/run_events.py",
        "ComputerEventBus": "core/computer/events.py",
        "MessageBus": "core/agents/messaging.py",
    }
    found: dict[str, list[str]] = {}
    for path in _production_py():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name.endswith("Bus"):
                found.setdefault(node.name, []).append(path.relative_to(REPO).as_posix())
    assert {name: len(owners) for name, owners in found.items()} == {name: 1 for name in found}, (
        f"a bus class is defined twice: {found}"
    )
    for name, rel in expected.items():
        assert found.get(name) == [rel], f"{name} must be defined once in {rel}, found {found.get(name)}"
    assert set(found) == set(expected), (
        "a new bus class appeared - decide its owner and record it in docs/STACK_OWNERSHIP.md: "
        f"{sorted(set(found) - set(expected))}"
    )


# -------------------------------------------------------------------------- agents
def test_the_subagent_facade_delegates_to_the_canonical_delegation() -> None:
    names = _imported_modules(REPO / "subagents" / "subagent.py")
    assert "core.delegation" in names, "subagents/subagent.py must stay a facade over core.delegation"
    assert "multiprocessing" not in names, "the facade must not grow its own process pool again"


def test_the_agent_loop_is_one_module() -> None:
    owners = []
    for path in _production_py():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "RoverAgent":
                owners.append(path.relative_to(REPO).as_posix())
    assert owners == ["core/agent.py"], f"a second foreground agent loop appeared: {owners}"


def test_every_self_assembled_prompt_goes_through_turn_governance() -> None:
    """Modules that build their own prompt must import the harness entry points."""
    for rel in (
        "core/counsel/council.py",
        "core/model_fleet.py",
        "core/delegation.py",
        "core/multi_ai.py",
    ):
        src = (REPO / rel).read_text(encoding="utf-8")
        assert "governed_turn" in src or "governed_call" in src, (
            f"{rel} assembles its own prompt, so it must call core.harness.governed_turn/"
            "governed_call (docs/ARCHITECTURE.md, docs/STACK_OWNERSHIP.md)"
        )


@pytest.mark.parametrize("rel", ["core/memory/store.py", "core/memory2.py", "core/compat/legacy_memory.py"])
def test_the_memory_modules_point_at_the_contract(rel: str) -> None:
    src = (REPO / rel).read_text(encoding="utf-8")
    head = src.split('"""')[1] if '"""' in src else ""
    assert "STACK_OWNERSHIP" in head or "facade" in head.lower(), (
        f"{rel} must say whether it is the facade, a backend or a shim (docs/STACK_OWNERSHIP.md)"
    )
