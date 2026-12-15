"""The `/healthz` probe is a health check of this machine, not a request proxy.

``live_gateway`` fetches ``http://<host>:<port>/healthz`` and reports what comes
back, which reads like a server-side request forgery. It is not one - the hosts
come from ``_probe_hosts()``, loopback plus this machine's own interface
addresses, never a URL or a person's input - but "it cannot happen" was a
property of the call site, not of the code. It is enforced now: the allowlist is
explicit, and any other host is refused before a socket is opened.
"""

from __future__ import annotations

import socket

import pytest

from gateway import ports


@pytest.fixture()
def resolver(monkeypatch):
    """This machine's own addresses, fixed, with psutil out of the picture."""

    def fix(*own: str):
        monkeypatch.setattr(socket, "gethostbyname_ex", lambda name: (name, [], list(own)))
        monkeypatch.setattr(ports, "_own_addresses", lambda: list(own))

    return fix


def test_loopback_is_always_probeable():
    assert ports.is_probe_host("127.0.0.1") is True
    assert ports.is_probe_host("::1") is True


def test_this_machines_own_addresses_are_probeable(resolver):
    resolver("192.168.29.185")

    assert ports.is_probe_host("192.168.29.185") is True
    assert ports.is_probe_host("127.0.0.1") is True


def test_a_foreign_address_is_refused(resolver):
    resolver("192.168.29.185")

    for host in ("93.184.216.34", "169.254.169.254", "8.8.8.8", "example.com", "localhost.example.com"):
        assert ports.is_probe_host(host) is False, f"{host} is not this machine"


def test_a_foreign_host_has_no_health_url():
    assert ports._health_url("93.184.216.34", 8000) is None


def test_the_health_url_is_the_gateways_own_path():
    assert ports._health_url("127.0.0.1", 8123) == "http://127.0.0.1:8123/healthz"
    assert ports._health_url("::1", 8123) == "http://[::1]:8123/healthz"


def test_a_foreign_host_is_never_fetched(monkeypatch, resolver):
    """Even if the probe list were wrong, the fetch site still refuses."""
    resolver("192.168.29.185")
    monkeypatch.setattr(ports, "_probe_hosts", lambda: ["93.184.216.34", "169.254.169.254"])
    opened: list[str] = []
    monkeypatch.setattr("urllib.request.urlopen", lambda url, **kwargs: opened.append(url))

    assert ports.live_gateway(8000) is None
    assert opened == [], "a health probe must never open a socket to a foreign host"


def test_the_allowlist_is_the_resolvers_answer_plus_loopback(resolver):
    resolver("10.2.0.2")

    assert ports._probe_hosts()[0] == "127.0.0.1"
    assert "10.2.0.2" in ports._probe_hosts()
