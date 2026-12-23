@echo off
rem ROVER desktop launcher: open the room, starting the engine only if needed.
rem Deliberately separate from rover.cmd (the CLI launcher) so a shortcut
rem can point here without changing what the CLI does.
setlocal
set "ROOT=%~dp0"
"%ROOT%.venv\Scripts\pythonw.exe" "%ROOT%tools\launcher.py" %*
if errorlevel 1 "%ROOT%.venv\Scripts\python.exe" "%ROOT%tools\launcher.py" %*
