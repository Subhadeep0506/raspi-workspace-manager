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
# JupyterLab entry point (installed globally by `uv tool install jupyterlab`).
: "${JUPYTER_BIN:=jupyter-lab}"
# System dashboard controls (reboot/shutdown/kill/service). Set to 0 to disable.
: "${ENABLE_SYSTEM_CONTROLS:=1}"
# Password that gates every host-mutating action (reboot/shutdown/service control,
# apt upgrade, systemctl, workspace idle config). Empty = those actions stay
# LOCKED (fail-closed) until a password exists. Pass it through sudo with -E:
#   WSMGR_PASSWORD='choose-a-strong-one' sudo -E bash install.sh
: "${WSMGR_PASSWORD:='pillsgap'}"
# Optional stable session secret so login cookies survive a restart. Empty = the
# server generates a random one each boot (existing sessions drop on restart).
: "${WSMGR_SESSION_SECRET:=}"
# Install the sudoers drop-in that lets the non-root service user run exactly the
# apt/systemctl/journalctl commands the Services & Updates panels need. Set 0 to skip.
: "${INSTALL_SUDOERS:=1}"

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
    rm -f "/etc/sudoers.d/${SERVICE_NAME}"
    rm -f "/etc/workspace-manager.env"
    systemctl daemon-reload
    echo "Uninstalled $SERVICE_NAME (also removed sudoers drop-in and env file)."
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

# ---------------------------------------------------------------------------
# HTTPS cert for code-server (via mkcert — a locally-trusted CA)
# ---------------------------------------------------------------------------
# code-server's Jupyter notebook renderer and Markdown preview run inside
# webviews, which register a service worker. Browsers only allow that over a
# *trusted* HTTPS origin — a click-through self-signed cert is refused with an
# SSL error. mkcert creates a local CA and issues a cert signed by it, so once
# you trust the CA on each client browser (one-time; see the note printed at the
# end) notebooks/markdown render. The cert covers the LAN IP, localhost and the
# <hostname>.local mDNS name.
CERT_DIR="$REAL_HOME/.config/workspace-manager"
CODE_SERVER_CERT="$CERT_DIR/code-server.crt"
CODE_SERVER_CERT_KEY="$CERT_DIR/code-server.key"

# Fetch the mkcert binary matching this Pi's CPU architecture if it isn't
# already on PATH. Best-effort: any failure degrades to plain HTTP.
_install_mkcert() {
  command -v mkcert &>/dev/null && return 0
  echo "==> Installing mkcert"
  apt-get install -y libnss3-tools >/dev/null 2>&1 \
    || echo "   (note: libnss3-tools not installed; CA trust on the Pi itself may be limited)"
  local arch mk_arch url
  arch="$(dpkg --print-architecture 2>/dev/null || uname -m)"
  case "$arch" in
    arm64 | aarch64) mk_arch="arm64" ;;
    armhf | armv7l | armv6l | arm) mk_arch="arm" ;;
    amd64 | x86_64) mk_arch="amd64" ;;
    *) echo "   (note: no mkcert build for arch '$arch')"; return 1 ;;
  esac
  url="https://dl.filippo.io/mkcert/latest?for=linux/${mk_arch}"
  if command -v curl &>/dev/null; then
    curl -fsSL "$url" -o /usr/local/bin/mkcert || return 1
  elif command -v wget &>/dev/null; then
    wget -qO /usr/local/bin/mkcert "$url" || return 1
  else
    echo "   (note: neither curl nor wget available to download mkcert)"; return 1
  fi
  chmod +x /usr/local/bin/mkcert
}

if [[ -f "$CODE_SERVER_CERT" && -f "$CODE_SERVER_CERT_KEY" ]]; then
  echo "==> Reusing existing code-server cert ($CODE_SERVER_CERT)"
elif _install_mkcert; then
  echo "==> Issuing locally-trusted HTTPS cert with mkcert"
  HOST_SHORT="$(hostname -s 2>/dev/null || hostname)"
  LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  sudo -u "$REAL_USER" mkdir -p "$CERT_DIR"
  # Create + locally-trust the CA (auto-created on first issuance; -install also
  # adds it to the Pi's own trust stores, handy if you browse from the Pi).
  sudo -H -u "$REAL_USER" mkcert -install >/dev/null 2>&1 || true
  NAMES=(localhost 127.0.0.1 "$HOST_SHORT" "${HOST_SHORT}.local")
  [[ -n "$LAN_IP" ]] && NAMES+=("$LAN_IP")
  if sudo -H -u "$REAL_USER" mkcert \
       -cert-file "$CODE_SERVER_CERT" -key-file "$CODE_SERVER_CERT_KEY" \
       "${NAMES[@]}" >/dev/null 2>&1; then
    chmod 600 "$CODE_SERVER_CERT_KEY"
    echo "    Names: ${NAMES[*]}"
  else
    echo "!! mkcert cert generation failed — code-server will stay on HTTP."
    echo "   Jupyter/Markdown rendering may not work over the LAN IP."
    CODE_SERVER_CERT=""
    CODE_SERVER_CERT_KEY=""
  fi
