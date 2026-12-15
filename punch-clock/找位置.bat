@echo off
cd /d "%~dp0"
call _py.bat || exit /b 1
%PY% punch.py pick
pause
