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
#
# ETH- en SOL-bot (dezelfde drie agents, eigen config/database/dashboard op poort 8051 / 8052):
#   ./scripts/install_macos.sh --eth            (en --eth --stop / --eth --uninstall)
#   ./scripts/install_macos.sh --sol            (en --sol --stop / --sol --uninstall)
set -euo pipefail

INSTANCE="btc"
ARGS=()
for a in "$@"; do
  case "$a" in
    --eth) INSTANCE="eth" ;;
    --sol) INSTANCE="sol" ;;
    *) ARGS+=("$a") ;;
  esac
done
set -- "${ARGS[@]+"${ARGS[@]}"}"
if [[ "$INSTANCE" == "eth" ]]; then
  LABEL="com.tradingagent.eth"; CONFIG="config-eth.yaml"; EXAMPLE="config-eth.example.yaml"
  DATA="data-eth"; PORT=8051; NAME="ETH-bot"
elif [[ "$INSTANCE" == "sol" ]]; then
  LABEL="com.tradingagent.sol"; CONFIG="config-sol.yaml"; EXAMPLE="config-sol.example.yaml"
  DATA="data-sol"; PORT=8052; NAME="SOL-bot"
else
  LABEL="com.tradingagent.bot"; CONFIG="config.yaml"; EXAMPLE="config.example.yaml"
  DATA="data"; PORT=8050; NAME="Bot"
fi
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"

if [[ "${1:-}" == "--stop" || "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null || true
  echo "$NAME gestopt."
  if [[ "$1" == "--uninstall" ]]; then rm -f "$PLIST"; echo "Dienst verwijderd ($DATA/ blijft bewaard)."; fi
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
[[ -f "$CONFIG" ]] || cp "$EXAMPLE" "$CONFIG"
# ETH/SOL: klopt de munt in de config? (bv. een config-eth.yaml die per ongeluk alleen een stukje bevat)
if [[ "$INSTANCE" != "btc" ]]; then
  WANT="$(echo "$INSTANCE" | tr '[:lower:]' '[:upper:]')/USDT"
  if ! grep -Eq "^[[:space:]]*symbol:[[:space:]]*$WANT" "$CONFIG"; then
    BAK="$CONFIG.bak.$(date +%s)"
    mv "$CONFIG" "$BAK"
    cp "$EXAMPLE" "$CONFIG"
    echo "⚠️  $CONFIG had geen $WANT-symbool: opnieuw aangemaakt uit $EXAMPLE (oude versie: $BAK)"
  fi
fi
mkdir -p "$DATA"
if [[ -n "${1:-}" ]]; then
  SRC="${1/#\~/$HOME}"
  for f in trading.db strategy_params.json; do
    if [[ -f "$SRC/$f" ]]; then
      [[ -f "$DATA/$f" ]] && cp "$DATA/$f" "$DATA/$f.bak.$(date +%s)"
      cp "$SRC/$f" "$DATA/$f"; echo "Overgenomen: $f"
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
    <string>--config</string><string>$REPO/$CONFIG</string>
    <string>run</string><string>--dashboard</string><string>--port</string><string>$PORT</string>
    <string>--logfile</string><string>$REPO/$DATA/bot.log</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$REPO/$DATA/launchd.out</string>
  <key>StandardErrorPath</key><string>$REPO/$DATA/launchd.err</string>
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
# niet via 'launchctl list | grep -q': grep stopt bij de eerste treffer, launchctl krijgt dan SIGPIPE en met
# pipefail telt dat als mislukt -> valse waarschuwing terwijl de dienst gewoon draait
if launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -Eq "state = (running|active)"; then
  echo ""
  echo "✅ $NAME draait als achtergronddienst (modus: zie $CONFIG)."
  echo "   Dashboard:  http://localhost:$PORT"
  echo "   Logboek:    tail -f $REPO/$DATA/bot.log"
  echo "   Stoppen:    ./scripts/install_macos.sh $([[ $INSTANCE != btc ]] && echo "--$INSTANCE ")--stop"
else
  echo "⚠️  De dienst lijkt niet te draaien. Laatste regels van $DATA/launchd.err en het logboek:"
  tail -n 15 "$DATA/launchd.err" 2>/dev/null || echo "   (geen $DATA/launchd.err)"
  tail -n 5 "$DATA/bot.log" 2>/dev/null || true
  launchctl print "$DOMAIN/$LABEL" 2>&1 | grep -E "state|last exit|runs" | head -5 || true
fi
