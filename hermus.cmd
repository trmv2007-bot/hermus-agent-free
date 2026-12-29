@echo off
rem Temporary shim: the command is called rover now. Removed in a later release.
echo The name changed: rover is now rover. This alias is temporary - use rover. 1>&2
call "%~dp0rover.cmd" %*
