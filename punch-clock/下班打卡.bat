@echo off
cd /d "%~dp0"
call _py.bat || exit /b 1
%PY% punch.py run --punch out
pause
