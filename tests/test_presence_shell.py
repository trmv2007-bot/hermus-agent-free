"""The Electron shell's source contract, because CI has no Electron runtime.

The renderer is exercised in the browser suite. The shell around it is Electron
only: these tests pin the things a real launch proved and a unit test cannot
launch here — the install-scoped profile, the click opening the room, and the
drag remembering its dock.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "presence_app" / "shell"


def _source(name: str) -> str:
    path = SHELL / name
    if path.parent != SHELL or not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def test_the_electron_profile_is_scoped_to_the_install_data_dir():
    main = _source("main.js")
    assert 'app.setPath("userData"' in main
    assert "ROVER_DATA_DIR" in main
    assert "rover_DATA_DIR" in main  # the one-release legacy fallback
    assert main.index('app.setPath("userData"') < main.index("requestSingleInstanceLock")


def test_the_shell_exposes_a_room_click_and_a_persisted_dock():
    main = _source("main.js")
    preload = _source("preload.js")
    assert "presence:open-room" in main and "openRoom" in preload
    assert "presence:save-dock" in main and "saveDock" in preload
    assert "presence:character" in main and "character" in preload
    assert "dock.json" in main
    assert "startCursorWatch" in main and "getCursorScreenPoint" in main


def test_the_renderer_drags_the_character_and_clicks_it():
    renderer = (ROOT / "gateway" / "static" / "presence" / "app.js").read_text(encoding="utf-8")
    assert "pointerdown" in renderer
    assert "pointermove" in renderer
    assert "pointerup" in renderer
    assert "shell.saveDock?.(" in renderer
    assert "shell.openRoom?.(" in renderer
    assert "shell.character?.(" in renderer
    assert "publishCharacter" in renderer
    assert "customDock" in renderer


def test_the_overlay_window_stays_hidden_until_the_renderer_asks_for_it():
    main = _source("main.js")
    renderer = (ROOT / "gateway" / "static" / "presence" / "app.js").read_text(encoding="utf-8")
    bridge = (ROOT / "presence_app" / "bridge.py").read_text(encoding="utf-8")
    assert "ready-to-show" not in main, "the shell never pops the window on launch"
    assert "show: false" in main
    assert "presence:hide" in main and "presence:show" in main
    assert "visible: false" in renderer, "the renderer starts hidden like the window"
    assert "if (PINNED) {\n      state.visible = true;\n      shell?.show?.();" in renderer, "pinned demo pages show themselves"
    assert "self._visible = False" in bridge, "the bridge starts hidden"


def test_the_launch_passes_the_install_data_dir_to_the_shell(monkeypatch, tmp_path):
    from presence_app import shell as shell_mod

    captured: dict = {}

    class _Proc:
        pid = 4242

    monkeypatch.delenv("ROVER_DATA_DIR", raising=False)
    monkeypatch.setattr(shell_mod, "electron_binary", lambda: tmp_path / "electron.exe")
    monkeypatch.setattr(shell_mod, "write_pid", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        shell_mod.subprocess,
        "Popen",
        lambda cmd, **kwargs: captured.update({"cmd": cmd, **kwargs}) or _Proc(),
    )

    result = shell_mod.launch_shell("http://127.0.0.1:8643/presence/overlay")

    assert result == {"ok": True, "pid": 4242, "url": "http://127.0.0.1:8643/presence/overlay"}
    assert captured["env"]["ROVER_PRESENCE_URL"] == "http://127.0.0.1:8643/presence/overlay"
    assert captured["env"]["ROVER_DATA_DIR"] == str(shell_mod.config.data_dir)
