#!/usr/bin/env bash
# Quick-start / stop the Workspace Manager without installing as a service.
# Usage:
#   ./start.sh           — start (foreground)
#   ./start.sh stop      — stop a running instance
#   ./start.sh status    — show running status
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$SCRIPT_DIR/.manager.pid"

: "${PORT:=3000}"
: "${WORKSPACES_DIR:=$HOME/workspaces}"
: "${BASE_PORT:=8090}"
: "${CODE_SERVER_BIN:=code-server}"

_is_running() {
  [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

case "${1:-start}" in
  stop)
    if _is_running; then
      pid=$(cat "$PID_FILE")
      kill "$pid"
      rm -f "$PID_FILE"
      echo "Workspace Manager stopped (PID $pid)."
    else
      echo "Workspace Manager is not running."
      rm -f "$PID_FILE" 2>/dev/null || true
    fi
    ;;

  status)
    if _is_running; then
      echo "Running  (PID $(cat "$PID_FILE"), port $PORT)"
    else
      echo "Not running."
    fi
    ;;

  start)
    if _is_running; then
      echo "Already running (PID $(cat "$PID_FILE")). Use './start.sh stop' first."
      exit 1
    fi

    cd "$SCRIPT_DIR"
    mkdir -p "$WORKSPACES_DIR"

    echo "Starting Workspace Manager on http://0.0.0.0:${PORT}"
    echo "Workspaces directory : $WORKSPACES_DIR"
    echo "code-server ports    : $BASE_PORT - $((BASE_PORT + 100))"
    echo ""

    # Write PID before exec so stop/status can find this process.
    echo $$ > "$PID_FILE"
    exec python3 main.py
    ;;

  *)
    echo "Usage: $0 {start|stop|status}" >&2
    exit 1
    ;;
esac
