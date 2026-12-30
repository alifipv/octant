@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if not errorlevel 1 (
  python -m octant.server %*
  goto :done
)

where py >nul 2>nul
if not errorlevel 1 (
  py -3 -m octant.server %*
  goto :done
)

echo.
echo Python 3.10 or newer was not found on PATH.
echo Install Python from https://www.python.org/downloads/ and run this file again.
echo.
pause
exit /b 1

:done
exit /b %errorlevel%
