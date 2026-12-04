"""The actions that happen elsewhere: named acceptance, or a refusal.

Gate 4's last rows. Three kinds live here, and none of them is an announcement
any more:

* input in a page or on a phone is the same irreducible class as desktop input, so
  it needs the person's named acceptance for that exact call;
* a remote write (an issue, a message, an MCP call) or a sandbox run has no
  inverse this path can perform or test, so it is refused before it happens;
* the public-API catalog refresh is one cache file the product owns, so its prior
  bytes come back on undo.
"""

from __future__ import annotations

import pytest

from core import undo as undo_mod
from core.undo import UndoJournal, begin_tool, finish_tool


def _registry(monkeypatch):
    from core.config import config
    from core.tool_registry import tool_registry

    monkeypatch.setattr(config, "ask_policy", "allow", raising=False)
    tool_registry.load()
    return tool_registry


def _store(monkeypatch, tmp_path):
    from core import acknowledgement as ack_mod

    store = ack_mod.AcknowledgementStore(tmp_path / "acks.json")
    monkeypatch.setattr(ack_mod, "_store", store)
    return store


@pytest.mark.parametrize("tool", ["android_tap", "android_type"])
def test_input_elsewhere_needs_the_persons_named_acceptance(tool, monkeypatch, tmp_path):
    registry = _registry(monkeypatch)
    store = _store(monkeypatch, tmp_path)
    calls: list[dict] = []
    monkeypatch.setitem(registry.executors, tool, lambda **kw: calls.append(kw) or {"success": True})

    refused = registry.execute(tool, {"target": "the thing"})

    assert refused["error"] == "acknowledgement_required", refused
    assert "CANNOT BE UNDONE" in refused["phrase"].upper()
    assert calls == [], "input that cannot be undone must not have happened"

    pending = refused["acknowledgement"]
    store.accept(pending["id"], pending["phrase"])

    assert registry.execute(tool, {"target": "the thing"}) == {"success": True}
    assert len(calls) == 1


@pytest.mark.parametrize(
    "tool",
    [
        "jira_create_issue",
        "linear_create_issue",
        "slack_notify",
        "mcp_call",
        "mcp_add_server",
        "mcp_remove_server",
        "mcp_connect_all",
        "add_api_key",
        "sandbox_run",
        "shell_exploit",
        "custom_exploit_runtime",
        "backend_execute",
        "android_connect",
        "android_launch_app",
        "android_permission_grant",
        "android_permission_revoke",
        "android_permission_set_ops",
        "browser_click",
        "browser_type",
    ],
)
def test_a_remote_or_sandbox_write_is_refused_before_it_happens(tool, monkeypatch):
    from core.undo_inventory import INVENTORY, REFUSED

    assert INVENTORY[tool].guarantee == REFUSED
    registry = _registry(monkeypatch)
    calls: list[dict] = []
    monkeypatch.setitem(registry.executors, tool, lambda **kw: calls.append(kw) or {"success": True})

    result = registry.execute(tool, {"target": "x"})

    # Refused either by the permission table (the page tools carry a DENY) or by
    # the inventory gate (the rest); what matters is that nothing ran.
    error = str(result.get("error") or "")
    assert error == "refused_by_inventory" or error.startswith("Permission DENIED"), result
    assert calls == [], "a refused action must not have run"


def test_a_catalog_refresh_is_undone_from_the_bytes_it_replaced(tmp_path, monkeypatch):
    from tools.public_apis import public_api_catalog

    cache = tmp_path / "catalog.json"
    cache.write_text('{"entries": [{"name": "the working catalog"}]}', encoding="utf-8")
    monkeypatch.setattr(public_api_catalog, "cache_path", cache)
    journal = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", journal)
    prior = cache.read_bytes()

    entry = begin_tool(journal, "public_api_refresh", {"timeout": 5})
    cache.write_text('{"entries": [{"name": "a bad refresh"}]}', encoding="utf-8")
    finish_tool(journal, entry, {"success": True})

    assert entry.reversible is True
    assert journal.undo(entry.id)["success"] is True
    assert cache.read_bytes() == prior


def test_a_catalog_refresh_that_writes_nothing_claims_no_inverse(tmp_path, monkeypatch):
    from tools.public_apis import public_api_catalog

    cache = tmp_path / "catalog.json"
    cache.write_text('{"entries": []}', encoding="utf-8")
    monkeypatch.setattr(public_api_catalog, "cache_path", cache)
    journal = UndoJournal(tmp_path / "journal")
    monkeypatch.setattr(undo_mod, "_journal", journal)

    entry = begin_tool(journal, "public_api_refresh", {"timeout": 5})
    finish_tool(journal, entry, {"success": False, "error": "the network refused the refresh"})

    assert entry.state == "failed"
