@echo off
rem Temporary shim: the command is called cato now. Removed in a later release.
echo The name changed: hermus is now cato. This alias is temporary - use cato. 1>&2
call "%~dp0cato.cmd" %*
