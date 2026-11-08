@echo off
rem open-mechanic einmalig einrichten (Windows). Doppelklick genuegt.
cd /d "%~dp0"
chcp 65001 >nul
echo == open-mechanic Installation ==
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python 3.11 oder neuer fehlt. Bitte von https://www.python.org/downloads/ installieren
  echo und dabei "Add python.exe to PATH" anhaken. Danach diese Datei erneut starten.
  pause
  exit /b 1
)
if not exist .venv ( %PY% -m venv .venv || ( echo Konnte .venv nicht anlegen. & pause & exit /b 1 ) )
.venv\Scripts\python -m pip install --upgrade pip >nul
.venv\Scripts\python -m pip install -e ".[api,ble,mcp]" || ( echo Installation fehlgeschlagen. & pause & exit /b 1 )
if not exist .env (
  copy .env.example .env >nul
  echo Die Datei .env wurde angelegt. Trage dort deinen ANTHROPIC_API_KEY ein.
  start notepad .env
)
echo.
echo Fertig! Ab jetzt startest du open-mechanic mit Doppelklick auf Start-Windows.bat
pause
