"""Scrapling browser fetchers take milliseconds; Rover's budget is seconds."""

from __future__ import annotations

import sys
import types

from core.web import scrapling_backend as sb


class _Resp:
    status = 200
    captured_xhr: list = []


def _install_fake_fetchers(monkeypatch, captured):
    class FakeFetcher:
        @staticmethod
        def fetch(url, **kwargs):
            captured.clear()
            captured.update(kwargs)
            return _Resp()

    child = types.ModuleType("scrapling.fetchers")
    child.DynamicFetcher = FakeFetcher
    child.StealthyFetcher = FakeFetcher
    parent = types.ModuleType("scrapling")
    parent.fetchers = child
    monkeypatch.setitem(sys.modules, "scrapling", parent)
    monkeypatch.setitem(sys.modules, "scrapling.fetchers", child)


def _stub_backend(monkeypatch):
    monkeypatch.setattr(sb, "_ensure", lambda strategy: None)
    monkeypatch.setattr(sb, "_scrapling_session", lambda session, strategy: None)
    monkeypatch.setattr(sb, "_make_page_setup", lambda policy: None)
    monkeypatch.setattr(sb, "_full_timeout", lambda timeout: float(timeout))
    monkeypatch.setattr(
        sb.ScraplingBackend,
        "_to_raw",
        lambda self, url, response, started, policy=None: sb.RawFetch(url=url, final_url=url, status=200),
    )


def test_dynamic_timeout_passed_in_milliseconds(monkeypatch):
    captured: dict = {}
    _install_fake_fetchers(monkeypatch, captured)
    _stub_backend(monkeypatch)
    sb.ScraplingBackend().fetch_dynamic("https://example.com", policy=None, timeout=45.0)
    assert captured["timeout"] == 45_000.0


def test_stealth_timeout_passed_in_milliseconds(monkeypatch):
    captured: dict = {}
    _install_fake_fetchers(monkeypatch, captured)
    _stub_backend(monkeypatch)
    sb.ScraplingBackend().fetch_stealth("https://example.com", policy=None, timeout=60.0)
    assert captured["timeout"] == 60_000.0
