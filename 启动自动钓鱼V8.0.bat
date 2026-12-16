@echo off
setlocal
cd /d "%~dp0"
title Fishing Assistant V8.0

echo.
echo Fishing Assistant V8.0 - automatic reel-in
echo Requesting administrator rights. If a UAC prompt appears, choose Yes.
echo The assistant window will open separately.
echo.
echo Why admin: the game runs at High integrity. Windows UIPI silently drops
echo synthetic clicks from a normal-permission process. V8.0 detects this and
echo refuses auto-click unless this program has equal or higher permission.
echo.

powershell -NoProfile -Command "$p = Join-Path (Get-Location) 'auto_fishing_v8_0.py'; Start-Process -FilePath 'py' -ArgumentList @('-3', ([char]34 + $p + [char]34)) -WorkingDirectory (Get-Location).Path -Verb RunAs"
if errorlevel 1 (
  echo.
  echo [ERROR] Administrator launch failed or was cancelled.
  echo Please double-click this BAT again and choose Yes in the UAC prompt.
  echo If Python dependencies are missing, first run the normal-permission BAT once.
  echo.
  pause
)
endlocal
