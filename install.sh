#!/usr/bin/env bash
# install.sh — Manage the Workspace Manager systemd service.
#
# Usage:
#   sudo bash install.sh            — install deps + write service + start
#   sudo bash install.sh start      — start  the service
#   sudo bash install.sh stop       — stop   the service
#   sudo bash install.sh restart    — restart the service
#   sudo bash install.sh status     — show service status
#   sudo bash install.sh logs       — tail live logs
#   sudo bash install.sh uninstall  — stop + disable + remove service file
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="workspace-manager"

: "${PORT:=3000}"
: "${BASE_PORT:=8090}"
: "${CODE_SERVER_BIN:=code-server}"
# System dashboard controls (reboot/shutdown/kill/service). Set to 0 to disable.
: "${ENABLE_SYSTEM_CONTROLS:=1}"

# ---------------------------------------------------------------------------
# Sub-commands that don't need root / Python / deps
# ---------------------------------------------------------------------------
_require_systemctl() {
  if ! command -v systemctl &>/dev/null; then
    echo "Error: systemctl not found." >&2; exit 1
  fi
}

_require_root() {
  if [[ $EUID -ne 0 ]]; then
    echo "Error: this command must be run as root.  Try: sudo bash install.sh $1" >&2
    exit 1
  fi
}

case "${1:-install}" in
  start)
    _require_systemctl
    systemctl start "$SERVICE_NAME"
    echo "Started $SERVICE_NAME."
    exit 0 ;;

  stop)
    _require_systemctl
    systemctl stop "$SERVICE_NAME"
    echo "Stopped $SERVICE_NAME."
    exit 0 ;;

  restart)
    _require_systemctl
    systemctl restart "$SERVICE_NAME"
    echo "Restarted $SERVICE_NAME."
    exit 0 ;;

  status)
    _require_systemctl
    systemctl status "$SERVICE_NAME"
    exit 0 ;;

  logs)
    _require_systemctl
    journalctl -u "$SERVICE_NAME" -f
    exit 0 ;;

  uninstall)
    _require_systemctl
    _require_root "uninstall"
    systemctl stop    "$SERVICE_NAME" 2>/dev/null || true
    systemctl disable "$SERVICE_NAME" 2>/dev/null || true
    rm -f "/etc/systemd/system/${SERVICE_NAME}.service"
    systemctl daemon-reload
    echo "Uninstalled $SERVICE_NAME."
    exit 0 ;;

  install) ;;  # fall through to install logic below

  *)
    echo "Usage: sudo bash install.sh {install|start|stop|restart|status|logs|uninstall}" >&2
    exit 1 ;;
esac

# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------

# Resolve the real user (in case of sudo)
REAL_USER="${SUDO_USER:-$USER}"
REAL_HOME=$(getent passwd "$REAL_USER" | cut -d: -f6 2>/dev/null || echo "$HOME")
WORKSPACES_DIR="${WORKSPACES_DIR:-$REAL_HOME/workspaces}"

PYTHON="$(command -v python3 || true)"
if [[ -z "$PYTHON" ]]; then
  echo "Error: python3 not found. Install it with: sudo apt install python3 python3-pip" >&2
  exit 1
fi

chmod +x "$SCRIPT_DIR/start.sh"

# -- systemd ------------------------------------------------------------------
if ! command -v systemctl &>/dev/null; then
  echo ""
  echo "systemd not found — skipping service installation."
  echo "Run manually:  cd $SCRIPT_DIR && ./start.sh"
  exit 0
fi

SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

if [[ $EUID -ne 0 ]]; then
  echo ""
  echo "Note: not running as root — skipping systemd service installation."
  echo "Re-run with sudo to install the service:  sudo bash install.sh"
  echo "Run manually:  cd $SCRIPT_DIR && ./start.sh"
  exit 0
fi

echo "==> Writing systemd service to $SERVICE_FILE"

# Resolve pip --user bin path
USER_BIN=$(sudo -u "$REAL_USER" "$PYTHON" -m site --user-base)/bin

cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Workspace Manager (code-server orchestrator)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${REAL_USER}
WorkingDirectory=${SCRIPT_DIR}
Environment=PORT=${PORT}
Environment=BASE_PORT=${BASE_PORT}
Environment=WORKSPACES_DIR=${WORKSPACES_DIR}
Environment=CODE_SERVER_BIN=${CODE_SERVER_BIN}
Environment=ENABLE_SYSTEM_CONTROLS=${ENABLE_SYSTEM_CONTROLS}
Environment=PATH=${USER_BIN}:/usr/local/bin:/usr/bin:/bin
ExecStart=${PYTHON} ${SCRIPT_DIR}/main.py
Restart=on-failure
RestartSec=5
TimeoutStopSec=15
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# Stop any manually started instance (start.sh) before starting the service
PID_FILE="$SCRIPT_DIR/.manager.pid"
if [[ -f "$PID_FILE" ]]; then
  pid=$(cat "$PID_FILE" 2>/dev/null || echo "")
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "==> Stopping manually started instance (PID $pid)…"
    kill "$pid" 2>/dev/null || true
    sleep 2
  fi
  rm -f "$PID_FILE"
fi

# Kill any orphaned code-server processes on workspace ports
if command -v fuser &>/dev/null; then
  for p in $(seq "$BASE_PORT" "$((BASE_PORT + 100))"); do
    fuser -k "$p/tcp" 2>/dev/null || true
  done
fi

systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

IP=$(hostname -I | awk '{print $1}')
echo ""
echo "✓ Workspace Manager installed and started!"
echo ""
echo "  Open in browser: http://${IP}:${PORT}"
echo ""
echo "  Manage the service:"
echo "    sudo bash install.sh start"
echo "    sudo bash install.sh stop"
echo "    sudo bash install.sh restart"
echo "    sudo bash install.sh status"
echo "    sudo bash install.sh logs"
echo "    sudo bash install.sh uninstall"

# The service runs as ${REAL_USER} (not root), so the dashboard's Reboot /
# Shutdown / restart-service buttons need privilege to actually take effect.
# Grant just those actions with a polkit rule (recommended, least-privilege):
#
#   sudo tee /etc/polkit-1/rules.d/50-workspace-manager.rules >/dev/null <<'RULE'
#   polkit.addRule(function(action, subject) {
#       if (subject.user !== "${REAL_USER}") return;
#       if (action.id === "org.freedesktop.login1.reboot" ||
#           action.id === "org.freedesktop.login1.power-off" ||
#           action.id === "org.freedesktop.systemd1.manage-units") {
#           return polkit.Result.YES;
#       }
#   });
#   RULE
#
# Without it, those buttons return a clear "permission denied" message instead
# of acting. To ship a read-only dashboard, reinstall with ENABLE_SYSTEM_CONTROLS=0.
if [[ "$ENABLE_SYSTEM_CONTROLS" != "0" ]]; then
  echo ""
  echo "  Note: Reboot/Shutdown/service controls are ENABLED but need privilege"
  echo "        to work as user '${REAL_USER}'. See the polkit rule in install.sh,"
  echo "        or reinstall with ENABLE_SYSTEM_CONTROLS=0 for a read-only dashboard."
fi
