"""Approval choices: allow once / 1 hour / always, and bounded grants by default.

A person answering a pending approval card picks how long the permission
lasts instead of the card only offering yes/no:

* once   - this exact action, one use, 30 minutes (or the given ttl)
* hour   - this tool/scope, reusable for one hour
* always - same scope, no expiry and no use limit until revoked

Creating a grant through /permissions/approve or `rover perms approve` is
bounded by default (60 minutes, 1 use); a never-expiring grant needs an
explicit opt-in.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from core.approval import ApprovalStore
from core.permissions import permission_manager
from gateway.routes_subsystems import permissions_approve, permissions_pending_resolve
from rover_cli.g_safety import _configure_perms, _run_perms


def _store(tmp_path) -> ApprovalStore:
    return ApprovalStore(tmp_path / "approval_grants.json")


def _request(store: ApprovalStore) -> dict:
    made = store.create_request(
        "shell_execute",
        {"command": "scan downloads folder ~/Downloads for malware"},
        {"zone": "yellow", "red_lines": [3], "reasons": ["private data"]},
    )
    assert made["success"] is True
    return made["request"]


def _minutes_until(stamp: str) -> float:
    expiry = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (expiry - datetime.now(timezone.utc)).total_seconds() / 60.0


def test_allow_once_grants_this_exact_action_for_one_use_and_30_minutes(tmp_path):
    store = _store(tmp_path)
    req = _request(store)
    out = store.resolve_request(req["id"], "approve", grant_mode="once")
    assert out["success"] is True
    grant = out["grant"]
    assert grant["max_uses"] == 1
    assert grant["args_digest"] == req["args_digest"] != ""
    assert grant["expires_at"]
    assert 28 <= _minutes_until(grant["expires_at"]) <= 30.5
    assert store.pending() == []


def test_allow_one_hour_is_scoped_reusable_for_about_an_hour(tmp_path):
    store = _store(tmp_path)
    req = _request(store)
    out = store.resolve_request(req["id"], "approve", grant_mode="hour")
    assert out["success"] is True
    grant = out["grant"]
    assert grant["max_uses"] is None
    assert grant["args_digest"] == ""
    assert 58 <= _minutes_until(grant["expires_at"]) <= 60.5


def test_allow_always_is_scoped_until_revoked(tmp_path):
    store = _store(tmp_path)
    req = _request(store)
    out = store.resolve_request(req["id"], "approve", grant_mode="always")
    assert out["success"] is True
    grant = out["grant"]
    assert grant["max_uses"] is None
    assert grant["expires_at"] is None
    assert grant["args_digest"] == ""


def test_legacy_resolve_without_mode_stays_exact_one_use(tmp_path):
    store = _store(tmp_path)
    req = _request(store)
    out = store.resolve_request(req["id"], "approve", ttl_minutes=15)
    assert out["success"] is True
    grant = out["grant"]
    assert grant["max_uses"] == 1
    assert grant["args_digest"] == req["args_digest"]
    assert 13 <= _minutes_until(grant["expires_at"]) <= 15.5


def test_invalid_grant_mode_changes_nothing_and_leaves_the_request_pending(tmp_path):
    store = _store(tmp_path)
    req = _request(store)
    out = store.resolve_request(req["id"], "approve", grant_mode="forever")
    assert out["success"] is False
    assert "grant_mode" in out["error"]
    assert store.list() == []
    waiting = store.pending()
    assert [p["id"] for p in waiting] == [req["id"]]
    assert waiting[0]["status"] == "pending"


def test_resolve_route_passes_the_chosen_mode_to_the_store():
    store = permission_manager.approvals
    req = _request(store)
    out = asyncio.run(
        permissions_pending_resolve({"id": req["id"], "decision": "approve", "grant_mode": "hour"})
    )
    assert out["success"] is True
    assert out["grant"]["max_uses"] is None
    assert out["grant"]["args_digest"] == ""
    assert out["grant"]["expires_at"] is not None
    assert out.get("retry") is None, "no retry unless it was asked for"


def test_resolve_route_defaults_to_legacy_bounded_grant_when_no_mode_is_sent():
    store = permission_manager.approvals
    req = _request(store)
    out = asyncio.run(
        permissions_pending_resolve({"id": req["id"], "decision": "approve", "ttl_minutes": 30, "max_uses": 1})
    )
    assert out["success"] is True
    assert out["grant"]["max_uses"] == 1
    assert out["grant"]["args_digest"] == req["args_digest"]


@pytest.mark.parametrize(
    "payload, expect_ttl, expect_max",
    [
        ({"title": "t", "tool": "shell_execute"}, 60, 1),
        ({"title": "t", "tool": "shell_execute", "ttl_minutes": None, "max_uses": None}, 60, 1),
        ({"title": "t", "tool": "shell_execute", "ttl_minutes": "", "max_uses": ""}, 60, 1),
        ({"title": "t", "tool": "shell_execute", "ttl_minutes": 0, "max_uses": 0}, 60, 1),
        ({"title": "t", "tool": "shell_execute", "ttl_minutes": 15, "max_uses": 3}, 15, 3),
        ({"title": "t", "tool": "shell_execute", "always": True}, None, None),
        ({"title": "t", "tool": "shell_execute", "always": True, "ttl_minutes": 30, "max_uses": 2}, None, None),
    ],
)
def test_approve_route_is_bounded_by_default_and_unlimited_only_with_always(
    monkeypatch, payload, expect_ttl, expect_max
):
    seen = {}

    def fake_grant(title, **kwargs):
        seen["title"] = title
        seen.update(kwargs)
        return {"success": True, "grant": {"id": "grant_test"}}

    monkeypatch.setattr(permission_manager, "approval_grant", fake_grant)
    out = asyncio.run(permissions_approve(dict(payload)))
    assert out["success"] is True
    assert seen["ttl_minutes"] == expect_ttl
    assert seen["max_uses"] == expect_max


def _perms_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rover")
    sub = parser.add_subparsers(dest="command")
    _configure_perms(sub)
    return parser


def test_cli_perms_approve_is_bounded_by_default_with_explicit_always_flag():
    parser = _perms_parser()
    plain = parser.parse_args(["perms", "approve", "my grant"])
    assert plain.ttl_minutes == 60
    assert plain.max_uses == 1
    assert plain.always is False

    always = parser.parse_args(["perms", "approve", "my grant", "--always"])
    assert always.always is True


def test_cli_perms_approve_handler_sends_bounded_values_or_none_with_always(monkeypatch):
    seen = []

    def fake_grant(title, **kwargs):
        seen.append(kwargs)
        return {"success": True, "grant": {"id": "grant_x", "title": title}}

    monkeypatch.setattr(permission_manager, "approval_grant", fake_grant)
    parser = _perms_parser()
    _run_perms(parser.parse_args(["perms", "approve", "bounded"]), None)
    _run_perms(parser.parse_args(["perms", "approve", "forever", "--always"]), None)
    assert seen[0]["ttl_minutes"] == 60 and seen[0]["max_uses"] == 1
    assert seen[1]["ttl_minutes"] is None and seen[1]["max_uses"] is None


def test_cli_perms_resolve_takes_a_grant_mode_and_defaults_to_empty():
    parser = _perms_parser()
    plain = parser.parse_args(["perms", "resolve", "approval_1", "approve"])
    assert plain.grant_mode == ""
    hour = parser.parse_args(["perms", "resolve", "approval_1", "approve", "--grant-mode", "hour"])
    assert hour.grant_mode == "hour"
    with pytest.raises(SystemExit):
        parser.parse_args(["perms", "resolve", "approval_1", "approve", "--grant-mode", "forever"])


def test_approval_surfaces_offer_three_choices_and_send_bounded_ttls():
    from pathlib import Path

    room = Path("gateway/static/control-room.js").read_text(encoding="utf-8")
    for word in ("allow once", "allow 1 hour", "allow always", 'data-pending-mode="once"', 'data-pending-mode="hour"', 'data-pending-mode="always"'):
        assert word in room
    assert "GRANT_MODE_WORD" in room
    # Inline cards in the other surfaces request a bounded grant as well.
    for name in ("gateway/static/nexus.js", "gateway/static/companion.js", "gateway/control.html"):
        src = Path(name).read_text(encoding="utf-8")
        assert "ttl_minutes" in src and "max_uses" in src, name
