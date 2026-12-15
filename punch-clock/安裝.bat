@echo off
cd /d "%~dp0"
call _py.bat || exit /b 1
echo Installing required packages...
%PY% -m pip install --upgrade pip
%PY% -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo [ERROR] Package install failed. If the network needs a proxy, ask IT, or run:
  echo   %PY% -m pip install --proxy http://PROXY:PORT -r requirements.txt
  pause
  exit /b 1
)
%PY% punch.py init
pause
