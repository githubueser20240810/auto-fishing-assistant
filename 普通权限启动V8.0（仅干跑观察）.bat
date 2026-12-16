@echo off
setlocal
cd /d "%~dp0"
title Fishing Assistant V8.0 (dry-run / normal permissions)

echo.
echo Starting Fishing Assistant V8.0 in NORMAL permissions.
echo This launcher is for dry-run observation, troubleshooting, or installing
echo missing Python packages. It does NOT auto-click when the game runs at
echo higher integrity (V8.0 will show a permission warning and refuse clicks).
echo For real auto reeling, use the main BAT in this folder
echo (the one that requests administrator rights).
echo.

where py >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python launcher "py" was not found.
  echo Install Python 3.10 or newer for Windows 64-bit and enable "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)

py -3 --version
if errorlevel 1 (
  echo [ERROR] Python 3 could not be started.
  echo.
  pause
  exit /b 1
)

py -3 -c "import windows_capture, numpy, PIL, cv2" >nul 2>nul
if errorlevel 1 (
  echo Installing required packages. Keep the network connected...
  py -3 -m pip install -r requirements.txt
  if errorlevel 1 (
    echo [ERROR] Dependency installation failed. Keep this window and send a screenshot.
    echo.
    pause
    exit /b 1
  )
)

echo.
echo Defaults: click immediately when the yellow hook appears (delay 0 ms), hold 100 ms.
echo Auto-click is OFF by default.
py -3 auto_fishing_v8_0.py
if errorlevel 1 (
  echo [ERROR] The assistant exited with an error. Keep this window and send a screenshot.
  echo.
  pause
)
endlocal
