#!/bin/bash
# open-mechanic einmalig einrichten (macOS). Doppelklick genügt.
cd "$(dirname "$0")" || exit 1
echo "== open-mechanic Installation =="

PY=""
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    PY="$candidate"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.11 oder neuer fehlt."
  echo "Installieren mit Homebrew:  brew install python@3.12"
  echo "oder von https://www.python.org/downloads/ und dieses Fenster erneut starten."
  read -r -p "Enter zum Schließen..." _; exit 1
fi
echo "Verwende $($PY --version)"

if [ ! -d .venv ]; then
  "$PY" -m venv .venv || { echo "Konnte .venv nicht anlegen."; read -r -p "Enter..." _; exit 1; }
fi
./.venv/bin/python -m pip install --upgrade pip >/dev/null
./.venv/bin/python -m pip install -e ".[api,ble,mcp]" || { echo "Installation fehlgeschlagen."; read -r -p "Enter..." _; exit 1; }

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Die Datei .env wurde angelegt. Trage dort deinen ANTHROPIC_API_KEY ein (öffnet sich gleich)."
  open -e .env 2>/dev/null || true
fi

echo
echo "Fertig! Ab jetzt startest du open-mechanic mit Doppelklick auf  Start-Mac.command"
read -r -p "Enter zum Schließen..." _
