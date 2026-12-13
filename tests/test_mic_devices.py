"""The device inventory: what exists, what a browser can open, and the fix.

The row values below are the ones measured on this PC on 2026-12-12 against
``IMMDevice::GetState``: two user-disabled endpoints carry ``0x10000001`` while
the live active endpoints carry a bare ``1``, and everything else is the plain
MMDevice state. Holding those exact values in a test is what keeps the wording
(and the "no microphone" sentence) from drifting away from a real machine.
"""

from __future__ import annotations

import pytest

from core import mic_devices
from core.mic_devices import (
    ABSENT,
    ACTIVE,
    DISABLED,
    UNPLUGGED,
    CaptureDevice,
    MicInventory,
    capture_inventory,
    display_name,
    failure_line,
    kind_of,
    parse_rows,
    permission_fix,
    short_name,
    startup_line,
    state_from_raw,
)

#: This PC, 2026-12-12: 23 registered capture endpoints, none active.
MEASURED_ROWS = [
    {"id": "side", "name": "Side (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "line-in", "name": "Line In (Realtek(R) Audio)", "raw": 8},
    {"id": "rear-blue", "name": "Rear Blue In (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "realme", "name": "Headset (realme Buds T200x Hands-Free)", "raw": 8},
    {"id": "oppo-hf", "name": "Microphone (OPPO A59 5G Hands-Free HF Audio)", "raw": 8},
    {"id": "front", "name": "Front (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "redmi-a2dp", "name": "Microphone (Redmi 8A A2DP SNK)", "raw": 8},
    {"id": "rear-pink", "name": "Rear Pink In (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "realtek-mic", "name": "Microphone (Realtek(R) Audio)", "raw": 8},
    {"id": "redmi-hf", "name": "Microphone (Redmi 8A Hands-Free HF Audio)", "raw": 8},
    {"id": "rear", "name": "Rear (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "front-green", "name": "Front Green In (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "stereo-mix", "name": "Stereo Mix (Realtek(R) Audio)", "raw": 0x10000001},
    {"id": "oppo-a2dp", "name": "Microphone (OPPO A59 5G A2DP SNK)", "raw": 8},
    {"id": "hd-mic", "name": "Microphone (HD audio)", "raw": 0x10000004},
    {"id": "aux-1", "name": "Internal AUX Jack (NVIDIA High Definition Audio)", "raw": 0x10000004},
    {"id": "aux-2", "name": "Internal AUX Jack (NVIDIA High Definition Audio)", "raw": 0x31000004},
    {"id": "subwoofer", "name": "Subwoofer (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "center", "name": "Center (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "voicemod", "name": "Microphone (Voicemod Virtual Audio Device (WDM))", "raw": 0x10000001},
    {"id": "front-pink", "name": "Front Pink In (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "rear-green", "name": "Rear Green In (Realtek(R) Audio)", "raw": 0x10000004},
    {"id": "zeb", "name": "Headset (ZEB-BEETLES Hands-Free)", "raw": 8},
]


@pytest.fixture()
def measured() -> MicInventory:
    return MicInventory(supported=True, devices=parse_rows(MEASURED_ROWS), source="mmdevices")


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    monkeypatch.setattr(mic_devices, "_cache", None)


# --------------------------------------------------------------- state mapping
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1, ACTIVE),
        (2, DISABLED),
        (4, ABSENT),
        (8, UNPLUGGED),
        (0x10000001, DISABLED),  # Stereo Mix, Voicemod: active bit, not in the live set
        (0x10000004, ABSENT),
        (0x20000004, ABSENT),
        (0x31000004, ABSENT),
    ],
)
def test_the_registry_state_maps_to_what_the_audio_service_says(raw, expected):
    assert state_from_raw(raw) == expected


def test_a_flagged_active_value_is_never_a_microphone_a_browser_can_open(measured):
    assert measured.openable == ()
    assert state_from_raw(0x10000001) == DISABLED


# ------------------------------------------------------------------- the words
def test_the_sentence_names_what_exists_what_is_usable_and_what_is_not(measured):
    sentence = measured.sentence()
    assert sentence.startswith("No microphone the browser can open")
    assert "23 recording devices" in sentence
    assert "none is active" in sentence
    assert "2 disabled" in sentence
    assert "Stereo Mix" in sentence
    assert "Voicemod virtual microphone" in sentence
    assert "8 unplugged" in sentence
    assert "13 not connected" in sentence


def test_one_openable_device_is_said_in_one_sentence():
    inventory = MicInventory(
        supported=True,
        devices=(CaptureDevice("Microphone (Realtek(R) Audio)", ACTIVE, "microphone", "mic"),),
    )
    assert inventory.sentence() == "1 microphone the browser can open: Microphone (Realtek(R) Audio)."
    assert inventory.fixes() == (), "an openable device needs no fix"


def test_an_openable_device_is_named_even_when_others_are_unusable():
    inventory = MicInventory(
        supported=True,
        devices=(
            CaptureDevice("Microphone (Realtek(R) Audio)", ACTIVE, "microphone", "mic"),
            CaptureDevice("Stereo Mix (Realtek(R) Audio)", DISABLED, "loopback", "loop"),
        ),
    )
    sentence = inventory.sentence()
    assert sentence.startswith("1 microphone the browser can open")
    assert "1 other recording device cannot be opened" in sentence


def test_a_platform_without_the_registry_says_so_and_points_at_the_browser():
    inventory = MicInventory(supported=False)
    assert "cannot list recording devices" in inventory.sentence()
    assert "hermus mic selftest" in inventory.sentence()
    assert inventory.fixes() == ()


def test_no_recording_devices_at_all_is_its_own_sentence():
    inventory = MicInventory(supported=True, devices=())
    assert inventory.sentence() == "No microphone the browser can open: this PC lists no recording devices at all."


# ------------------------------------------------------------------- the fixes
def test_stereo_mix_is_the_first_fix_because_it_needs_no_hardware(measured):
    fixes = measured.fixes()
    assert fixes[0].startswith("Enable Stereo Mix")
    assert "mmsys.cpl" in fixes[0]


def test_the_wired_jack_is_named_before_a_bluetooth_phone(measured):
    fixes = measured.fixes()
    wired = [fix for fix in fixes if "Microphone (Realtek(R) Audio)" in fix]
    assert wired, f"the Realtek jack is the one a person can plug into: {fixes}"
    assert not any("OPPO" in fix for fix in fixes), "a paired phone is not the microphone to plug in"


def test_one_fix_per_kind_so_the_list_stays_readable(measured):
    fixes = measured.fixes()
    assert len([fix for fix in fixes if fix.startswith("Plug a microphone")]) == 1
    assert any(fix.startswith("Reconnect") for fix in fixes)
    assert fixes[-1].startswith("Or connect any USB or headset microphone")


def test_a_bluetooth_headset_fix_says_reconnect_not_plug_in():
    device = CaptureDevice("Headset (realme Buds T200x Hands-Free)", UNPLUGGED, "headset", "h")
    assert device.fix().startswith("Reconnect")
    assert "paired but not connected" in device.fix()


# --------------------------------------------------------------- the browser view
def test_a_browser_that_cannot_open_a_device_gets_the_sentence_and_the_first_fix(measured):
    line = failure_line("NotFoundError", "Requested device not found", inventory=measured)
    assert line.startswith(measured.sentence())
    assert "Enable Stereo Mix" in line


def test_permission_failure_is_named_as_a_permission_failure(measured):
    line = failure_line("NotAllowedError", "Permission denied", inventory=measured, origin="http://127.0.0.1:8797")
    assert "not allowed" in line
    assert "chrome://settings/content/microphone" in line
    assert "http://127.0.0.1:8797" in line


def test_a_held_device_is_named_as_held(measured):
    assert "another app" in failure_line("NotReadableError", "device busy", inventory=measured)


def test_an_unknown_error_still_carries_the_detail_and_a_fix(measured):
    line = failure_line("WeirdError", "something odd", inventory=measured)
    assert "WeirdError: something odd" in line
    assert "mmsys.cpl" in line


def test_the_permission_fix_names_the_browser_settings_and_the_windows_switch():
    text = permission_fix("http://127.0.0.1:8797")
    assert "chrome://settings/content/microphone" in text
    assert "Let desktop apps access your microphone" in text
    assert "http://127.0.0.1:8797" in text


# ------------------------------------------------------------- reading this machine
def test_a_registry_that_cannot_be_read_degrades_to_a_sentence(monkeypatch):
    monkeypatch.setattr(mic_devices.sys, "platform", "win32")

    def boom():
        raise OSError(5, "Access is denied")

    monkeypatch.setattr(mic_devices, "_read_windows_rows", boom)
    inventory = capture_inventory(refresh=True)
    assert inventory.supported is False
    assert "could not be read" in inventory.note
    assert "OSError" in inventory.note
    assert "browser" in inventory.sentence()


def test_this_machines_inventory_is_answered_without_raising():
    inventory = capture_inventory(refresh=True)
    assert isinstance(inventory, MicInventory)
    assert isinstance(inventory.sentence(), str) and inventory.sentence()
    assert isinstance(inventory.fixes(), tuple)


# ------------------------------------------------------------------- startup line
class _Logger:
    def __init__(self):
        self.records: list[tuple[str, str]] = []

    def info(self, message):
        self.records.append(("info", message))

    def warning(self, message):
        self.records.append(("warning", message))


def test_startup_says_a_warning_and_the_first_fix_when_nothing_can_open(monkeypatch, measured):
    monkeypatch.setattr(mic_devices.sys, "platform", "win32")
    monkeypatch.setattr(mic_devices, "_read_windows_rows", lambda: MEASURED_ROWS)
    logger = _Logger()
    line = startup_line(logger)
    assert logger.records[0][0] == "warning"
    assert "No microphone the browser can open" in logger.records[0][1]
    assert logger.records[1][0] == "warning" and "Enable Stereo Mix" in logger.records[1][1]
    assert line.splitlines()[0].startswith("No microphone")


def test_startup_is_quietly_informative_when_a_device_can_open(monkeypatch):
    monkeypatch.setattr(mic_devices.sys, "platform", "win32")
    rows = [{"id": "mic", "name": "Microphone (Realtek(R) Audio)", "raw": 1}]
    monkeypatch.setattr(mic_devices, "_read_windows_rows", lambda: rows)
    logger = _Logger()
    startup_line(logger)
    assert [level for level, _ in logger.records] == ["info"]
    assert "1 microphone the browser can open" in logger.records[0][1]


# --------------------------------------------------------------------- the names
def test_the_display_name_is_what_windows_shows():
    assert display_name("Microphone", "Realtek(R) Audio") == "Microphone (Realtek(R) Audio)"
    assert display_name("Stereo Mix (Realtek(R) Audio)", "Realtek(R) Audio") == "Stereo Mix (Realtek(R) Audio)"
    assert display_name("", "HD audio") == "HD audio"


def test_the_short_name_is_what_prose_can_use():
    assert short_name("Stereo Mix (Realtek(R) Audio)") == "Stereo Mix"
    assert short_name("Microphone (Voicemod Virtual Audio Device (WDM))") == "Voicemod virtual microphone"
    assert short_name("Microphone (OPPO A59 5G Hands-Free HF Audio)") == "Microphone"
    assert short_name("") == "unnamed device"


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Stereo Mix (Realtek(R) Audio)", "loopback"),
        ("Microphone (Voicemod Virtual Audio Device (WDM))", "virtual"),
        ("Line In (Realtek(R) Audio)", "line"),
        ("Headset (realme Buds T200x Hands-Free)", "headset"),
        ("Microphone (Realtek(R) Audio)", "microphone"),
    ],
)
def test_kind_decides_which_fix_a_device_gets(name, kind):
    assert kind_of(name) == kind


def test_rows_with_the_same_endpoint_id_are_one_device():
    rows = [
        {"id": "same", "name": "Microphone (Realtek(R) Audio)", "raw": 8},
        {"id": "same", "name": "Microphone (Realtek(R) Audio)", "raw": 8},
    ]
    assert len(parse_rows(rows)) == 1


def test_the_json_shape_names_every_device_and_its_fix(measured):
    payload = measured.as_dict()
    assert payload["counts"]["total"] == 23
    assert payload["openable"] == []
    assert len(payload["devices"]) == 23
    for device in payload["devices"]:
        assert set(device) == {"name", "state", "kind", "id", "openable", "fix"}
    assert payload["fixes"][0].startswith("Enable Stereo Mix")


def test_the_brief_shape_is_the_status_payload_without_device_rows(measured):
    brief = measured.brief()
    assert "devices" not in brief
    assert brief["counts"]["total"] == 23
    assert brief["sentence"] == measured.sentence()
