#!/bin/bash
# open-mechanic Cockpit starten (macOS). Doppelklick genügt; Fenster offen lassen, solange du es nutzt.
cd "$(dirname "$0")" || exit 1
if [ ! -x .venv/bin/open-mechanic ]; then
  echo "open-mechanic ist noch nicht eingerichtet - starte die Installation..."
  bash ./Installieren-Mac.command || exit 1
fi
echo "Cockpit startet: http://127.0.0.1:8765  (dieses Fenster schließen = beenden)"
exec ./.venv/bin/open-mechanic serve --open "$@"
