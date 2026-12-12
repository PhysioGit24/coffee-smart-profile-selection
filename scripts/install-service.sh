#!/usr/bin/env bash
# Install the advisor as a 24/7 systemd *user* service.
#
# A user service (not a system one) because everything it touches lives in the
# user's home: the venv, data/, and the API keys. Lingering is what makes it
# 24/7 — without it a user service stops when the last session ends.
#
# Read-only against the machine by default: the shot watcher only ever GETs.
# Pushing a profile still needs an explicit confirmation in the UI.
#
# Usage:  scripts/install-service.sh [--port 8765] [--machine-host <machine-ip>]
#         scripts/install-service.sh --uninstall
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UNIT_NAME="gaggiuino-advisor.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/$UNIT_NAME"
PORT=8765
MACHINE_HOST=""

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --machine-host) MACHINE_HOST="$2"; shift 2 ;;
    --uninstall)
      systemctl --user disable --now "$UNIT_NAME" 2>/dev/null || true
      rm -f "$UNIT"
      systemctl --user daemon-reload
      echo "Removed $UNIT_NAME. Lingering left enabled — disable with:"
      echo "  loginctl disable-linger $USER"
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ ! -x "$ROOT/.venv/bin/recommend" ]; then
  echo "No .venv found. Run:  python3 -m venv .venv && .venv/bin/pip install -e ." >&2
  exit 1
fi

HOST_ARGS=""
if [ -n "$MACHINE_HOST" ]; then
  HOST_ARGS=" --machine-host $MACHINE_HOST"
fi

mkdir -p "$UNIT_DIR"
cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=Gaggiuino Profile Advisor — web UI and shot capture
Documentation=https://github.com/PhysioGit24/coffee-smart-profile-selection
# The shot watcher tolerates the machine being unreachable (it retries and
# reports why), so this only needs the network to exist, not to be up first.
After=network.target
# Never stop retrying, even if it flaps through a long network outage.
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$ROOT
ExecStart=$ROOT/.venv/bin/recommend serve --host 0.0.0.0 --port $PORT$HOST_ARGS

# Optional: API keys for the photo/scan feature. systemd does not inherit your
# shell environment, so a key exported from ~/.bashrc would NOT reach the
# server. Put it in this file instead (ANTHROPIC_API_KEY=... one per line).
# The leading "-" means "carry on if the file doesn't exist".
EnvironmentFile=-%h/.config/gaggiuino-advisor.env

# 24/7: come back from crashes, and from the machine or router disappearing.
Restart=always
RestartSec=5

# Logs go to the journal: journalctl --user -u gaggiuino-advisor -f
StandardOutput=journal
StandardError=journal
SyslogIdentifier=gaggiuino-advisor

[Install]
WantedBy=default.target
UNIT_EOF

systemctl --user daemon-reload
systemctl --user enable --now "$UNIT_NAME"
# daemon-reload re-reads the unit but leaves a running service on its old
# command line, so re-running this with different options would silently do
# nothing. try-restart applies the new ExecStart (and is a no-op if stopped).
systemctl --user try-restart "$UNIT_NAME"

# Without lingering the service dies at logout and never starts at boot.
if [ "$(loginctl show-user "$USER" --property=Linger --value 2>/dev/null)" != "yes" ]; then
  echo "Enabling lingering so the service survives logout and starts at boot..."
  loginctl enable-linger "$USER" || {
    echo
    echo "Could not enable lingering automatically. Run this yourself:" >&2
    echo "  sudo loginctl enable-linger $USER" >&2
  }
fi

sleep 2
systemctl --user --no-pager status "$UNIT_NAME" | head -6
echo
echo "Web UI:  http://localhost:$PORT"
echo "Logs:    journalctl --user -u gaggiuino-advisor -f"
echo "Stop:    systemctl --user stop gaggiuino-advisor"
