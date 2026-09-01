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

    # HTTPS cert for code-server so Jupyter/Markdown webviews render over the LAN
    # (they need a trusted secure context). Prefer a cert from install.sh's mkcert
    # CA; else issue one if mkcert is already installed; else fall back to a
    # self-signed openssl cert. Linux-only: code-server serves these workspaces on
    # the Pi, and Git Bash on Windows mangles the openssl -subj argument.
    if [[ "$(uname -s)" == "Linux" ]]; then
      CERT_DIR="$HOME/.config/workspace-manager"
      _cert="$CERT_DIR/code-server.crt"; _key="$CERT_DIR/code-server.key"
      if [[ ! -f "$_cert" || ! -f "$_key" ]]; then
        HOST_SHORT="$(hostname -s 2>/dev/null || hostname)"
        LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
        mkdir -p "$CERT_DIR"
        if command -v mkcert &>/dev/null; then
          mkcert -install >/dev/null 2>&1 || true
          _names=(localhost 127.0.0.1 "$HOST_SHORT" "${HOST_SHORT}.local")
          [[ -n "$LAN_IP" ]] && _names+=("$LAN_IP")
          mkcert -cert-file "$_cert" -key-file "$_key" "${_names[@]}" >/dev/null 2>&1 \
            && chmod 600 "$_key" || true
        elif command -v openssl &>/dev/null; then
          SAN="DNS:localhost,DNS:${HOST_SHORT},DNS:${HOST_SHORT}.local,IP:127.0.0.1"
          [[ -n "$LAN_IP" ]] && SAN="${SAN},IP:${LAN_IP}"
          if openssl req -x509 -newkey rsa:2048 -nodes \
               -keyout "$_key" -out "$_cert" -days 3650 \
               -subj "/CN=${HOST_SHORT}.local" \
               -addext "subjectAltName=${SAN}" 2>/dev/null; then
            chmod 600 "$_key"
          fi
        fi
      fi
      if [[ -f "$_cert" && -f "$_key" ]]; then
        export CODE_SERVER_CERT="$_cert" CODE_SERVER_CERT_KEY="$_key"
      fi
    fi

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
