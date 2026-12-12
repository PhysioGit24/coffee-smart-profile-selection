#!/usr/bin/env bash
# Thin wrapper around `recommend sync`.
# See src/advisor/sync.py for the actual implementation.

set -euo pipefail

GAGGIUINO_HOST="${GAGGIUINO_HOST:-gaggiuino.local}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

exec recommend sync --host "$GAGGIUINO_HOST" --data-dir "$SCRIPT_DIR/../data" "$@"
