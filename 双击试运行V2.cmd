@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch-v2.ps1"
if errorlevel 1 (
  echo.
  echo V2 startup failed. See the message above.
  pause
)
endlocal
