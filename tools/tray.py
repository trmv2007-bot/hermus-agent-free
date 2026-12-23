"""Rover tray icon — status at a glance, Start/Stop from the taskbar.

Uses only what is already installed: pywin32 (``win32gui``) for the icon
and menu, Pillow to draw it. pystray is *not* required. Everything the menu
does is local: open the room, start/stop the gateway this install owns, or
quit the tray. No network beyond loopback health checks.
"""

from __future__ import annotations

import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8000

WM_TRAY = 0x0400 + 20
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
TPM_RETURNCMD = 0x0100


def _icon(green: bool):
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([8, 8, 56, 56], fill=(12, 24, 40, 255), outline=(79, 246, 254, 255), width=3)
    colour = (52, 224, 140, 255) if green else (245, 109, 109, 255)
    d.ellipse([24, 24, 40, 40], fill=colour)
    return img


def _icon_handle(green: bool):
    import win32gui

    # Shell_NotifyIcon needs an .ico handle; a PNG will not load through
    # LoadImage (that was the first tray crash). Save a small .ico instead.
    img = _icon(green)
    tmp = ROOT / "data" / "tray-icon.ico"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(tmp))
    return win32gui.LoadImage(0, str(tmp), 1, 0, 0, 0x00000010 | 0x00000020)  # LR_LOADFROMFILE|LR_DEFAULTSIZE


def _running() -> bool:
    sys.path.insert(0, str(ROOT))
    from gateway.ports import gateway_status

    running, _line = gateway_status(PORT)
    return running


def _start_gateway() -> None:
    from tools.launcher import _start

    _start()


def _stop_gateway() -> None:
    from tools.launcher import _stop

    _stop()


def main() -> int:
    import win32api
    import win32con
    import win32gui

    hwnd = win32gui.FindWindow("RoverTray", "Rover")
    if hwnd:
        win32gui.SetForegroundWindow(hwnd)
        return 0

    state = {"icon": None, "nid": None}

    def add_icon():
        nid = (
            hwnd,
            0,
            win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
            WM_TRAY,
            state["icon"],
            "Rover — running" if _running() else "Rover — stopped",
        )
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        state["nid"] = nid

    def set_icon():
        if state["nid"] is None:
            add_icon()
            return
        state["icon"] = _icon_handle(_running())
        nid = list(state["nid"])
        nid[4] = state["icon"]
        nid[5] = "Rover — running" if _running() else "Rover — stopped"
        win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, tuple(nid))
        state["nid"] = tuple(nid)

    def menu():
        running = _running()
        hmenu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(hmenu, MF_STRING, 1, "Open room")
        win32gui.AppendMenu(hmenu, MF_STRING, 2, "Stop gateway" if running else "Start gateway")
        win32gui.AppendMenu(hmenu, MF_SEPARATOR, 0, "")
        win32gui.AppendMenu(hmenu, MF_STRING, 3, "Quit tray icon")
        win32gui.SetForegroundWindow(hwnd)
        cmd = win32gui.TrackPopupMenu(hmenu, TPM_RETURNCMD, 0, 0, 0, hwnd, None)
        win32gui.DestroyMenu(hmenu)
        if cmd == 1:
            webbrowser.open(f"http://127.0.0.1:{PORT}/")
        elif cmd == 2:
            (_stop_gateway if running else _start_gateway)()
            set_icon()
        elif cmd == 3:
            win32gui.DestroyWindow(hwnd)

    def wndproc(h, msg, wparam, lparam):
        if msg == WM_TRAY:
            if lparam == WM_LBUTTONUP:
                webbrowser.open(f"http://127.0.0.1:{PORT}/")
            elif lparam == WM_RBUTTONUP:
                menu()
            return 0
        if msg == win32con.WM_DESTROY:
            if state["nid"]:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, state["nid"])
            win32api.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(h, msg, wparam, lparam)

    wc = win32gui.WNDCLASS()
    wc.lpszClassName = "RoverTray"
    wc.lpfnWndProc = wndproc
    wc.hbrBackground = win32con.COLOR_WINDOW
    win32gui.RegisterClass(wc)
    hwnd = win32gui.CreateWindow("RoverTray", "Rover", 0, 0, 0, 0, 0, 0, 0, None, None)

    state["icon"] = _icon_handle(_running())
    add_icon()

    def poll():
        last = None
        while True:
            time.sleep(5)
            current = _running()
            if current != last:
                last = current
                try:
                    set_icon()
                except Exception:
                    pass

    threading.Thread(target=poll, daemon=True).start()
    win32gui.PumpMessages()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
