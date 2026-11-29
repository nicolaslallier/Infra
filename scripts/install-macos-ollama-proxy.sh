#!/usr/bin/env bash
# Puts ollama-metrics in front of the Ollama running on this Mac, so every
# request to <this Mac>:11434 is counted -- whichever machine sends it, and
# without touching any client. Run it ON THE MAC; idempotent.
#
#   before:  clients -> Ollama *:11434
#   after:   clients -> ollama-metrics *:11434 -> Ollama 127.0.0.1:11435
#
# Ollama.app reads OLLAMA_HOST from launchd's user environment, which
# `launchctl setenv` changes but does not keep across a reboot. So the one
# launchd agent this installs runs ollama-metrics-start at every login: it
# re-applies it and, if Ollama holds :11434 (it came up first, or "Expose
# Ollama to the network" was switched back on, which an app update can do),
# turns the toggle off, restarts the app, then execs the proxy. Until Ollama
# has let go of the port the proxy's bind fails and KeepAlive retries it.
#
# Prometheus then scrapes <this Mac>:11434/metrics (job ollama, targets in
# monitoring/prometheus/prometheus.yml).
#
#   ./scripts/install-macos-ollama-proxy.sh
#   ./scripts/install-macos-ollama-proxy.sh --uninstall
set -euo pipefail
cd "$(dirname "$0")/.."

[ "$(uname -s)" = Darwin ] || { echo "Run this on the Mac that runs Ollama." >&2; exit 1; }

LABEL=net.famillelallier.ollama-metrics
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
BIN="$HOME/.local/bin/ollama-metrics"
START="$HOME/.local/bin/ollama-metrics-start"
LOG_DIR="$HOME/Library/Logs"
OLLAMA_ADDR=127.0.0.1:11435
# Same commit the stack's ollama-proxy image is built from.
REF=$(sed -n 's/^OLLAMA_PROXY_REF := //p' Makefile)

# Restarts the app with launchd's current environment. Not `launchctl
# kickstart`: the app's launchd label changed (com.ollama.ollama, then, since
# the Electron app, application.com.electron.ollama.<ids>, a different one at
# every launch), and the old app cancelled a polite `quit app`. Killing the
# app (process "Ollama") stops its server ("ollama"); one left behind is
# killed too. `open` goes through LaunchServices, which hands the app
# launchd's user environment.
restart_ollama() {
  /usr/bin/pkill -x Ollama || true
  local i
  for i in $(seq 1 30); do
    /usr/sbin/lsof -nP -a -c '/^ollama$/' -iTCP:11434 -sTCP:LISTEN >/dev/null || break
    sleep 1
  done
  /usr/bin/pkill -x ollama || true
  /usr/bin/open -g -a Ollama
}
# The app's "Expose Ollama to the network" toggle starts the server with
# OLLAMA_HOST=0.0.0.0 whatever launchd says; the proxy is what exposes it now.
set_expose() {
  sqlite3 "$HOME/Library/Application Support/Ollama/db.sqlite" \
    "update settings set expose=$1 where id=1;"
}

if [ "${1:-}" = --uninstall ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  rm -f "$PLIST" "$START"
  launchctl unsetenv OLLAMA_HOST
  set_expose 1
  restart_ollama
  echo "Removed; Ollama is back on :11434."
  exit 0
fi

command -v go >/dev/null || { echo "Needs Go: brew install go" >&2; exit 1; }
src=$(mktemp -d)
git clone -q https://github.com/nicolaslallier/ollama-metrics.git "$src"
git -C "$src" checkout -q "$REF"
mkdir -p "$(dirname "$BIN")" "$LOG_DIR"
set_expose 0
(cd "$src" && go build -o "$BIN" .)
rm -rf "$src"

# The launchd agent's program: the two functions above, then the check.
# lsof -c /^ollama$/ matches Ollama's server only, not ollama-metrics.
{
  echo '#!/bin/bash'
  echo "# Written by Infra's scripts/install-macos-ollama-proxy.sh; re-run it to change."
  declare -f set_expose restart_ollama
  cat <<START
launchctl setenv OLLAMA_HOST $OLLAMA_ADDR
if /usr/sbin/lsof -nP -a -c '/^ollama\$/' -iTCP:11434 -sTCP:LISTEN >/dev/null; then
  set_expose 0
  restart_ollama
  sleep 5
fi
exec "$BIN"
START
} > "$START"
chmod 755 "$START"

cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$START</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>OLLAMA_HOST</key><string>http://$OLLAMA_ADDR</string>
    <key>PORT</key><string>11434</string>
    <key>OLLAMA_SANITIZE_UTF8_RESPONSE</key><string>false</string>
    <key>OLLAMA_PROMOTE_REASONING_TO_CONTENT</key><string>false</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG_DIR/ollama-metrics.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/ollama-metrics.log</string>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

for _ in $(seq 1 20); do
  curl -sf -m 2 http://localhost:11434/metrics | grep -q '^ollama_loaded_models' && break
  sleep 2
done
echo "Ollama:         $(curl -s -m 2 http://$OLLAMA_ADDR/api/version)"
echo "Proxy :11434:   $(curl -s -m 2 http://localhost:11434/api/version)"
curl -s -m 2 http://localhost:11434/metrics | grep '^ollama_loaded_models' \
  || { echo "Proxy not serving metrics yet; see $LOG_DIR/ollama-metrics.log" >&2; exit 1; }
