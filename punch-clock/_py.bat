@echo off
rem Find Python: prefer the "py" launcher, then "python".
where py >nul 2>nul
if not errorlevel 1 (
  set "PY=py -3"
  exit /b 0
)
where python >nul 2>nul
if not errorlevel 1 (
  set "PY=python"
  exit /b 0
)
echo.
echo [ERROR] Python not found.
echo Please install Python 3 from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during installation.
echo.
pause
exit /b 1
