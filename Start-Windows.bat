@echo off
rem open-mechanic Cockpit starten (Windows). Fenster offen lassen, solange du es nutzt.
cd /d "%~dp0"
chcp 65001 >nul
if not exist .venv\Scripts\open-mechanic.exe (
  echo open-mechanic ist noch nicht eingerichtet - starte die Installation...
  call Installieren-Windows.bat || exit /b 1
)
echo Cockpit startet: http://127.0.0.1:8765  (dieses Fenster schliessen = beenden)
.venv\Scripts\open-mechanic.exe serve --open %*
