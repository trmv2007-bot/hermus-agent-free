"""The microphone inventory as the gateway serves it.

``/mic/devices`` is what the room calls on load and again after a failed
``getUserMedia``; ``/voice/status`` carries the same sentence so the hands-free
surface can warn before a person arms it. Both are exercised here with a fixed
inventory, so the answer is the same on a runner with no audio hardware.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from core import mic_devices
from core.mic_devices import CaptureDevice, MicInventory, DISABLED

INVENTORY = MicInventory(
    supported=True,
    devices=(
        CaptureDevice("Stereo Mix (Realtek(R) Audio)", DISABLED, "loopback", "loop"),
        CaptureDevice("Microphone (Realtek(R) Audio)", "unplugged", "microphone", "mic"),
    ),
    source="mmdevices",
)


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(mic_devices, "capture_inventory", lambda refresh=False: INVENTORY)

    from gateway.gateway import app

    with TestClient(app) as test_client:
        yield test_client


def test_mic_devices_names_what_exists_and_what_a_browser_can_open(client):
    response = client.get("/mic/devices")
    assert response.status_code == 200
    body = response.json()
    assert body["counts"]["total"] == 2
    assert body["openable"] == []
    assert body["sentence"].startswith("No microphone the browser can open")
    assert body["fixes"][0].startswith("Enable Stereo Mix")
    assert len(body["devices"]) == 2


def test_mic_devices_answers_a_failed_get_user_media_with_the_plain_sentence(client):
    response = client.get("/mic/devices", params={"error_name": "NotFoundError", "error_message": "Requested device not found"})
    assert response.status_code == 200
    body = response.json()
    assert body["failure"].startswith(INVENTORY.sentence())
    assert "Enable Stereo Mix" in body["failure"]


def test_mic_devices_names_the_missing_permission(client):
    response = client.get("/mic/devices", params={"error_name": "NotAllowedError", "origin": "http://127.0.0.1:8000"})
    body = response.json()
    assert "not allowed" in body["failure"]
    assert "chrome://settings/content/microphone" in body["failure"]


def test_voice_status_carries_the_microphone_sentence(client):
    body = client.get("/voice/status").json()
    microphone = body["microphone"]
    assert microphone["openable"] == []
    assert microphone["sentence"].startswith("No microphone the browser can open")
    assert "devices" not in microphone, "the status payload stays small"


def test_a_broken_inventory_never_breaks_the_voice_status(monkeypatch, client):
    def boom(refresh=False):
        raise RuntimeError("no audio service")

    monkeypatch.setattr(mic_devices, "capture_inventory", boom)
    body = client.get("/voice/status").json()
    assert body["microphone"]["supported"] is False
    assert "no audio service" in body["microphone"]["sentence"]
