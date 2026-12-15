@echo off
cd /d "%~dp0"
title Punch Clock - keep this window open
call _py.bat || exit /b 1
%PY% punch.py daemon
pause