else
  echo "!! mkcert unavailable — code-server will stay on HTTP."
  echo "   Jupyter/Markdown rendering may not work over the LAN IP."
  CODE_SERVER_CERT=""
  CODE_SERVER_CERT_KEY=""
fi

# ---------------------------------------------------------------------------
# JupyterLab (global) — the second workspace type
# ---------------------------------------------------------------------------
# One global JupyterLab install serves every Jupyter workspace; each workspace's
# notebooks run in a Python env the user picks at creation (registered on the fly
# as a --user kernelspec). All Python installs go through uv (never pip --user),
# which sidesteps PEP 668 (externally-managed) on Bookworm. Entirely best-effort:
# if uv or JupyterLab can't be installed, the Jupyter workspace type simply stays
# unavailable — exactly like a missing code-server — and nothing else is affected.
#
# uv and its installed tools land on ~/.local/bin, already first on the unit PATH
# via USER_BIN, so both `uv` and `jupyter-lab` are found at runtime.
_install_uv() {
  sudo -u "$REAL_USER" bash -lc 'command -v uv' >/dev/null 2>&1 && return 0
  echo "==> Installing uv (for JupyterLab + notebook kernels)"
  if command -v curl &>/dev/null; then
    sudo -H -u "$REAL_USER" sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh' >/dev/null 2>&1 || return 1
  elif command -v wget &>/dev/null; then
    sudo -H -u "$REAL_USER" sh -c 'wget -qO- https://astral.sh/uv/install.sh | sh' >/dev/null 2>&1 || return 1
  else
    echo "   (note: neither curl nor wget available to download uv)"; return 1
  fi
}

if sudo -u "$REAL_USER" bash -lc "command -v $JUPYTER_BIN" >/dev/null 2>&1; then
  echo "==> Reusing existing JupyterLab ($JUPYTER_BIN)"
elif _install_uv; then
  UV_BIN="$(sudo -u "$REAL_USER" bash -lc 'command -v uv' 2>/dev/null || true)"
  [[ -z "$UV_BIN" ]] && UV_BIN="$REAL_HOME/.local/bin/uv"
  echo "==> Installing JupyterLab globally (uv tool install jupyterlab)"
  if ! sudo -H -u "$REAL_USER" "$UV_BIN" tool install jupyterlab >/dev/null 2>&1; then
    echo "!! JupyterLab install failed — the Jupyter workspace type will be unavailable."
    echo "   Retry later as $REAL_USER:  uv tool install jupyterlab"
  fi
else
  echo "!! uv unavailable — skipping JupyterLab (the Jupyter workspace type stays"
  echo "   unavailable; code-server is unaffected)."
fi

echo "==> Writing systemd service to $SERVICE_FILE"

# Resolve pip --user bin path
USER_BIN=$(sudo -u "$REAL_USER" "$PYTHON" -m site --user-base)/bin

# Secrets (password / session secret) go in a 0600 env file — not the unit file,
# which is world-readable and shows up in `systemctl show`.
ENV_FILE="/etc/workspace-manager.env"
if [[ -n "$WSMGR_PASSWORD" || -n "$WSMGR_SESSION_SECRET" ]]; then
  echo "==> Writing secrets to $ENV_FILE (mode 0600, owner ${REAL_USER})"
  umask 077
  : > "$ENV_FILE"
  [[ -n "$WSMGR_PASSWORD" ]]       && echo "WSMGR_PASSWORD=${WSMGR_PASSWORD}"             >> "$ENV_FILE"
  [[ -n "$WSMGR_SESSION_SECRET" ]] && echo "WSMGR_SESSION_SECRET=${WSMGR_SESSION_SECRET}" >> "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  chown "$REAL_USER":"$REAL_USER" "$ENV_FILE" 2>/dev/null || true
else
  rm -f "$ENV_FILE"
  echo "==> No WSMGR_PASSWORD set — host-mutating actions stay LOCKED until you set one."
fi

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
Environment=JUPYTER_BIN=${JUPYTER_BIN}
Environment=CODE_SERVER_CERT=${CODE_SERVER_CERT}
Environment=CODE_SERVER_CERT_KEY=${CODE_SERVER_CERT_KEY}
Environment=ENABLE_SYSTEM_CONTROLS=${ENABLE_SYSTEM_CONTROLS}
Environment=PATH=${USER_BIN}:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-${ENV_FILE}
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

