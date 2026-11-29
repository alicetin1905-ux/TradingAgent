#!/bin/bash
# Installeert de TradingAgent op macOS als achtergronddienst (launchd):
#   - start automatisch bij het opstarten / inloggen
#   - herstart zichzelf na een crash
#   - houdt de Mac wakker zolang de bot draait (caffeinate)
#
# Gebruik (vanuit de map van de repository):
#   ./scripts/install_macos.sh                      # nieuwe start
#   ./scripts/install_macos.sh ~/Downloads          # handelsgeschiedenis overnemen
#                                                   # (trading.db + strategy_params.json in die map)
# Stoppen:      ./scripts/install_macos.sh --stop
# Verwijderen:  ./scripts/install_macos.sh --uninstall
set -euo pipefail

LABEL="com.tradingagent.bot"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"

if [[ "${1:-}" == "--stop" || "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null || true
  echo "Bot gestopt."
  if [[ "$1" == "--uninstall" ]]; then rm -f "$PLIST"; echo "Dienst verwijderd (data/ blijft bewaard)."; fi
  exit 0
fi

# 1. Python 3.10 of nieuwer zoeken (de macOS-standaard 3.9 is te oud)
PY=""
for c in python3.14 /Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    PY="$(command -v "$c")"; break
  fi
done
if [[ -z "$PY" ]]; then
  echo "Python 3.10+ niet gevonden. Installeer het met:  brew install python@3.12   (https://brew.sh)"
  exit 1
fi
echo "Python: $PY ($("$PY" --version))"

# 2. Virtuele omgeving + pakketten
[[ -d .venv ]] || "$PY" -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
echo "Pakketten geïnstalleerd."

# 3. Config en data
[[ -f config.yaml ]] || cp config.example.yaml config.yaml
mkdir -p data
if [[ -n "${1:-}" ]]; then
  SRC="${1/#\~/$HOME}"
  for f in trading.db strategy_params.json; do
    if [[ -f "$SRC/$f" ]]; then
      [[ -f "data/$f" ]] && cp "data/$f" "data/$f.bak.$(date +%s)"
      cp "$SRC/$f" "data/$f"; echo "Overgenomen: $f"
    fi
  done
fi

# 4. Snelle controle
.venv/bin/python -m pytest -q tests 2>/dev/null | tail -1 || true

# 5. launchd-dienst
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string><string>-s</string>
    <string>$REPO/.venv/bin/python</string><string>-m</string><string>tradingagent</string>
    <string>run</string><string>--dashboard</string><string>--logfile</string><string>$REPO/data/bot.log</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$REPO/data/launchd.out</string>
  <key>StandardErrorPath</key><string>$REPO/data/launchd.err</string>
</dict>
</plist>
PL
DOMAIN="gui/$(id -u)"
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
# bootout stopt de oude bot op de achtergrond: wachten tot hij echt weg is, anders faalt
# de nieuwe start met "Load failed: 5: Input/output error"
for _ in $(seq 1 20); do
  launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
  sleep 1
done
STARTED=0
for attempt in 1 2 3 4 5; do
  if launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null; then STARTED=1; break; fi
  if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then   # stond toch nog geladen: herstarten
    launchctl kickstart -k "$DOMAIN/$LABEL" 2>/dev/null && { STARTED=1; break; }
  fi
  sleep 3
done
[ "$STARTED" = 1 ] || launchctl load "$PLIST" 2>/dev/null || true
sleep 5
if launchctl list | grep -q "$LABEL"; then
  echo ""
  echo "✅ Bot draait als achtergronddienst (paper-modus, zie config.yaml)."
  echo "   Dashboard:  http://localhost:8050"
  echo "   Logboek:    tail -f $REPO/data/bot.log"
  echo "   Stoppen:    ./scripts/install_macos.sh --stop"
else
  echo "⚠️  De dienst lijkt niet te draaien. Kijk in data/launchd.err"
fi
