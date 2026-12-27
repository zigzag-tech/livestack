#!/usr/bin/env bash
# Install the separate self-update timer (Linux systemd user) or LaunchAgent (macOS launchd)
# for an ALREADY running Livestack workload worker. Never modifies or restarts the worker
# service itself, and never edits the worker's config file.
#
# Usage:
#   bash install-self-update.sh --config /path/to/worker.json --systemd
#   bash install-self-update.sh --config /path/to/worker.json --launchd [--label io.livestack.worker-self-update]
# Add --dry-run to render into a temporary directory and print paths without loading anything.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CONFIG=""
MODE=""
LABEL="io.livestack.worker-self-update"
PYTHON="/usr/bin/python3"
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG="$2"; shift 2 ;;
    --systemd) MODE="systemd"; shift ;;
    --launchd) MODE="launchd"; shift ;;
    --label) LABEL="$2"; shift 2 ;;
    --python) PYTHON="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ -z "$CONFIG" ] || [ -z "$MODE" ]; then
  echo "--config and (--systemd|--launchd) are required" >&2
  exit 2
fi
if [ ! -f "$CONFIG" ]; then
  echo "worker config not found: $CONFIG" >&2
  exit 1
fi
CONFIG="$(cd "$(dirname "$CONFIG")" && pwd)/$(basename "$CONFIG")"

LIBEXEC="$HOME/.local/libexec/livestack-self-update"
DEST_LAUNCHER="$LIBEXEC/self-update-launcher.py"
if [ "$DRY_RUN" -eq 0 ]; then
  mkdir -p "$LIBEXEC"
  cp "$HERE/self-update-launcher.py" "$DEST_LAUNCHER"
  chmod 0755 "$DEST_LAUNCHER"
fi

if [ "$MODE" = "systemd" ]; then
  UNIT_DIR="$HOME/.config/systemd/user"
  if [ "$DRY_RUN" -eq 1 ]; then UNIT_DIR="$(mktemp -d)"; fi
  mkdir -p "$UNIT_DIR"
  sed -e "s|@PYTHON@|$PYTHON|g" -e "s|@LAUNCHER@|$DEST_LAUNCHER|g" -e "s|@CONFIG@|$CONFIG|g" \
      "$HERE/livestack-worker-self-update.service" > "$UNIT_DIR/livestack-worker-self-update.service"
  cp "$HERE/livestack-worker-self-update.timer" "$UNIT_DIR/livestack-worker-self-update.timer"
  echo "rendered systemd user units into $UNIT_DIR"
  if [ "$DRY_RUN" -eq 0 ]; then
    systemctl --user daemon-reload
    systemctl --user enable --now livestack-worker-self-update.timer
    systemctl --user list-timers livestack-worker-self-update.timer
  fi
else
  AGENTS_DIR="$HOME/Library/LaunchAgents"
  LOG_DIR="$HOME/Library/Logs"
  if [ "$DRY_RUN" -eq 1 ]; then AGENTS_DIR="$(mktemp -d)"; LOG_DIR="$AGENTS_DIR"; fi
  mkdir -p "$AGENTS_DIR" "$LOG_DIR"
  PLIST="$AGENTS_DIR/$LABEL.plist"
  if [ "$DRY_RUN" -eq 1 ]; then DEST_LAUNCHER="$HERE/self-update-launcher.py"; fi
  sed -e "s|@PYTHON@|$PYTHON|g" -e "s|@LAUNCHER@|$DEST_LAUNCHER|g" -e "s|@CONFIG@|$CONFIG|g" \
      -e "s|@LABEL@|$LABEL|g" -e "s|@LOG_OUT@|$LOG_DIR/$LABEL.out.log|g" -e "s|@LOG_ERR@|$LOG_DIR/$LABEL.err.log|g" \
      "$HERE/io.livestack.worker-self-update.plist" > "$PLIST"
  if [ -x /usr/bin/plutil ]; then plutil -lint "$PLIST"; fi
  echo "rendered launchd plist at $PLIST"
  if [ "$DRY_RUN" -eq 0 ]; then
    UID_NUM="$(id -u)"
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$UID_NUM" "$PLIST"
    launchctl print "gui/$UID_NUM/$LABEL" || true
  fi
fi