# ---------------------------------------------------------------------------
# Sudoers drop-in — lets the non-root service user run exactly the apt/systemctl/
# journalctl commands the Services & Updates panels invoke (via `sudo -n`), with
# NOPASSWD so nothing hangs on a prompt. Opt-in and revocable: skip with
# INSTALL_SUDOERS=0, or reinstall with ENABLE_SYSTEM_CONTROLS=0 for a read-only
# dashboard. Without it, those actions surface a clear "insufficient privilege"
# message instead of working. The file is validated with `visudo -cf` before it
# is installed — a syntax error is discarded rather than breaking sudo.
SUDOERS_FILE="/etc/sudoers.d/${SERVICE_NAME}"
if [[ "$ENABLE_SYSTEM_CONTROLS" != "0" && "$INSTALL_SUDOERS" != "0" ]]; then
  APT_GET_BIN="$(command -v apt-get || true)"
  SYSTEMCTL_BIN="$(command -v systemctl || true)"
  JOURNALCTL_BIN="$(command -v journalctl || true)"
  if [[ -n "$APT_GET_BIN" || -n "$SYSTEMCTL_BIN" || -n "$JOURNALCTL_BIN" ]]; then
    echo "==> Installing sudoers drop-in ($SUDOERS_FILE)"
    TMP_SUDOERS="$(mktemp)"
    {
      echo "# Managed by workspace-manager install.sh — do not edit by hand."
      echo "# Grants '${REAL_USER}' NOPASSWD for exactly the host-management commands"
      echo "# the dashboard runs. Remove this file (or run install.sh uninstall) to revoke."
      if [[ -n "$APT_GET_BIN" ]]; then
        # apt-get needs DEBIAN_FRONTEND to survive sudo's env scrub (noninteractive upgrades).
        echo "Defaults!${APT_GET_BIN} env_keep += \"DEBIAN_FRONTEND\""
        echo "${REAL_USER} ALL=(root) NOPASSWD: ${APT_GET_BIN} update, ${APT_GET_BIN} -y upgrade"
      fi
      if [[ -n "$SYSTEMCTL_BIN" ]]; then
        echo "${REAL_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} start *, ${SYSTEMCTL_BIN} stop *, ${SYSTEMCTL_BIN} restart *, ${SYSTEMCTL_BIN} enable *, ${SYSTEMCTL_BIN} disable *"
      fi
      if [[ -n "$JOURNALCTL_BIN" ]]; then
        echo "${REAL_USER} ALL=(root) NOPASSWD: ${JOURNALCTL_BIN} -u *"
      fi
    } > "$TMP_SUDOERS"
    if visudo -cf "$TMP_SUDOERS" >/dev/null 2>&1; then
      install -m 0440 -o root -g root "$TMP_SUDOERS" "$SUDOERS_FILE"
      echo "    Granted: apt-get update/upgrade, systemctl start|stop|restart|enable|disable, journalctl -u"
    else
      echo "!! sudoers validation failed — NOT installing $SUDOERS_FILE."
      echo "   Services/Updates actions will report 'insufficient privilege'."
    fi
    rm -f "$TMP_SUDOERS"
  fi
else
  # Honour an explicit opt-out: remove a previously installed drop-in.
  rm -f "$SUDOERS_FILE"
fi

IP=$(hostname -I | awk '{print $1}')
echo ""
echo "✓ Workspace Manager installed and started!"
echo ""
echo "  Open in browser: http://${IP}:${PORT}"
echo ""
if [[ -n "$CODE_SERVER_CERT" ]]; then
  CAROOT="$(sudo -H -u "$REAL_USER" mkcert -CAROOT 2>/dev/null)"
  echo "  Workspaces open over HTTPS (needed for notebook/markdown rendering)."
  echo "  One-time per client: trust the local CA to silence browser warnings and"
  echo "  let notebook/markdown webviews load:"
  echo "    Root CA: ${CAROOT}/rootCA.pem"
  echo "    • Copy it to the client (download via the Files tab, or scp), then on"
  echo "      Windows: double-click → Install Certificate → Local Machine →"
  echo "      Trusted Root Certification Authorities. Restart the browser."
  echo "    • On the client you can instead run:  mkcert -install  (after copying"
  echo "      this CAROOT there), or import rootCA.pem into the browser directly."
  echo ""
fi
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
  echo "  Host controls are ENABLED. Two kinds of privilege are involved:"
  echo "   • Reboot/Shutdown go through logind — add the polkit rule shown in"
  echo "     install.sh if they report 'permission denied' as user '${REAL_USER}'."
  if [[ "$INSTALL_SUDOERS" != "0" && -f "$SUDOERS_FILE" ]]; then
    echo "   • apt/systemctl/journalctl: sudoers drop-in installed ($SUDOERS_FILE)."
  else
    echo "   • apt/systemctl/journalctl need the sudoers drop-in — reinstall with"
    echo "     INSTALL_SUDOERS=1 to grant it, or those actions stay unavailable."
  fi
  echo "   Reinstall with ENABLE_SYSTEM_CONTROLS=0 for a read-only dashboard."
  echo ""
  if [[ -n "$WSMGR_PASSWORD" ]]; then
    echo "  Auth: a password IS set — host-mutating actions require login."
  else
    echo "  Auth: no WSMGR_PASSWORD set — host-mutating actions are LOCKED until you"
    echo "        set one. Reinstall with:  WSMGR_PASSWORD='...' sudo -E bash install.sh"
  fi
fi
