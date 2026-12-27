"""EmbeddingStore recovers from a failed Ollama probe without a restart."""

from __future__ import annotations

from core import embeddings as emb_mod


class _Resp:
    def __init__(self, status: int, data: dict):
        self.status_code = status
        self._data = data

    def json(self) -> dict:
        return self._data


def test_embedding_store_reprobes_after_failed_probe(monkeypatch, tmp_path):
    state = {"ok": False, "calls": 0}

    def fake_post(url, json=None, timeout=None):
        state["calls"] += 1
        if not state["ok"]:
            raise RuntimeError("connection refused")
        return _Resp(200, {"embedding": [0.25] * 8})

    monkeypatch.setattr(emb_mod.requests, "post", fake_post)
    monkeypatch.setattr(emb_mod.config, "embedding_backend", "auto", raising=False)
    store = emb_mod.EmbeddingStore(db_path=str(tmp_path / "emb.db"), model="probe-model")
    assert store.backend_info()["backend"] == "hash"
    first_calls = state["calls"]

    # Inside the cooldown: no extra probe, still hash.
    assert store.backend_info()["backend"] == "hash"
    assert state["calls"] == first_calls

    # Ollama comes back; after the cooldown the store switches by itself.
    state["ok"] = True
    store._probe_at -= emb_mod.PROBE_RETRY_SECONDS + 1.0
    info = store.backend_info()
    assert info["backend"] == "ollama"
    assert info["dim"] == 8
    assert info["model"] == "probe-model"


def test_embed_failure_mid_call_degrades_to_honest_hash_dims(monkeypatch, tmp_path):
    state = {"ok": True}

    def fake_post(url, json=None, timeout=None):
        if not state["ok"]:
            raise RuntimeError("ollama stopped")
        return _Resp(200, {"embedding": [0.5] * 8})

    monkeypatch.setattr(emb_mod.requests, "post", fake_post)
    monkeypatch.setattr(emb_mod.config, "embedding_backend", "auto", raising=False)
    store = emb_mod.EmbeddingStore(db_path=str(tmp_path / "emb.db"), model="probe-model")
    assert store.backend_info()["backend"] == "ollama"
    state["ok"] = False
    vec = store.embed("hello world")
    assert len(vec) == emb_mod.FALLBACK_DIM
    assert store._backend == "hash"
    result = store.add_text("hello world")
    assert result["success"] is True
    assert result["dim"] == emb_mod.FALLBACK_DIM
