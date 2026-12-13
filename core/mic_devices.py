"""What a browser can actually open for a microphone on this machine.

``getUserMedia`` on Windows opens a WASAPI capture endpoint, so the list it can
pick from is the MMDevice set of *active* capture endpoints — not "every input
the Device Manager shows". A capture endpoint that is disabled, unplugged or not
present is invisible to Chrome, and until now the product met that fact only as
a raw browser error ("Requested device not found") at the moment a person tried
to talk to it.

This module reads the same MMDevice registry the audio service writes, so it can
name what exists, what a browser can open, and the exact fix for each unusable
device, without a COM apartment, a third-party package or a running browser.

Measured on Rishi's PC, 2026-12-12 (against ``IMMDevice::GetState``):

===============  ==========================  ==================
registry value   MMDevice state              meaning here
===============  ==========================  ==================
``1``            ACTIVE                      openable
``2``            DISABLED                    user-disabled
``4``            NOTPRESENT                  jack not wired
``8``            UNPLUGGED                   nothing plugged in
``0x10000001``   DISABLED                    active bit, not in the live set
``0x10000004``   NOTPRESENT                  not present, flagged
``0x31000004``   NOTPRESENT                  not present, flagged
===============  ==========================  ==================

The ``0x10000000`` flag is undocumented; on this PC every endpoint that carries
it is out of the audio service's live set while the two genuinely active render
endpoints have a bare ``1``. The mask below is written from that measurement. It
is only ever the *narrative*: "can it be opened" is decided by the browser, and
``mic_selftest`` reports the browser's own answer. A wrong guess here can
mis-word a fix, never fake a working microphone.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field

ACTIVE = "active"
DISABLED = "disabled"
UNPLUGGED = "unplugged"
ABSENT = "not-present"

_CAPTURE_ROOT = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
_NAME_PROP = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
_DEVICE_PROP = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
#: An endpoint whose raw state carries this bit is not in the audio service's
#: live set even when the low nibble says ACTIVE (measured: user-disabled device).
_NOT_LIVE_BIT = 0x10000000
_BASE_MASK = 0x0F

_CACHE_SECONDS = 2.0
_cache: tuple[float, MicInventory] | None = None


@dataclass(frozen=True)
class CaptureDevice:
    """One recording endpoint, and what a person would have to do to use it."""

    name: str
    state: str
    kind: str = "microphone"
    id: str = ""

    @property
    def openable(self) -> bool:
        return self.state == ACTIVE

    def fix(self) -> str:
        """One instruction that would make this device usable, or ``""``."""
        quoted = f'"{self.name}"'
        if self.kind == "loopback":
            return (
                "Enable Stereo Mix: press Win+R, type mmsys.cpl, open the Recording tab, right-click the "
                "empty list, choose Show Disabled Devices, right-click Stereo Mix and choose Enable. It records "
                "what this PC plays, so it needs no microphone."
            )
        if self.kind == "virtual":
            return f"Start the app that owns {quoted} (Voicemod or the virtual-cable driver); a virtual device is dead until its app runs."
        if self.state == DISABLED:
            return f"Enable {quoted}: Win+R, mmsys.cpl, Recording, right-click the list, Show Disabled Devices, right-click it, Enable."
        if self.state == UNPLUGGED:
            lowered = self.name.lower()
            if any(token in lowered for token in ("a2dp", "hands-free", "bluetooth", "hfp")) or self.kind == "headset":
                return f"Reconnect {quoted} — it is paired but not connected."
            if self.kind == "line":
                return f"Plug a cable into the {quoted} jack."
            return f"Plug a microphone into the {quoted} jack."
        if self.state == ABSENT:
            return f"{quoted} is not wired on this machine."
        return ""


@dataclass(frozen=True)
class MicInventory:
    """The recording devices this machine has, as a browser would find them."""

    platform: str = sys.platform
    supported: bool = False
    devices: tuple[CaptureDevice, ...] = ()
    source: str = ""
    note: str = ""
    captured_at: float = field(default_factory=time.time)

    @property
    def openable(self) -> tuple[CaptureDevice, ...]:
        return tuple(device for device in self.devices if device.openable)

    def by_state(self, state: str) -> tuple[CaptureDevice, ...]:
        return tuple(device for device in self.devices if device.state == state)

    @property
    def counts(self) -> dict[str, int]:
        out = {"total": len(self.devices), ACTIVE: 0, DISABLED: 0, UNPLUGGED: 0, ABSENT: 0}
        for device in self.devices:
            out[device.state] = out.get(device.state, 0) + 1
        return out

    # ------------------------------------------------------------------ words
    def sentence(self) -> str:
        """One sentence: what exists, what is usable, what is not."""
        if not self.supported:
            return (
                "Hermus cannot list recording devices on this platform, so only the browser can say what it can "
                "open — run `hermus mic selftest` and it will report the browser's own answer."
            )
        counts = self.counts
        if counts["total"] == 0:
            return "No microphone the browser can open: this PC lists no recording devices at all."
        if self.openable:
            names = _join([device.name for device in self.openable])
            tail = ""
            blocked = counts["total"] - len(self.openable)
            if blocked:
                tail = f" ({blocked} other recording device{'s' if blocked > 1 else ''} cannot be opened)"
            return f"{len(self.openable)} microphone{'s' if len(self.openable) > 1 else ''} the browser can open: {names}{tail}."
        parts = []
        disabled = self.by_state(DISABLED)
        if disabled:
            parts.append(f"{len(disabled)} disabled ({_join(_short_all(disabled))})")
        unplugged = self.by_state(UNPLUGGED)
        if unplugged:
            parts.append(f"{len(unplugged)} unplugged ({_join(_short_all(unplugged, limit=3))})")
        absent = self.by_state(ABSENT)
        if absent:
            parts.append(f"{len(absent)} not connected")
        return (
            f"No microphone the browser can open: this PC lists {counts['total']} recording devices and none is "
            f"active — {'; '.join(parts)}."
        )

    def fixes(self) -> tuple[str, ...]:
        """The instructions that would make a microphone openable, best first."""
        if not self.supported:
            return ()
        if self.openable:
            return ()
        # One fix per kind of device, and Stereo Mix first: it is the only one
        # that becomes usable with no hardware, because it records what the
        # machine plays instead of a room.
        order = {"loopback": 0, "microphone": 1, "headset": 2, "line": 3, "virtual": 4}
        chosen: dict[str, CaptureDevice] = {}
        for device in sorted(self.devices, key=lambda d: (order.get(d.kind, 9), _prefer_rank(d))):
            if device.openable or device.state == ABSENT or device.kind in chosen:
                continue
            chosen[device.kind] = device
        fixes = [device.fix() for device in sorted(chosen.values(), key=lambda d: order.get(d.kind, 9))]
        fixes.append("Or connect any USB or headset microphone; Windows adds it to Sound settings, Recording.")
        return tuple(fix for fix in fixes if fix)

    def line(self) -> str:
        """The one line to print: the sentence, then the fixes, still no stack trace."""
        parts = [self.sentence()]
        if self.note:
            parts.append(self.note)
        fixes = self.fixes()
        if fixes:
            parts.extend(fixes[:4])
        return "\n".join(parts)

    def brief(self) -> dict:
        """The same facts without the per-device list, for a status payload."""
        return {
            "platform": self.platform,
            "supported": self.supported,
            "counts": self.counts,
            "openable": [device.name for device in self.openable],
            "sentence": self.sentence(),
            "fixes": list(self.fixes()),
            "note": self.note,
        }

    def as_dict(self) -> dict:
        return {
            "platform": self.platform,
            "supported": self.supported,
            "source": self.source,
            "note": self.note,
            "captured_at": self.captured_at,
            "counts": self.counts,
            "openable": [device.name for device in self.openable],
            "devices": [
                {"name": d.name, "state": d.state, "kind": d.kind, "id": d.id, "openable": d.openable, "fix": d.fix()}
                for d in self.devices
            ],
            "sentence": self.sentence(),
            "fixes": list(self.fixes()),
        }


def _join(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def _prefer_rank(device: CaptureDevice) -> tuple[int, int, int]:
    """Which device of a kind to name first: the wired one, then a disabled one.

    A Bluetooth phone endpoint stays registered long after the phone is gone;
    the motherboard jack is the one a person can actually plug something into.
    """
    lowered = device.name.lower()
    wireless = any(token in lowered for token in ("a2dp", "hands-free", "bluetooth", "hfp", "buds", "phones"))
    return (1 if wireless else 0, 0 if device.state == DISABLED else 1, len(device.name))


def display_name(name: str, device: str = "") -> str:
    """The name Windows shows: ``"Microphone (Realtek(R) Audio)"``.

    The registry stores the endpoint name and the controller separately; joined
    they are what a person sees in Sound settings, and they are what the fix
    instructions have to name.
    """
    base = str(name or "").strip()
    owner = str(device or "").strip()
    if owner and owner.lower() not in base.lower():
        return f"{base} ({owner})" if base else owner
    return base


def short_name(name: str) -> str:
    """The brief name prose can use: ``"Stereo Mix"``, ``"Microphone"``."""
    short = str(name or "").strip()
    lowered = short.lower()
    if "voicemod" in lowered:
        return "Voicemod virtual microphone"
    if "stereo mix" in lowered:
        return "Stereo Mix"
    if " (" in short and short.endswith(")"):
        short = short.rsplit(" (", 1)[0].strip()
    if len(short) > 2 and short[1] == "-" and short[0].isdigit():
        short = short[2:].strip()
    return short or "unnamed device"


def _short_all(devices, limit: int = 0) -> list[str]:
    """Distinct brief names, optionally capped with an "N more" tail."""
    names: list[str] = []
    for device in devices:
        name = short_name(device.name)
        if name not in names:
            names.append(name)
    if limit and len(names) > limit:
        tail = len(names) - limit
        return names[:limit] + [f"{tail} more"]
    return names


def kind_of(name: str) -> str:
    lowered = str(name or "").lower()
    if "stereo mix" in lowered or "what u hear" in lowered or "loopback" in lowered:
        return "loopback"
    if any(token in lowered for token in ("voicemod", "virtual", "vb-audio", "cable")):
        return "virtual"
    if "line in" in lowered or "aux" in lowered:
        return "line"
    if any(token in lowered for token in ("headset", "headphone", "buds", "earbud")):
        return "headset"
    return "microphone"


def state_from_raw(raw: int) -> str:
    """MMDevice registry ``DeviceState`` → one of the four state names."""
    base = int(raw) & _BASE_MASK
    flagged = bool(int(raw) & _NOT_LIVE_BIT)
    if base == 0x1:
        return DISABLED if flagged else ACTIVE
    if base == 0x2:
        return DISABLED
    if base == 0x8:
        return UNPLUGGED
    return ABSENT


def parse_rows(rows: list[dict]) -> tuple[CaptureDevice, ...]:
    """Raw registry rows → endpoints, de-duplicated by endpoint id.

    Kept pure so the wording can be tested against the exact values measured on
    a real machine instead of whatever this host happens to have today.
    """
    seen: set[str] = set()
    devices: list[CaptureDevice] = []
    for row in rows:
        device_id = str(row.get("id") or "")
        if device_id in seen:
            continue
        seen.add(device_id)
        name = str(row.get("name") or "").strip() or "unnamed recording device"
        devices.append(CaptureDevice(name=name, state=state_from_raw(int(row.get("raw") or 0)), kind=kind_of(name), id=device_id))
    return tuple(devices)


def _read_windows_rows() -> list[dict]:
    import winreg

    rows: list[dict] = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _CAPTURE_ROOT) as root:
        index = 0
        while True:
            try:
                guid = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(root, guid) as key:
                    raw = int(winreg.QueryValueEx(key, "DeviceState")[0])
            except OSError:
                continue
            name = ""
            device = ""
            try:
                with winreg.OpenKey(root, guid + r"\Properties") as props:
                    name = str(winreg.QueryValueEx(props, _NAME_PROP)[0])
                    try:
                        device = str(winreg.QueryValueEx(props, _DEVICE_PROP)[0]).strip()
                    except OSError:
                        device = ""
            except OSError:
                pass
            rows.append({"id": guid, "name": display_name(name, device), "raw": raw})
    return rows


def capture_inventory(refresh: bool = False) -> MicInventory:
    """The recording endpoints on this machine, cached for a couple of seconds.

    Never raises: a machine with no readable audio key degrades to an explicit
    "cannot list" sentence rather than breaking a status route or a startup.
    """
    global _cache
    if sys.platform != "win32":
        return MicInventory(
            supported=False,
            note="",
            source="unsupported",
        )
    now = time.monotonic()
    if not refresh and _cache is not None and now - _cache[0] < _CACHE_SECONDS:
        return _cache[1]
    try:
        rows = _read_windows_rows()
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not raise
        inventory = MicInventory(
            supported=False,
            note=f"The Windows audio registry could not be read ({type(exc).__name__}: {exc}).",
            source="error",
        )
    else:
        inventory = MicInventory(supported=True, devices=parse_rows(rows), source="mmdevices")
    _cache = (now, inventory)
    return inventory


def startup_line(logger) -> str:
    """Log one line at gateway startup: what a microphone can do on this machine."""
    inventory = capture_inventory(refresh=True)
    fixes = inventory.fixes()
    if inventory.openable:
        logger.info(f"[Gateway] microphone: {inventory.sentence()}")
    else:
        logger.warning(f"[Gateway] microphone: {inventory.sentence()}")
        for fix in fixes[:2]:
            logger.warning(f"[Gateway] microphone fix: {fix}")
    return inventory.line()


def permission_fix(origin: str = "") -> str:
    """The one fix left when the OS has a device but the page still cannot open it."""
    site = f" ({origin})" if origin else ""
    return (
        f"Grant microphone permission: open chrome://settings/content/microphone (Chrome) or "
        f"about:preferences#privacy (Firefox/Edge) and allow this site{site}; also check Windows Settings, "
        "Privacy, Microphone, and that 'Let desktop apps access your microphone' is on."
    )


def failure_line(error_name: str = "", error_message: str = "", inventory: MicInventory | None = None, origin: str = "") -> str:
    """One plain sentence for a ``getUserMedia`` rejection, with the fix.

    The browser's own error names are precise but not useful to a person:
    ``NotFoundError: Requested device not found`` means "no active recording
    endpoint", ``NotAllowedError`` means "permission", ``NotReadableError`` means
    "another app holds the device".
    """
    inventory = inventory or capture_inventory()
    name = str(error_name or "").strip()
    if name == "NotFoundError":
        return f"{inventory.sentence()} {_first_fix(inventory)}"
    if name in ("NotAllowedError", "SecurityError"):
        return "The browser was not allowed to use the microphone, so the device was never opened. " + permission_fix(origin)
    if name in ("NotReadableError", "AbortError"):
        return (
            "A recording device exists but Windows would not hand it over (another app or driver may hold it). "
            "Close other apps that record audio, then try again."
        )
    if name == "OverconstrainedError":
        return "The microphone cannot satisfy the requested settings; this browser will fall back to its defaults."
    detail = f"{name}: {error_message}" if name else (error_message or "the microphone could not open")
    return f"The microphone could not open ({detail}). {_first_fix(inventory)}"


def _first_fix(inventory: MicInventory) -> str:
    fixes = inventory.fixes()
    return fixes[0] if fixes else permission_fix()


__all__ = [
    "ABSENT",
    "ACTIVE",
    "CaptureDevice",
    "DISABLED",
    "MicInventory",
    "UNPLUGGED",
    "capture_inventory",
    "failure_line",
    "kind_of",
    "parse_rows",
    "permission_fix",
    "short_name",
    "startup_line",
    "state_from_raw",
]
