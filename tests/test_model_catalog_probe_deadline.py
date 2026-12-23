"""Model-catalog probing must never stall the control plane.

Regression pin: sequential probing (8 providers x 12s) plus a sync call on
the event loop made /models/catalog?probe=true hang for 30-96s and froze
/healthz. Probes now run in parallel under one hard deadline, timed-out
providers fall back to stored models, and cache readers are not blocked
behind a build lock.
"""

import time

from core.models.model_catalog import ModelCatalog


def _fake_probe(bundle):
    provider = bundle["provider"]
    if provider == "fast":
        time.sleep(0.2)
        return (
            [{"id": "fast-model", "ref": "fast/fast-model", "provider": "fast"}],
            {"success": True, "reachable": True, "status_code": 200, "latency_ms": 200, "error": None},
        )
    if provider == "slow":
        time.sleep(1.0)
        return (
            [{"id": "slow-model", "ref": "slow/slow-model", "provider": "slow"}],
            {"success": True, "reachable": True, "status_code": 200, "latency_ms": 1000, "error": None},
        )
    time.sleep(30)  # hanging provider: must be cut off by the deadline
    return [], {"success": False, "reachable": False}


def test_probe_runs_in_parallel_under_one_deadline(monkeypatch):
    cat = ModelCatalog()
    cat.PROBE_DEADLINE_SECONDS = 3.0
    cat.PROBE_TIMEOUT_SECONDS = 2
    monkeypatch.setattr(
        cat,
        "_bundles",
        lambda: [
            {"provider": "fast", "key": "", "base_url": "", "models": [{"id": "fast-model"}]},
            {"provider": "slow", "key": "", "base_url": "", "models": [{"id": "slow-model"}]},
            {"provider": "hang", "key": "", "base_url": "", "models": [{"id": "hang-model"}]},
        ],
    )
    monkeypatch.setattr(cat, "_probe_bundle", _fake_probe)

    t0 = time.monotonic()
    out = cat.list(probe=True, refresh=True)
    elapsed = time.monotonic() - t0

    providers = {p["provider"]: p for p in out["providers"]}
    assert elapsed < 8, f"probe build took {elapsed:.1f}s, deadline not enforced"
    assert providers["fast"]["reachable"] is True
    assert providers["slow"]["reachable"] is True
    # Hanging provider: deadline fallback, stored models still listed.
    assert providers["hang"]["reachable"] is False
    assert providers["hang"]["model_count"] == 1
    assert "hang/hang-model" in {m["ref"] for m in out["models"]}


def test_cached_list_does_not_rebuild(monkeypatch):
    cat = ModelCatalog()
    calls = {"n": 0}

    def fake_build(probe):
        calls["n"] += 1
        return {
            "generated_at": time.monotonic(),
            "ttl_seconds": cat.ttl_seconds,
            "probe": probe,
            "providers": [],
            "models": [],
            "count": 0,
        }

    monkeypatch.setattr(cat, "_build", fake_build)
    cat.list()
    cat.list()
    cat.list()
    assert calls["n"] == 1, f"expected 1 build, got {calls['n']}"
