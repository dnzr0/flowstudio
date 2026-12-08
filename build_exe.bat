@echo off
rem Builds FlowStudio.exe on your PC. Run it once (double-click). It needs Python; the finished .exe does not.
cd /d "%~dp0"
title Building FlowStudio.exe

where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install it from https://www.python.org/downloads/ and TICK "Add python.exe to PATH".
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating a private Python environment...
  python -m venv .venv
  if errorlevel 1 goto fail
)
call ".venv\Scripts\activate.bat"

echo Installing the build tools. This takes a few minutes the first time...
python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto fail

echo Building the program. This takes several minutes, please wait...
python -m PyInstaller --noconfirm --clean --onefile --windowed --name FlowStudio --collect-all playwright --collect-all imageio_ffmpeg app.py
if errorlevel 1 goto fail

copy /y "dist\FlowStudio.exe" "FlowStudio.exe" >nul
echo.
echo ================================================
echo  Done. FlowStudio.exe is in this folder.
echo  Double-click it to start. Google Chrome or Edge must be installed.
echo ================================================
pause
exit /b 0

:fail
echo.
echo Something went wrong. Copy the text above and send it for help.
pause
exit /b 1
