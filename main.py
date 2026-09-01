"""
Workspace Manager — lightweight code-server workspace orchestrator.

Environment variables:
  WORKSPACES_DIR   Directory where workspace folders are created  (default: ~/workspaces)
  DB_FILE          Path to SQLite database                        (default: ./workspaces.db)
  BASE_PORT        First port to allocate for code-server         (default: 8080)
  MAX_PORT         Last port in allocation range                  (default: 8190)
  PORT             Port this manager listens on                   (default: 3000)
  CODE_SERVER_BIN  Path / name of the code-server binary         (default: code-server)
  CODE_SERVER_AUTH code-server --auth value                      (default: none)
  CODE_SERVER_CERT      TLS cert (.pem/.crt) for workspaces      (default: unset → HTTP)
  CODE_SERVER_CERT_KEY  TLS key matching CODE_SERVER_CERT        (default: unset → HTTP)
  JUPYTER_BIN      Path / name of the JupyterLab binary          (default: jupyter-lab)

Workspaces come in two types: a "code-server" instance or a "jupyter" (JupyterLab)
server, chosen at creation. A Jupyter workspace runs its notebooks in an existing
Python environment the user picks; that env is registered as a per-workspace kernel
(wsmgr-<name>) and one global JupyterLab serves it.

When CODE_SERVER_CERT and CODE_SERVER_CERT_KEY both point to existing files, the
spawned workspace servers (code-server and JupyterLab alike) are launched over
HTTPS. For code-server this is what makes Jupyter notebooks and the Markdown
preview render over a LAN IP: those features run in webviews that browsers only
enable in a "secure context" (HTTPS, or http://localhost) — a plain-HTTP LAN
address is not one. install.sh provisions a locally-trusted cert (mkcert) for this
automatically. Leave both unset (e.g. on a dev box) to stay on HTTP.
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import stat as _stat
import struct
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import quote

try:
    import psutil as _psutil

    _PSUTIL = True
except ImportError:
    _PSUTIL = False

# Pseudo-terminal support (Linux/POSIX only). Absent on Windows, where the
# terminal feature degrades to a "Linux-only" message — mirroring how sysinfo.py
# falls back gracefully on non-Linux dev machines.
try:
    import fcntl
    import pty
    import termios

    _PTY = hasattr(pty, "fork")
except ImportError:
    _PTY = False

import uvicorn
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, field_validator

import sysinfo

WORKSPACES_DIR = Path(os.environ.get("WORKSPACES_DIR", Path.home() / "workspaces"))
# Starting directory for the host-level file explorer. NOT a jail — the explorer
# may navigate anywhere the app's OS user can read/write (see the file-explorer
# API below and the security note in the README).
FILE_ROOT = Path(os.environ.get("FILE_ROOT", Path.home())).expanduser()
STATE_FILE = Path(
    os.environ.get("STATE_FILE", Path(__file__).parent / "state.json")
)  # kept for one-time migration
DB_FILE = Path(os.environ.get("DB_FILE", Path(__file__).parent / "workspaces.db"))
BASE_PORT = int(os.environ.get("BASE_PORT", "8080"))
MAX_PORT = int(os.environ.get("MAX_PORT", "8190"))
MANAGER_PORT = int(os.environ.get("PORT", "3000"))
CODE_SERVER_BIN = os.environ.get("CODE_SERVER_BIN", "code-server")
CODE_SERVER_AUTH = os.environ.get("CODE_SERVER_AUTH", "none")
# JupyterLab entry point. `uv tool install jupyterlab` exposes `jupyter-lab` on
# ~/.local/bin (first on the service PATH); launched directly, not `jupyter lab`.
JUPYTER_BIN = os.environ.get("JUPYTER_BIN", "jupyter-lab")

# Optional TLS for the spawned workspace servers. HTTPS is what unlocks
# webview-backed features (Jupyter notebooks, Markdown preview) over a LAN IP,
# which browsers otherwise block outside a secure context. Enabled only when both
# files exist, so a dev box with no cert transparently stays on HTTP.
def _existing_file(env_key: str) -> str:
    p = os.environ.get(env_key, "").strip()
    return p if p and Path(p).is_file() else ""


CODE_SERVER_CERT = _existing_file("CODE_SERVER_CERT")
CODE_SERVER_CERT_KEY = _existing_file("CODE_SERVER_CERT_KEY")
CODE_SERVER_TLS = bool(CODE_SERVER_CERT and CODE_SERVER_CERT_KEY)
CODE_SERVER_SCHEME = "https" if CODE_SERVER_TLS else "http"
ENABLE_SYSTEM_CONTROLS = os.environ.get("ENABLE_SYSTEM_CONTROLS", "1").lower() not in (
    "0",
    "false",
    "no",
    "off",
)

# --- Raspberry Pi manager: sampler, history, alerts, auth, idle -------------
# The server is the single metrics sampler (a background supervisor loop calls
# sysinfo.collect_metrics() so its /proc delta state has exactly one producer —
# the browser poll reads the cached result). That same loop persists history,
# evaluates alerts and auto-stops idle workspaces. See the supervisor loop below.
SAMPLE_MS = int(os.environ.get("SAMPLE_MS", "2000"))  # in-memory sample cadence
# History persistence / rollup (tiered to spare the SD card from constant writes).
HIST_RAW_MS = int(os.environ.get("HIST_RAW_MS", "30000"))  # persist a raw row this often
HIST_RAW_KEEP_H = float(os.environ.get("HIST_RAW_KEEP_H", "2"))  # prune raw > this many hours
HIST_MIN_KEEP_D = float(os.environ.get("HIST_MIN_KEEP_D", "7"))  # prune 1-min rows > days
HIST_HOUR_KEEP_D = float(os.environ.get("HIST_HOUR_KEEP_D", "30"))  # prune hourly rows > days
# Idle auto-stop: a workspace counts as idle when its CPU is below this and it
# has no active (ESTABLISHED) TCP connection on its port.
IDLE_CPU_PCT = float(os.environ.get("IDLE_CPU_PCT", "3.0"))

# Auth. A single password gates every host-mutating action; read-only stays open.
# Built entirely from the stdlib (hmac-signed cookie) — no new dependencies.
# If WSMGR_PASSWORD is unset, gated actions are simply unavailable (fail-closed).
WSMGR_PASSWORD = os.environ.get("WSMGR_PASSWORD", "")
# A per-boot random secret is fine (sessions just drop on restart); set
# WSMGR_SESSION_SECRET to keep sessions valid across restarts.
WSMGR_SESSION_SECRET = os.environ.get("WSMGR_SESSION_SECRET") or secrets.token_hex(32)
SESSION_TTL_S = int(os.environ.get("WSMGR_SESSION_TTL_S", str(12 * 3600)))
SESSION_COOKIE = "wsmgr_session"

_processes: dict[str, subprocess.Popen] = {}
_db: sqlite3.Connection | None = None
# Live SSH terminal sessions keyed by session id (see the "Terminal (web SSH)"
# section below). Empty / unused on non-Linux hosts.
_term_sessions: dict[str, "TermSession"] = {}

# --- Supervisor / sampler shared state (written by the background loop) ------
latest_metrics: dict | None = None  # most recent collect_metrics() result
latest_ts: float = 0.0
_supervisor_task: "asyncio.Task | None" = None
# Alert bookkeeping kept in memory (DB holds the durable last_fired timestamp).
_breach_since: dict[int, float] = {}       # rule_id -> monotonic time breach began
_idle_since: dict[str, float] = {}         # workspace name -> monotonic time idle began
_idle_cpu_state: dict[str, tuple] = {}     # workspace name -> (cpu_seconds, monotonic ts)
_prev_throttle: dict[str, bool] | None = None  # last-seen throttle flag states (edge detect)
_alert_subscribers: set[asyncio.Queue] = set()  # browser SSE queues for live alerts
# History rollup schedule (wall-clock seconds).
_last_raw_persist = 0.0
_last_min_rollup = 0.0
_last_hour_rollup = 0.0
# apt: cached result of the last upgradable scan.
_apt_status: dict = {"last_refresh": None, "count": None, "updated": None}


def _open_db() -> sqlite3.Connection:
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_FILE), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # The background sampler writes history/events while request handlers read and
    # write from threadpool threads. Wait rather than error on a momentary lock.
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _init_db(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS workspaces (
            name        TEXT PRIMARY KEY,
            path        TEXT NOT NULL,
            port        INTEGER NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            autostart   INTEGER NOT NULL DEFAULT 1,
            managed     INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.commit()

    # Lightweight column migration (there is no ALTER machinery elsewhere).
    # Older databases created before the Jupyter workspace type lack these
    # columns; add them with defaults so existing rows become code-server
    # workspaces with no env. Must run before the state.json insert below so
    # that insert sees a table of a known shape.
    existing = {r[1] for r in conn.execute("PRAGMA table_info(workspaces)").fetchall()}
    for col, ddl in (
        ("type", "ALTER TABLE workspaces ADD COLUMN type TEXT NOT NULL DEFAULT 'code-server'"),
        ("env_path", "ALTER TABLE workspaces ADD COLUMN env_path TEXT NOT NULL DEFAULT ''"),
        # Per-workspace idle auto-stop timeout in minutes (0 = disabled).
        ("idle_timeout_min", "ALTER TABLE workspaces ADD COLUMN idle_timeout_min INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in existing:
            conn.execute(ddl)
    conn.commit()

    # --- Raspberry Pi manager tables (metrics history, event timeline,
    # alert rules, key/value settings). All idempotent CREATE IF NOT EXISTS. ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS metrics_history (
            ts             INTEGER NOT NULL,
            tier           TEXT NOT NULL,          -- 'raw' | 'min' | 'hour'
            cpu_pct        REAL,
            mem_pct        REAL,
            temp_c         REAL,
            load1          REAL,
            net_rx_bps     REAL,
            net_tx_bps     REAL,
            disk_read_bps  REAL,
            disk_write_bps REAL,
            disk_root_pct  REAL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_metrics_tier_ts ON metrics_history(tier, ts)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            ts       INTEGER NOT NULL,
            kind     TEXT NOT NULL,               -- 'throttle' | 'alert' | 'idle' | ...
            severity TEXT NOT NULL DEFAULT 'info', -- 'info' | 'warning' | 'critical'
            message  TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alert_rules (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            metric     TEXT NOT NULL,             -- cpu_pct|mem_pct|temp_c|disk_root_pct|under_voltage|throttled|workspace_down
            op         TEXT NOT NULL DEFAULT '>', -- '>' | '<'
            threshold  REAL NOT NULL DEFAULT 0,
            duration_s INTEGER NOT NULL DEFAULT 0,
            cooldown_s INTEGER NOT NULL DEFAULT 300,
            channels   TEXT NOT NULL DEFAULT 'ntfy,browser',
            enabled    INTEGER NOT NULL DEFAULT 1,
            last_fired INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.commit()

    if (
        conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 0
        and STATE_FILE.exists()
    ):
        try:
            with open(STATE_FILE) as f:
                old = json.load(f)
            migrated_ports: set[int] = set()
            for name, ws in old.get("workspaces", {}).items():
                port = ws["port"]
                if port == MANAGER_PORT:
                    used = migrated_ports | {MANAGER_PORT}
                    for p in range(BASE_PORT, MAX_PORT):
                        if p not in used:
                            port = p
                            break
                    else:
                        print(f"[warn] Skipping migration of '{name}' — no free port")
                        continue
                    print(
                        f"[info] Reassigned '{name}' from {ws['port']} to {port} during migration"
                    )
                migrated_ports.add(port)
                conn.execute(
                    "INSERT OR IGNORE INTO workspaces "
                    "(name,path,port,description,autostart,managed) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        name,
                        ws["path"],
                        port,
                        ws.get("description", ""),
                        1 if ws.get("autostart", True) else 0,
                        1 if ws.get("managed", True) else 0,
                    ),
                )
            conn.commit()
            print(
                f"[info] Migrated {len(old.get('workspaces', {}))} workspace(s) from state.json"
            )
        except Exception as exc:
            print(f"[warn] state.json migration failed: {exc}")

    conflicts = conn.execute(
        "SELECT name FROM workspaces WHERE port=?", (MANAGER_PORT,)
    ).fetchall()
    for row in conflicts:
        used = {
            r[0] for r in conn.execute("SELECT port FROM workspaces").fetchall()
        } | {MANAGER_PORT}
        for p in range(BASE_PORT, MAX_PORT):
            if p not in used:
                conn.execute("UPDATE workspaces SET port=? WHERE name=?", (p, row[0]))
                print(
                    f"[warn] Reassigned '{row[0]}' from port {MANAGER_PORT} to {p} (conflict with manager)"
                )
                break
    if conflicts:
        conn.commit()


def _db_list() -> list[dict]:
    return [
        dict(r)
        for r in _db.execute("SELECT * FROM workspaces ORDER BY name").fetchall()
    ]


def _db_get(name: str) -> dict | None:
    row = _db.execute("SELECT * FROM workspaces WHERE name=?", (name,)).fetchone()
    return dict(row) if row else None


def _db_insert(
    name: str,
    path: str,
    port: int,
    description: str,
    autostart: bool,
    managed: bool,
    wtype: str = "code-server",
    env_path: str = "",
) -> None:
    _db.execute(
        "INSERT INTO workspaces "
        "(name,path,port,description,autostart,managed,type,env_path) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            name,
            path,
            port,
            description,
            1 if autostart else 0,
            1 if managed else 0,
            wtype,
            env_path,
        ),
    )
    _db.commit()


def _db_set_autostart(name: str, autostart: bool) -> None:
    _db.execute(
        "UPDATE workspaces SET autostart=? WHERE name=?", (1 if autostart else 0, name)
    )
    _db.commit()


def _db_delete(name: str) -> None:
    _db.execute("DELETE FROM workspaces WHERE name=?", (name,))
    _db.commit()


def _db_used_ports() -> set[int]:
    return {r[0] for r in _db.execute("SELECT port FROM workspaces").fetchall()}


# --- Settings (key/value) ---------------------------------------------------
# ntfy server/topic, alert enable flags etc. live here so they are live-editable
# from the UI and survive restarts (env is used only for the auth password).
_SETTINGS_DEFAULTS = {
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",
    "alerts_enabled": "1",
}


def _settings_get(key: str, default: str | None = None) -> str | None:
    row = _db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is not None:
        return row[0]
    if default is not None:
        return default
    return _SETTINGS_DEFAULTS.get(key)


def _settings_set(key: str, value: str) -> None:
    _db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    _db.commit()


def _settings_all() -> dict:
    out = dict(_SETTINGS_DEFAULTS)
    for r in _db.execute("SELECT key, value FROM settings").fetchall():
        out[r[0]] = r[1]
    return out


def _log_event(kind: str, severity: str, message: str) -> None:
    """Append a row to the event timeline (throttle edges, fired alerts, idle stops)."""
    try:
        _db.execute(
            "INSERT INTO events (ts, kind, severity, message) VALUES (?, ?, ?, ?)",
            (int(time.time()), kind, severity, message),
        )
        _db.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] could not log event: {exc}")


# --- Alert rules ------------------------------------------------------------
ALERT_METRICS = {
    "cpu_pct", "mem_pct", "temp_c", "disk_root_pct",
    "under_voltage", "throttled", "workspace_down",
}


def _alert_rules() -> list[dict]:
    return [dict(r) for r in _db.execute("SELECT * FROM alert_rules ORDER BY id").fetchall()]


# ---------------------------------------------------------------------------
# Auth — a stdlib hmac-signed session cookie gates every host-mutating action.
# Read-only endpoints stay open (the app targets a trusted LAN). Fail-closed:
# with no WSMGR_PASSWORD set, gated actions are simply unavailable.
# ---------------------------------------------------------------------------
def _auth_required() -> bool:
    return bool(WSMGR_PASSWORD)


def _sign(expiry: int) -> str:
    mac = hmac.new(
        WSMGR_SESSION_SECRET.encode(), str(expiry).encode(), hashlib.sha256
    ).hexdigest()
    return f"{expiry}.{mac}"


def _make_session_token() -> str:
    return _sign(int(time.time()) + SESSION_TTL_S)


def _verify_token(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    exp_str, _, mac = token.partition(".")
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = hmac.new(
        WSMGR_SESSION_SECRET.encode(), exp_str.encode(), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, mac)


def _is_authed(request: Request) -> bool:
    """True when the request carries a valid session cookie (or auth is off)."""
    if not _auth_required():
        return False  # no password configured → nobody is "authed"; gate stays closed
    return _verify_token(request.cookies.get(SESSION_COOKIE))


def require_auth(request: Request) -> None:
    """FastAPI dependency: allow only authenticated callers past a gated route."""
    if not _auth_required():
        raise HTTPException(
            401, "Set WSMGR_PASSWORD to enable this action (controls are locked)."
        )
    if not _verify_token(request.cookies.get(SESSION_COOKIE)):
        raise HTTPException(401, "Authentication required.")


def _ws_authed(websocket: WebSocket) -> bool:
    if not _auth_required():
        return False
    return _verify_token(websocket.cookies.get(SESSION_COOKIE))


# ---------------------------------------------------------------------------
# Privilege escalation for host management (apt / systemctl / journalctl).
# The service runs as a non-root user; these commands need root. Run them as-is
# when already root, else prefix `sudo -n` (install.sh can grant a NOPASSWD
# sudoers drop-in for exactly these commands). A missing rule surfaces a clear
# "insufficient privilege" message rather than hanging on a password prompt.
# ---------------------------------------------------------------------------
def _is_root() -> bool:
    try:
        return hasattr(os, "geteuid") and os.geteuid() == 0
    except Exception:
        return False


def _sudo(cmd: list[str]) -> list[str]:
    return cmd if _is_root() else ["sudo", "-n", *cmd]


_PRIV_HINT = (
    "insufficient privilege — run install.sh's sudoers step to grant this "
    "action to the service user"
)


def _get_stats(name: str) -> dict:
    """Return mem_mb and cpu_pct for a running workspace (includes child processes)."""
    if not _PSUTIL:
        return {"mem_mb": None, "cpu_pct": None}
    proc = _processes.get(name)
    if not proc or proc.poll() is not None:
        return {"mem_mb": None, "cpu_pct": None}
    try:
        p = _psutil.Process(proc.pid)
        tree = [p] + p.children(recursive=True)
        mem = sum(x.memory_info().rss for x in tree)
        cpu = sum(x.cpu_percent(interval=None) for x in tree)
        return {"mem_mb": round(mem / 1024 / 1024, 1), "cpu_pct": round(cpu, 1)}
    except Exception:
        return {"mem_mb": None, "cpu_pct": None}


def is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return s.connect_ex(("127.0.0.1", port)) != 0


def is_port_alive(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def alloc_port() -> int:
    used = _db_used_ports() | {MANAGER_PORT}  # never collide with the manager itself
    for port in range(BASE_PORT, MAX_PORT):
        if port not in used and is_port_free(port):
            return port
    raise RuntimeError(f"No free ports available in range {BASE_PORT}\u2013{MAX_PORT}")


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "localhost"


def ws_url(ip: str, port: int, path: str, wtype: str = "code-server") -> str:
    """Build the browser URL for a running workspace.

    code-server opens the workspace folder via ?folder=; JupyterLab is launched
    with its root_dir fixed to the folder, so it just needs /lab. Uses https when
    the workspace server is launched with TLS (see CODE_SERVER_TLS).
    """
    if wtype == "jupyter":
        return f"{CODE_SERVER_SCHEME}://{ip}:{port}/lab"
    return f"{CODE_SERVER_SCHEME}://{ip}:{port}/?folder={quote(path, safe='/')}"


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[mGKHFJA-Za-z]|\x1b\][^\x07]*\x07")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def read_tail(path: Path, n: int = 200) -> list[str]:
    """Return the last n non-empty lines of a log file."""
    if not path.exists():
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            chunk = min(size, n * 300)  # ~300 bytes/line estimate
            f.seek(max(0, size - chunk))
            raw = f.read().decode("utf-8", errors="replace")
        lines = raw.splitlines()
        return [strip_ansi(ln) for ln in lines[-n:] if ln.strip()]
    except OSError:
        return []


def _launch(
    name: str,
    path: str,
    port: int,
    wtype: str = "code-server",
    env_path: str = "",
) -> subprocess.Popen:
    if port == MANAGER_PORT:
        raise RuntimeError(
            f"Refusing to launch a workspace on manager port {MANAGER_PORT}"
        )
    log_dir = WORKSPACES_DIR / ".logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = open(log_dir / f"{name}.log", "a")
    env = os.environ.copy()
    for key in ("PORT", "BASE_PORT", "MAX_PORT"):
        env.pop(key, None)

    if wtype == "jupyter":
        # One global JupyterLab per workspace, rooted at the folder, running the
        # kernel registered for this workspace (wsmgr-<name>, see _register_kernel).
        # Token-less to match the app's LAN-trusted, no-auth posture (like
        # code-server --auth none). Reuses the same TLS cert as code-server.
        argv = [
            JUPYTER_BIN,
            "--no-browser",
            "--ServerApp.ip=0.0.0.0",
            f"--ServerApp.port={port}",
            f"--ServerApp.root_dir={path}",
            "--ServerApp.allow_remote_access=True",
            "--ServerApp.allow_origin=*",
            "--IdentityProvider.token=",
            "--ServerApp.password=",
            f"--MultiKernelManager.default_kernel_name={_kernel_name(name)}",
        ]
        if CODE_SERVER_TLS:
            argv += [
                f"--ServerApp.certfile={CODE_SERVER_CERT}",
                f"--ServerApp.keyfile={CODE_SERVER_CERT_KEY}",
            ]
    else:
        argv = [
            CODE_SERVER_BIN,
            "--bind-addr",
            f"0.0.0.0:{port}",
            "--auth",
            CODE_SERVER_AUTH,
            "--disable-telemetry",
        ]
        # Serve HTTPS so notebook/markdown webviews work over the LAN (secure context).
        if CODE_SERVER_TLS:
            argv += ["--cert", CODE_SERVER_CERT, "--cert-key", CODE_SERVER_CERT_KEY]
        argv.append(path)

    proc = subprocess.Popen(
        argv,
        stdout=log_file,
        stderr=log_file,
        start_new_session=True,
        env=env,
    )
    return proc


def is_running(name: str, port: int) -> bool:
    proc = _processes.get(name)
    if proc and proc.poll() is None:
        return True
    if port == MANAGER_PORT:
        return False
    return is_port_alive(port)


# ---------------------------------------------------------------------------
# Jupyter workspaces — env discovery + per-workspace kernel registration
#
# A Jupyter workspace runs notebooks in an *existing* Python environment the
# user picks at creation. One global JupyterLab (JUPYTER_BIN) serves the UI; the
# chosen env is registered as a --user kernelspec named wsmgr-<name>, which
# JupyterLab discovers regardless of how it was installed. Kernel setup uses uv
# (uv pip install --python <env> ipykernel), never pip --user.
# ---------------------------------------------------------------------------
_WSMGR_KERNEL_PREFIX = "wsmgr-"


def _jupyter_available() -> bool:
    return bool(shutil.which(JUPYTER_BIN))


def _kernel_name(name: str) -> str:
    # Jupyter lowercases kernelspec names on install, so lowercase here too — keeps
    # registration, the launch --default_kernel_name, and removal all consistent.
    return f"{_WSMGR_KERNEL_PREFIX}{name.lower()}"


def _env_python(env_path: str) -> Path | None:
    """Resolve a usable python executable from an env path.

    Accepts either the environment root (…/bin/python is derived) or a direct
    path to a python interpreter. Returns None if nothing runnable is found.
    """
    if not env_path:
        return None
    p = Path(env_path).expanduser()
    if p.is_file():
        return p
    # Treat as an environment root: look for the interpreter inside it.
    candidates = [
        p / "bin" / "python",
        p / "bin" / "python3",
        p / "Scripts" / "python.exe",  # Windows dev boxes
        p / "python.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def _has_ipykernel(py: Path) -> bool:
    try:
        r = subprocess.run(
            [str(py), "-c", "import ipykernel"],
            capture_output=True,
            timeout=15,
        )
        return r.returncode == 0
    except Exception:
        return False


def _discover_envs() -> list[dict]:
    """Best-effort scan for existing Python environments the user can pick.

    Returns [{path, python, label, has_ipykernel}] — `path` is what gets stored
    on the workspace (the env root, or the interpreter for the system entry).
    """
    home = Path.home()
    seen: set[str] = set()
    envs: list[dict] = []

    def _add(root: Path | None, py: Path | None, label: str) -> None:
        if py is None or not py.is_file():
            return
        key = str(py.resolve())
        if key in seen:
            return
        seen.add(key)
        envs.append(
            {
                "path": str(root) if root is not None else str(py),
                "python": str(py),
                "label": label,
                "has_ipykernel": _has_ipykernel(py),
            }
        )

    # venv-style layouts
    venv_dirs = [
        home / ".virtualenvs",
        home / "venvs",
        home / ".venv",
    ]
    for d in venv_dirs:
        if d.name == ".venv":  # a single env, not a directory of envs
            _add(d, _env_python(str(d)), f"~/{d.name}")
            continue
        try:
            children = sorted(d.iterdir()) if d.is_dir() else []
        except OSError:
            children = []
        for child in children:
            py = _env_python(str(child))
            if py:
                _add(child, py, f"{d.name}/{child.name}")
    # per-workspace .venv folders
    try:
        ws_children = sorted(WORKSPACES_DIR.iterdir()) if WORKSPACES_DIR.is_dir() else []
    except OSError:
        ws_children = []
    for child in ws_children:
        venv = child / ".venv"
        py = _env_python(str(venv))
        if py:
            _add(venv, py, f"{child.name}/.venv")

    # conda / mamba environments
    conda = shutil.which("conda") or shutil.which("mamba")
    if conda:
        try:
            r = subprocess.run(
                [conda, "env", "list"], capture_output=True, text=True, timeout=20
            )
            for line in r.stdout.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.replace("*", " ").split()
                root = Path(parts[-1]) if parts else None
                if root and root.is_dir():
                    _add(root, _env_python(str(root)), f"conda: {root.name}")
        except Exception:
            pass
    for base in (home / "miniforge3", home / "miniconda3", home / "anaconda3"):
        envs_dir = base / "envs"
        try:
            children = sorted(envs_dir.iterdir()) if envs_dir.is_dir() else []
        except OSError:
            children = []
        for child in children:
            _add(child, _env_python(str(child)), f"conda: {child.name}")

    # System interpreters (the manager's own, and python3 on PATH)
    import sys as _sys

    _add(None, Path(_sys.executable), "system (this server)")
    sys_py = shutil.which("python3") or shutil.which("python")
    if sys_py:
        _add(None, Path(sys_py), f"system ({Path(sys_py).name})")

    return envs


def _register_kernel(name: str, env_path: str) -> None:
    """Ensure ipykernel in the chosen env and register it as wsmgr-<name>.

    Uses uv to install ipykernel (never pip --user). Raises on failure so the
    caller can surface a clear create-time error.
    """
    py = _env_python(env_path)
    if py is None:
        raise RuntimeError(f"No Python interpreter found in environment: {env_path}")
    if not _has_ipykernel(py):
        uv = shutil.which("uv")
        if not uv:
            raise RuntimeError(
                "ipykernel is not installed in the chosen environment and 'uv' "
                "was not found to install it."
            )
        r = subprocess.run(
            [uv, "pip", "install", "--python", str(py), "ipykernel"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if r.returncode != 0:
            raise RuntimeError(
                f"Failed to install ipykernel into {py}:\n{r.stderr.strip()}"
            )
    r = subprocess.run(
        [
            str(py),
            "-m",
            "ipykernel",
            "install",
            "--user",
            "--name",
            _kernel_name(name),
            "--display-name",
            name,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"Failed to register kernel for '{name}':\n{r.stderr.strip()}")


def _remove_kernel(name: str) -> None:
    """Best-effort removal of a workspace's --user kernelspec directory.

    Removes it directly rather than via `jupyter kernelspec` — `uv tool install
    jupyterlab` exposes `jupyter-lab`, not necessarily the bare `jupyter` command.
    """
    data_dir = Path(
        os.environ.get("JUPYTER_DATA_DIR", Path.home() / ".local" / "share" / "jupyter")
    )
    kdir = data_dir / "kernels" / _kernel_name(name)
    if kdir.is_dir():
        shutil.rmtree(kdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Workspace stop (shared by the manual endpoint and the idle auto-stop loop)
# ---------------------------------------------------------------------------
def _stop_workspace_process(name: str) -> bool:
    """Terminate a workspace's process. Does NOT touch its autostart flag, so a
    workspace stopped for being idle still comes back on reboot / manual Start."""
    proc = _processes.pop(name, None)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        _idle_cpu_state.pop(name, None)
        return True
    ws = _db_get(name)
    if ws and _PSUTIL and ws["port"] != MANAGER_PORT and is_port_alive(ws["port"]):
        try:
            for conn in _psutil.net_connections(kind="tcp"):
                if conn.laddr and conn.laddr.port == ws["port"] and conn.status == "LISTEN":
                    _psutil.Process(conn.pid).terminate()
                    _idle_cpu_state.pop(name, None)
                    return True
        except Exception:
            pass
    return False


# ---------------------------------------------------------------------------
# Supervisor loop — the single metrics sampler. Runs collect_metrics() (so its
# /proc delta state has exactly one producer), persists tiered history, logs
# throttle edges, evaluates alerts and auto-stops idle workspaces. All blocking
# work happens in a threadpool executor; only queue fan-out runs on the loop.
# ---------------------------------------------------------------------------
_HIST_COLS = (
    "cpu_pct", "mem_pct", "temp_c", "load1",
    "net_rx_bps", "net_tx_bps", "disk_read_bps", "disk_write_bps", "disk_root_pct",
)


def _num(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _throttle_now(m: dict) -> dict:
    """Currently-active ('now') throttle flags as {key: True}."""
    rpi = m.get("rpi") or {}
    return {f["key"]: True for f in (rpi.get("throttle_flags") or []) if f.get("when") == "now"}


def _metrics_scalars(m: dict) -> dict:
    """Reduce a full metrics sample to the scalar time-series columns."""
    cpu = (m.get("cpu") or {})
    load = cpu.get("load")
    load1 = load[0] if isinstance(load, (list, tuple)) and load else None
    temps = m.get("temps") or []
    temp = max(
        (t.get("temp_c") for t in temps if t.get("temp_c") is not None), default=None
    )
    net = m.get("network") or []
    rx = sum((n.get("rx_bps") or 0) for n in net if not n.get("is_loopback"))
    tx = sum((n.get("tx_bps") or 0) for n in net if not n.get("is_loopback"))
    dio = m.get("disk_io") or {}
    disks = m.get("disks") or []
    root = next((d for d in disks if d.get("mount") == "/"), None)
    return {
        "cpu_pct": cpu.get("percent"),
        "mem_pct": (m.get("memory") or {}).get("percent"),
        "temp_c": temp,
        "load1": load1,
        "net_rx_bps": rx,
        "net_tx_bps": tx,
        "disk_read_bps": dio.get("read_bps"),
        "disk_write_bps": dio.get("write_bps"),
        "disk_root_pct": root.get("percent") if root else None,
    }


def _insert_history(tier: str, ts: float, scalars: dict) -> None:
    ph = ",".join("?" * len(_HIST_COLS))
    _db.execute(
        f"INSERT INTO metrics_history (ts, tier, {','.join(_HIST_COLS)}) VALUES (?,?,{ph})",
        (int(ts), tier, *[_num(scalars.get(c)) for c in _HIST_COLS]),
    )
    _db.commit()


def _rollup(src: str, dst: str, window_s: int, now: float) -> None:
    avg = ",".join(f"AVG({c}) AS {c}" for c in _HIST_COLS)
    row = _db.execute(
        f"SELECT COUNT(*) AS n, {avg} FROM metrics_history WHERE tier=? AND ts>=?",
        (src, int(now - window_s)),
    ).fetchone()
    if not row or not row["n"]:
        return
    ph = ",".join("?" * len(_HIST_COLS))
    _db.execute(
        f"INSERT INTO metrics_history (ts, tier, {','.join(_HIST_COLS)}) VALUES (?,?,{ph})",
        (int(now), dst, *[row[c] for c in _HIST_COLS]),
    )
    _db.commit()


def _prune_history() -> None:
    now = int(time.time())
    _db.execute(
        "DELETE FROM metrics_history WHERE tier='raw' AND ts < ?",
        (now - int(HIST_RAW_KEEP_H * 3600),),
    )
    _db.execute(
        "DELETE FROM metrics_history WHERE tier='min' AND ts < ?",
        (now - int(HIST_MIN_KEEP_D * 86400),),
    )
    _db.execute(
        "DELETE FROM metrics_history WHERE tier='hour' AND ts < ?",
        (now - int(HIST_HOUR_KEEP_D * 86400),),
    )
    _db.execute("DELETE FROM events WHERE ts < ?", (now - int(HIST_HOUR_KEEP_D * 86400),))
    _db.commit()


def _maybe_persist_history(scalars: dict) -> None:
    global _last_raw_persist, _last_min_rollup, _last_hour_rollup
    now = time.time()
    if now - _last_raw_persist >= HIST_RAW_MS / 1000.0:
        _insert_history("raw", now, scalars)
        _last_raw_persist = now
    if now - _last_min_rollup >= 60:
        _rollup("raw", "min", 60, now)
        _last_min_rollup = now
    if now - _last_hour_rollup >= 3600:
        _rollup("min", "hour", 3600, now)
        _prune_history()
        _last_hour_rollup = now


_THROTTLE_WATCH = {
    "under_voltage": ("Under-voltage", "critical"),
    "arm_freq_capped": ("ARM frequency capped", "warning"),
    "throttled": ("Throttled", "warning"),
    "soft_temp_limit": ("Soft temperature limit", "warning"),
}


def _check_throttle_edges(m: dict) -> None:
    """Edge-trigger throttle/under-voltage events (only on state changes)."""
    global _prev_throttle
    cur = _throttle_now(m)
    states = {k: bool(cur.get(k)) for k in _THROTTLE_WATCH}
    if _prev_throttle is None:
        _prev_throttle = states
        for k, on in states.items():
            if on:
                label, sev = _THROTTLE_WATCH[k]
                _log_event("throttle", sev, f"{label} active at startup")
        return
    for k, on in states.items():
        if on and not _prev_throttle.get(k):
            label, sev = _THROTTLE_WATCH[k]
            _log_event("throttle", sev, f"{label} started")
        elif not on and _prev_throttle.get(k):
            label, _sev = _THROTTLE_WATCH[k]
            _log_event("throttle", "info", f"{label} cleared")
    _prev_throttle = states


def _alert_value(metric: str, scalars: dict, now_flags: dict):
    if metric == "under_voltage":
        return 1.0 if now_flags.get("under_voltage") else 0.0
    if metric == "throttled":
        return 1.0 if now_flags.get("throttled") else 0.0
    if metric == "workspace_down":
        down = 0
        for ws in _db_list():
            if ws["managed"] and ws["autostart"] and not is_running(ws["name"], ws["port"]):
                down += 1
        return float(down)
    return _num(scalars.get(metric))


def _ntfy_post(title: str, body: str, severity: str) -> None:
    server = (_settings_get("ntfy_server") or "").strip().rstrip("/")
    topic = (_settings_get("ntfy_topic") or "").strip()
    if not server or not topic:
        return
    priority = {"critical": "urgent", "warning": "high", "info": "default"}.get(severity, "default")
    tags = {"critical": "rotating_light", "warning": "warning", "info": "information_source"}.get(
        severity, "information_source"
    )
    try:
        req = urllib.request.Request(
            f"{server}/{topic}",
            data=body.encode("utf-8"),
            method="POST",
            headers={
                "Title": title,
                "Priority": priority,
                "Tags": tags,
            },
        )
        urllib.request.urlopen(req, timeout=8).close()
    except (urllib.error.URLError, OSError) as exc:
        print(f"[warn] ntfy post failed: {exc}")


def _fire_alert(rule: dict, value: float) -> dict | None:
    metric, op, thr = rule["metric"], rule["op"], rule["threshold"]
    sev = "critical" if metric in ("under_voltage", "throttled") else "warning"
    title = f"Alert: {metric} {op} {thr}"
    body = f"{metric} = {round(value, 1)} ({op} {thr})"
    channels = [c.strip() for c in (rule["channels"] or "").split(",") if c.strip()]
    _log_event("alert", sev, body)
    if "ntfy" in channels:
        _ntfy_post(title, body, sev)
    if "browser" in channels:
        return {
            "title": title, "message": body, "metric": metric,
            "value": round(value, 1), "severity": sev, "ts": time.time(),
        }
    return None


def _eval_alerts(m: dict, scalars: dict, now_mono: float) -> list:
    payloads: list = []
    if _settings_get("alerts_enabled", "1") != "1":
        _breach_since.clear()
        return payloads
    now_flags = _throttle_now(m)
    wall = time.time()
    for rule in _alert_rules():
        rid = rule["id"]
        if not rule["enabled"]:
            _breach_since.pop(rid, None)
            continue
        val = _alert_value(rule["metric"], scalars, now_flags)
        if val is None:
            _breach_since.pop(rid, None)
            continue
        breached = (val > rule["threshold"]) if rule["op"] == ">" else (val < rule["threshold"])
        if not breached:
            _breach_since.pop(rid, None)
            continue
        started = _breach_since.setdefault(rid, now_mono)
        if now_mono - started < rule["duration_s"]:
            continue
        if wall - rule["last_fired"] < rule["cooldown_s"]:
            continue
        payload = _fire_alert(rule, val)
        if payload:
            payloads.append(payload)
        _db.execute("UPDATE alert_rules SET last_fired=? WHERE id=?", (int(wall), rid))
        _db.commit()
    return payloads


def _workspace_active(port: int) -> bool:
    """True if the workspace port has an established TCP connection (someone using it)."""
    if not _PSUTIL:
        return True  # can't tell → never auto-stop
    try:
        for c in _psutil.net_connections(kind="inet"):
            if c.laddr and c.laddr.port == port and c.status == "ESTABLISHED":
                return True
    except Exception:
        return True
    return False


def _workspace_cpu_pct(name: str, now_mono: float) -> float | None:
    """Reliable per-workspace CPU% from cpu_times() deltas across ticks.

    (psutil.Process.cpu_percent() can't be used here — a fresh Process each tick
    always reports 0, which would make every workspace look idle.) Returns None
    until two samples exist so idle detection never trips on the first reading.
    """
    if not _PSUTIL:
        return None
    proc = _processes.get(name)
    if not proc or proc.poll() is not None:
        _idle_cpu_state.pop(name, None)
        return None
    try:
        p = _psutil.Process(proc.pid)
        total = 0.0
        for x in [p] + p.children(recursive=True):
            try:
                t = x.cpu_times()
                total += t.user + t.system
            except Exception:
                pass
    except Exception:
        return None
    prev = _idle_cpu_state.get(name)
    _idle_cpu_state[name] = (total, now_mono)
    if not prev:
        return None
    dt = now_mono - prev[1]
    if dt <= 0:
        return None
    return max(0.0, 100.0 * (total - prev[0]) / dt)


def _check_idle(now_mono: float) -> None:
    for ws in _db_list():
        name, port = ws["name"], ws["port"]
        timeout_min = ws.get("idle_timeout_min") or 0
        if timeout_min <= 0 or not is_running(name, port):
            _idle_since.pop(name, None)
            continue
        if _workspace_active(port):
            _idle_since.pop(name, None)
            continue
        cpu = _workspace_cpu_pct(name, now_mono)
        if cpu is None or cpu >= IDLE_CPU_PCT:
            _idle_since.pop(name, None)
            continue
        started = _idle_since.setdefault(name, now_mono)
        if now_mono - started >= timeout_min * 60:
            if _stop_workspace_process(name):
                _log_event(
                    "idle", "info",
                    f"Auto-stopped idle workspace '{name}' after {timeout_min} min",
                )
            _idle_since.pop(name, None)


def _supervisor_tick():
    """One sampling pass. Runs in a threadpool thread; returns (metrics, alerts)."""
    now_mono = time.monotonic()
    m = sysinfo.collect_metrics()
    scalars = _metrics_scalars(m)
    try:
        _maybe_persist_history(scalars)
        _check_throttle_edges(m)
        alerts = _eval_alerts(m, scalars, now_mono)
        _check_idle(now_mono)
    except Exception as exc:  # noqa: BLE001 — never let bookkeeping kill sampling
        print(f"[warn] supervisor bookkeeping error: {exc}")
        alerts = []
    return m, alerts


def _push_alert(payload: dict) -> None:
    for q in list(_alert_subscribers):
        try:
            q.put_nowait(payload)
        except Exception:
            _alert_subscribers.discard(q)


async def _supervisor_loop():
    global latest_metrics, latest_ts
    loop = asyncio.get_event_loop()
    interval = max(0.5, SAMPLE_MS / 1000.0)
    while True:
        try:
            metrics, alerts = await loop.run_in_executor(None, _supervisor_tick)
            if metrics is not None:
                latest_metrics = metrics
                latest_ts = time.time()
            for payload in alerts:
                _push_alert(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] supervisor tick failed: {exc}")
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _db, latest_metrics, latest_ts, _supervisor_task
    global _last_raw_persist, _last_min_rollup, _last_hour_rollup
    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    _db = _open_db()
    _init_db(_db)
    for ws in _db_list():
        if ws["autostart"]:
            port = ws["port"]
            if port == MANAGER_PORT:
                try:
                    port = alloc_port()
                    _db.execute(
                        "UPDATE workspaces SET port=? WHERE name=?",
                        (port, ws["name"]),
                    )
                    _db.commit()
                    print(
                        f"[info] Reassigned '{ws['name']}' from {MANAGER_PORT} "
                        f"to {port} (conflict with manager)"
                    )
                except RuntimeError:
                    print(
                        f"[warn] Skipping auto-start of '{ws['name']}': no free port available"
                    )
                    continue
            elif not is_port_free(port):
                print(
                    f"[warn] Skipping auto-start of '{ws['name']}': port {port} already in use"
                )
                continue
            try:
                _processes[ws["name"]] = _launch(
                    ws["name"], ws["path"], port, ws["type"], ws["env_path"]
                )
            except Exception as exc:
                print(f"[warn] Could not auto-start '{ws['name']}': {exc}")

    # Take one initial sample so /api/system/metrics is never empty, then start
    # the background supervisor (single sampler + history + alerts + idle).
    try:
        latest_metrics = sysinfo.collect_metrics()
        latest_ts = time.time()
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] initial metrics sample failed: {exc}")
    # Persist the first raw row promptly; wait a full interval before rollups.
    _last_raw_persist = 0.0
    _last_min_rollup = _last_hour_rollup = time.time()
    _supervisor_task = asyncio.create_task(_supervisor_loop())

    yield

    if _supervisor_task is not None:
        _supervisor_task.cancel()
        try:
            await _supervisor_task
        except (asyncio.CancelledError, Exception):
            pass

    for sess in list(_term_sessions.values()):
        _terminate_session(sess)

    for proc in _processes.values():
        try:
            proc.terminate()
        except Exception:
            pass
    for proc in _processes.values():
        try:
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    if _db:
        _db.close()
        _db = None


app = FastAPI(title="Workspace Manager", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,49}$")


class CreateRequest(BaseModel):
    name: str
    description: Optional[str] = ""
    git_url: Optional[str] = None  # clone from git
    path: Optional[str] = None  # import existing directory
    autostart: bool = True
    type: str = "code-server"  # "code-server" | "jupyter"
    env_path: Optional[str] = None  # Python env for a jupyter workspace's kernel

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError(
                "Name must start with alphanumeric, contain only letters/digits/hyphens/"
                "underscores, and be 1–50 characters."
            )
        return v

    @field_validator("type")
    @classmethod
    def validate_type(cls, v: str) -> str:
        if v not in ("code-server", "jupyter"):
            raise ValueError("type must be 'code-server' or 'jupyter'.")
        return v


@app.get("/api/status")
async def get_status(request: Request):
    code_server_found = bool(shutil.which(CODE_SERVER_BIN))
    return {
        "ip": get_local_ip(),
        "manager_port": MANAGER_PORT,
        "workspaces_dir": str(WORKSPACES_DIR),
        "file_root": str(FILE_ROOT),
        "code_server_found": code_server_found,
        "jupyter_found": _jupyter_available(),
        "controls_enabled": ENABLE_SYSTEM_CONTROLS,
        "terminal_available": _ssh_available(),
        "default_user": os.environ.get("USER") or os.environ.get("USERNAME") or "",
        "platform": sysinfo.platform.system(),
        "is_linux": sysinfo.IS_LINUX,
        "psutil": sysinfo._PSUTIL,
        "auth_required": _auth_required(),
        "authed": _is_authed(request),
        "is_root": _is_root(),
    }


@app.get("/api/jupyter/envs")
def jupyter_envs():
    """Existing Python environments the user can pick for a Jupyter workspace."""
    return {"available": _jupyter_available(), "envs": _discover_envs()}


# System dashboard — metrics are read from /proc, /sys and small OS commands
# (see sysinfo.py). These endpoints are declared as plain `def` so FastAPI runs
# them in a threadpool: the file reads and the first-call CPU sample never block
# the event loop.
@app.get("/api/system/info")
def system_info():
    return sysinfo.collect_info()


@app.get("/api/system/metrics")
def system_metrics():
    # Served from the background sampler's cache so collect_metrics() (and its
    # /proc delta state) has exactly one producer. Falls back to a live sample
    # only in the brief window before the supervisor's first tick.
    return latest_metrics if latest_metrics is not None else sysinfo.collect_metrics()


def _require_controls() -> None:
    if not ENABLE_SYSTEM_CONTROLS:
        raise HTTPException(403, "System controls are disabled (ENABLE_SYSTEM_CONTROLS=0).")


# ---------------------------------------------------------------------------
# Auth endpoints (open). Login sets the hmac-signed session cookie; logout
# clears it. Gated routes depend on require_auth (see above).
# ---------------------------------------------------------------------------
class LoginRequest(BaseModel):
    password: str = ""


@app.post("/api/auth/login")
def auth_login(req: LoginRequest, response: Response):
    if not _auth_required():
        raise HTTPException(400, "No password configured (set WSMGR_PASSWORD).")
    if not hmac.compare_digest(req.password or "", WSMGR_PASSWORD):
        raise HTTPException(401, "Incorrect password.")
    response.set_cookie(
        SESSION_COOKIE,
        _make_session_token(),
        max_age=SESSION_TTL_S,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return {"authed": True}


@app.post("/api/auth/logout")
def auth_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"authed": False}


class ServiceRequest(BaseModel):
    action: str = "restart"


@app.post("/api/system/reboot")
def system_reboot(_auth: None = Depends(require_auth)):
    _require_controls()
    res = sysinfo.reboot()
    if not res["ok"]:
        raise HTTPException(500, res["message"])
    return res


@app.post("/api/system/shutdown")
def system_shutdown(_auth: None = Depends(require_auth)):
    _require_controls()
    res = sysinfo.poweroff()
    if not res["ok"]:
        raise HTTPException(500, res["message"])
    return res


@app.post("/api/system/process/{pid}/kill")
def system_kill(
    pid: int,
    sig: int = Query(15, description="Signal number (15=TERM, 9=KILL)"),
    _auth: None = Depends(require_auth),
):
    _require_controls()
    res = sysinfo.kill_process(pid, sig)
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.post("/api/system/service/{name}")
def system_service(name: str, req: ServiceRequest, _auth: None = Depends(require_auth)):
    _require_controls()
    res = sysinfo.service_action(name, req.action)
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.get("/api/workspaces")
async def list_workspaces():
    ip = get_local_ip()
    result = []
    for ws in _db_list():
        running = is_running(ws["name"], ws["port"])
        stats = _get_stats(ws["name"]) if running else {"mem_mb": None, "cpu_pct": None}
        result.append(
            {
                "name": ws["name"],
                "path": ws["path"],
                "port": ws["port"],
                "type": ws["type"],
                "running": running,
                "url": ws_url(ip, ws["port"], ws["path"], ws["type"]) if running else None,
                "description": ws["description"],
                "autostart": bool(ws["autostart"]),
                "idle_timeout_min": ws["idle_timeout_min"],
                "mem_mb": stats["mem_mb"],
                "cpu_pct": stats["cpu_pct"],
            }
        )
    return result


@app.post("/api/workspaces", status_code=201)
async def create_workspace(req: CreateRequest):
    if _db_get(req.name):
        raise HTTPException(409, f"Workspace '{req.name}' already exists.")

    wtype = req.type
    env_path = (req.env_path or "").strip()
    # For a Jupyter workspace the user picks an existing Python env; validate it
    # up front (before touching disk) so we fail fast with a clear message.
    if wtype == "jupyter":
        if not _jupyter_available():
            raise HTTPException(400, "JupyterLab is not installed on this host.")
        if not env_path:
            raise HTTPException(400, "A Python environment is required for a Jupyter workspace.")
        if _env_python(env_path) is None:
            raise HTTPException(400, f"No Python interpreter found in environment: {env_path}")
    else:
        env_path = ""

    if req.path:
        ws_path = Path(req.path).expanduser().resolve()
        if not ws_path.exists():
            raise HTTPException(400, f"Path does not exist: {ws_path}")
        managed = False
    else:
        ws_path = WORKSPACES_DIR / req.name
        managed = True

    try:
        if req.git_url and managed:
            if not re.match(r"^(https?://|git@|ssh://)", req.git_url):
                raise HTTPException(
                    400, "git_url must be an https://, git@, or ssh:// URL."
                )
            result = subprocess.run(
                ["git", "clone", "--", req.git_url, str(ws_path)],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if result.returncode != 0:
                raise HTTPException(500, f"git clone failed:\n{result.stderr.strip()}")
        elif managed:
            ws_path.mkdir(parents=True)

        # Register the chosen env as this workspace's kernel (may install
        # ipykernel via uv). Done before launch so the default kernel exists.
        if wtype == "jupyter":
            _register_kernel(req.name, env_path)

        port = alloc_port()
        _db_insert(
            req.name,
            str(ws_path),
            port,
            req.description or "",
            req.autostart,
            managed,
            wtype,
            env_path,
        )

        if req.autostart:
            _processes[req.name] = _launch(req.name, str(ws_path), port, wtype, env_path)

        ip = get_local_ip()
        return {
            "name": req.name,
            "path": str(ws_path),
            "port": port,
            "type": wtype,
            "running": req.autostart,
            "url": ws_url(ip, port, str(ws_path), wtype) if req.autostart else None,
            "description": req.description or "",
        }

    except HTTPException:
        if wtype == "jupyter":
            _remove_kernel(req.name)
        if managed and ws_path.exists():
            shutil.rmtree(ws_path, ignore_errors=True)
        raise
    except Exception as exc:
        if wtype == "jupyter":
            _remove_kernel(req.name)
        if managed and ws_path.exists():
            shutil.rmtree(ws_path, ignore_errors=True)
        raise HTTPException(500, str(exc))


@app.delete("/api/workspaces/{name}")
async def delete_workspace(
    name: str,
    delete_files: bool = Query(
        False, description="Also delete workspace files from disk"
    ),
):
    ws = _db_get(name)
    if not ws:
        raise HTTPException(404, f"Workspace '{name}' not found.")

    proc = _processes.pop(name, None)
    if proc:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    if delete_files:
        ws_path = Path(ws["path"])
        if ws_path.exists():
            shutil.rmtree(ws_path, ignore_errors=True)

    if ws["type"] == "jupyter":
        _remove_kernel(name)

    _db_delete(name)
    return {"message": f"Workspace '{name}' removed."}


@app.post("/api/workspaces/{name}/start")
async def start_workspace(name: str):
    ws = _db_get(name)
    if not ws:
        raise HTTPException(404, f"Workspace '{name}' not found.")

    port = ws["port"]
    if port == MANAGER_PORT:
        port = alloc_port()
        _db.execute("UPDATE workspaces SET port=? WHERE name=?", (port, name))
        _db.commit()

    already = is_running(name, port)
    if not already:
        if not is_port_free(port):
            raise HTTPException(409, f"Port {port} is already in use.")
        _processes[name] = _launch(name, ws["path"], port, ws["type"], ws["env_path"])
        _db_set_autostart(name, True)

    ip = get_local_ip()
    return {
        "url": ws_url(ip, port, ws["path"], ws["type"]),
        "already_running": already,
    }


@app.post("/api/workspaces/{name}/stop")
async def stop_workspace(name: str):
    ws = _db_get(name)
    if not ws:
        raise HTTPException(404, f"Workspace '{name}' not found.")

    if not _stop_workspace_process(name):
        raise HTTPException(409, f"Workspace '{name}' is not running (or not managed).")

    # Manual stop also clears autostart (unlike the idle auto-stop, which leaves
    # it set so the workspace comes back on reboot / manual Start).
    _db_set_autostart(name, False)
    return {"message": f"Workspace '{name}' stopped."}


@app.get("/api/workspaces/{name}/logs")
async def get_logs(name: str, lines: int = Query(200, ge=1, le=5000)):
    if not _db_get(name):
        raise HTTPException(404, f"Workspace '{name}' not found.")
    log_file = WORKSPACES_DIR / ".logs" / f"{name}.log"
    return {
        "lines": read_tail(log_file, lines),
        "exists": log_file.exists(),
        "path": str(log_file),
    }


@app.delete("/api/workspaces/{name}/logs", status_code=204)
async def clear_logs(name: str):
    if not _db_get(name):
        raise HTTPException(404, f"Workspace '{name}' not found.")
    log_file = WORKSPACES_DIR / ".logs" / f"{name}.log"
    if log_file.exists():
        log_file.write_text("", encoding="utf-8")
    return None


@app.get("/api/workspaces/{name}/logs/stream")
async def stream_logs(name: str, request: Request):
    if not _db_get(name):
        raise HTTPException(404, f"Workspace '{name}' not found.")
    log_file = WORKSPACES_DIR / ".logs" / f"{name}.log"

    async def generator():
        for line in read_tail(log_file, 200):
            yield f"data: {json.dumps(line)}\n\n"

        last_size = log_file.stat().st_size if log_file.exists() else 0
        ping_ticks = 0

        while True:
            await asyncio.sleep(0.4)
            if await request.is_disconnected():
                break

            ping_ticks += 1
            if ping_ticks >= 40:
                yield ": ping\n\n"
                ping_ticks = 0

            if log_file.exists():
                try:
                    size = log_file.stat().st_size
                    if size < last_size:
                        last_size = 0
                    if size > last_size:
                        with open(log_file, "rb") as f:
                            f.seek(last_size)
                            new_bytes = f.read(size - last_size)
                        for line in new_bytes.decode(
                            "utf-8", errors="replace"
                        ).splitlines():
                            if line.strip():
                                yield f"data: {json.dumps(strip_ansi(line))}\n\n"
                        last_size = size
                except OSError:
                    pass

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/open/{name}")
async def open_workspace(name: str):
    ws = _db_get(name)
    if not ws:
        raise HTTPException(404, f"Workspace '{name}' not found.")
    ip = get_local_ip()
    return RedirectResponse(ws_url(ip, ws["port"], ws["path"], ws["type"]))


# ===========================================================================
# Raspberry Pi manager — metrics history, event timeline, alerts, systemd
# services, apt updates, workspace idle auto-stop.
#
# Read-only GETs are open (LAN-trusted); every host-mutating action depends on
# require_auth. Streaming endpoints reuse the SSE shape of stream_logs.
# ===========================================================================
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _run_text(argv: list[str], timeout: int = 20):
    """Run a command, capturing text output. Returns (rc, stdout, stderr)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", "command timed out"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def _augment_priv(msg: str) -> str:
    low = (msg or "").lower()
    if "password is required" in low or "not allowed" in low or "may not run" in low:
        return f"{msg.strip()}\n({_PRIV_HINT})"
    return msg


async def _stream_subprocess(request: Request, argv: list[str], env: dict | None = None):
    """Stream a subprocess's merged stdout/stderr to the browser as SSE.

    A background reader feeds a queue so the main loop can emit keepalive pings
    without cancelling an in-flight readline. The process is torn down when the
    client disconnects (tab switch / page close).
    """
    async def gen():
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
        except FileNotFoundError:
            yield f"data: {json.dumps('[error] command not found: ' + argv[0])}\n\n"
            return
        except Exception as exc:  # noqa: BLE001
            yield f"data: {json.dumps('[error] ' + str(exc))}\n\n"
            return

        queue: asyncio.Queue = asyncio.Queue()

        async def reader():
            try:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    await queue.put(line.decode("utf-8", "replace").rstrip("\n"))
            finally:
                await queue.put(None)  # EOF sentinel

        rtask = asyncio.create_task(reader())
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if item is None:
                    break
                yield f"data: {json.dumps(strip_ansi(_augment_priv(item)))}\n\n"
        finally:
            rtask.cancel()
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    return StreamingResponse(gen(), media_type="text/event-stream", headers=_SSE_HEADERS)


# --- Metrics history + event timeline (open) --------------------------------
# range -> (tier, span_seconds). raw is short-lived; longer ranges read rollups.
_HIST_RANGES = {
    "1h": ("raw", 3600),
    "6h": ("min", 6 * 3600),
    "24h": ("min", 24 * 3600),
    "7d": ("hour", 7 * 86400),
    "30d": ("hour", 30 * 86400),
}


@app.get("/api/system/history")
def system_history(metric: str = Query("cpu_pct"), range: str = Query("6h")):
    if metric not in _HIST_COLS:
        raise HTTPException(400, f"Unknown metric '{metric}'")
    tier, span = _HIST_RANGES.get(range, _HIST_RANGES["6h"])
    since = int(time.time() - span)
    rows = _db.execute(
        f"SELECT ts, {metric} AS v FROM metrics_history WHERE tier=? AND ts>=? ORDER BY ts",
        (tier, since),
    ).fetchall()
    return {
        "metric": metric,
        "range": range,
        "tier": tier,
        "points": [[r["ts"], r["v"]] for r in rows],
    }


@app.get("/api/system/events")
def system_events(
    since: float | None = Query(None), limit: int = Query(100, ge=1, le=1000)
):
    if since is not None:
        rows = _db.execute(
            "SELECT ts, kind, severity, message FROM events WHERE ts>=? "
            "ORDER BY ts DESC LIMIT ?",
            (int(since), limit),
        ).fetchall()
    else:
        rows = _db.execute(
            "SELECT ts, kind, severity, message FROM events ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return {"events": [dict(r) for r in rows]}


# --- Alerts (rules GET open; writes gated; config; browser SSE) -------------
class AlertRuleRequest(BaseModel):
    metric: str
    op: str = ">"
    threshold: float = 0
    duration_s: int = 0
    cooldown_s: int = 300
    channels: str = "ntfy,browser"
    enabled: bool = True

    @field_validator("metric")
    @classmethod
    def _v_metric(cls, v: str) -> str:
        if v not in ALERT_METRICS:
            raise ValueError(f"metric must be one of {sorted(ALERT_METRICS)}")
        return v

    @field_validator("op")
    @classmethod
    def _v_op(cls, v: str) -> str:
        if v not in (">", "<"):
            raise ValueError("op must be '>' or '<'")
        return v


@app.get("/api/alerts/rules")
def alerts_rules_list():
    return {"rules": _alert_rules(), "metrics": sorted(ALERT_METRICS)}


@app.post("/api/alerts/rules", status_code=201)
def alerts_rule_create(req: AlertRuleRequest, _auth: None = Depends(require_auth)):
    cur = _db.execute(
        "INSERT INTO alert_rules (metric, op, threshold, duration_s, cooldown_s, channels, enabled) "
        "VALUES (?,?,?,?,?,?,?)",
        (req.metric, req.op, req.threshold, req.duration_s, req.cooldown_s,
         req.channels, 1 if req.enabled else 0),
    )
    _db.commit()
    row = _db.execute("SELECT * FROM alert_rules WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


@app.put("/api/alerts/rules/{rule_id}")
def alerts_rule_update(rule_id: int, req: AlertRuleRequest, _auth: None = Depends(require_auth)):
    if not _db.execute("SELECT 1 FROM alert_rules WHERE id=?", (rule_id,)).fetchone():
        raise HTTPException(404, "No such rule")
    _db.execute(
        "UPDATE alert_rules SET metric=?, op=?, threshold=?, duration_s=?, cooldown_s=?, "
        "channels=?, enabled=? WHERE id=?",
        (req.metric, req.op, req.threshold, req.duration_s, req.cooldown_s,
         req.channels, 1 if req.enabled else 0, rule_id),
    )
    _db.commit()
    _breach_since.pop(rule_id, None)
    row = _db.execute("SELECT * FROM alert_rules WHERE id=?", (rule_id,)).fetchone()
    return dict(row)


@app.delete("/api/alerts/rules/{rule_id}")
def alerts_rule_delete(rule_id: int, _auth: None = Depends(require_auth)):
    _db.execute("DELETE FROM alert_rules WHERE id=?", (rule_id,))
    _db.commit()
    _breach_since.pop(rule_id, None)
    return {"deleted": rule_id}


class AlertConfigRequest(BaseModel):
    ntfy_server: Optional[str] = None
    ntfy_topic: Optional[str] = None
    alerts_enabled: Optional[bool] = None


@app.get("/api/alerts/config")
def alerts_config_get():
    s = _settings_all()
    return {
        "ntfy_server": s.get("ntfy_server", ""),
        "ntfy_topic": s.get("ntfy_topic", ""),
        "alerts_enabled": s.get("alerts_enabled", "1") == "1",
    }


@app.put("/api/alerts/config")
def alerts_config_set(req: AlertConfigRequest, _auth: None = Depends(require_auth)):
    if req.ntfy_server is not None:
        _settings_set("ntfy_server", req.ntfy_server.strip())
    if req.ntfy_topic is not None:
        _settings_set("ntfy_topic", req.ntfy_topic.strip())
    if req.alerts_enabled is not None:
        _settings_set("alerts_enabled", "1" if req.alerts_enabled else "0")
    return alerts_config_get()


@app.get("/api/alerts/stream")
async def alerts_stream(request: Request):
    q: asyncio.Queue = asyncio.Queue()
    _alert_subscribers.add(q)

    async def gen():
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=20)
                    yield f"data: {json.dumps(payload)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            _alert_subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=_SSE_HEADERS)


# --- systemd services (list/status open; actions + journal gated) -----------
def _valid_unit(name: str) -> str:
    if not sysinfo._SERVICE_RE.match(name or ""):
        raise HTTPException(400, "Invalid service name")
    return name


@app.get("/api/services")
def services_list(q: str = Query("")):
    if not shutil.which("systemctl"):
        raise HTTPException(501, "systemctl is not available on this host")
    rc, out, err = _run_text(
        ["systemctl", "list-units", "--type=service", "--all", "--no-legend",
         "--plain", "--no-pager"]
    )
    if rc not in (0, 1):  # systemctl returns 1 when some units failed; still lists
        raise HTTPException(500, err.strip() or "systemctl failed")
    _rc2, out2, _e2 = _run_text(
        ["systemctl", "list-unit-files", "--type=service", "--no-legend",
         "--plain", "--no-pager"]
    )
    enabled = {}
    for line in out2.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            enabled[parts[0]] = parts[1]
    ql = q.strip().lower()
    services = []
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        unit, load, active, sub = parts[0], parts[1], parts[2], parts[3]
        desc = parts[4] if len(parts) > 4 else ""
        if ql and ql not in unit.lower() and ql not in desc.lower():
            continue
        services.append({
            "unit": unit, "load": load, "active": active, "sub": sub,
            "description": desc, "enabled": enabled.get(unit),
        })
    services.sort(key=lambda s: s["unit"].lower())
    return {"services": services, "count": len(services)}


@app.get("/api/services/{name}/status")
def service_status(name: str):
    _valid_unit(name)
    if not shutil.which("systemctl"):
        raise HTTPException(501, "systemctl is not available on this host")
    props = [
        "Id", "Description", "LoadState", "ActiveState", "SubState",
        "UnitFileState", "MainPID", "ExecMainStartTimestamp", "MemoryCurrent",
    ]
    rc, out, err = _run_text(
        ["systemctl", "show", name, "--no-pager", *[f"--property={p}" for p in props]]
    )
    if rc not in (0, 1):
        raise HTTPException(500, err.strip() or "systemctl show failed")
    info = {}
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k:
            info[k] = v
    return {"unit": name, "info": info}


@app.post("/api/services/{name}/{action}")
def service_control(name: str, action: str, _auth: None = Depends(require_auth)):
    _require_controls()
    _valid_unit(name)
    if action not in ("start", "stop", "restart", "enable", "disable"):
        raise HTTPException(400, f"Invalid action '{action}'")
    if not shutil.which("systemctl"):
        raise HTTPException(501, "systemctl is not available on this host")
    rc, out, err = _run_text(_sudo(["systemctl", action, name]))
    if rc != 0:
        raise HTTPException(400, _augment_priv(err.strip() or out.strip() or f"exit {rc}"))
    return {"ok": True, "message": out.strip() or f"{action} {name} ok"}


@app.get("/api/services/{name}/journal/stream")
async def service_journal_stream(name: str, request: Request, _auth: None = Depends(require_auth)):
    _require_controls()
    _valid_unit(name)
    if not shutil.which("journalctl"):
        raise HTTPException(501, "journalctl is not available on this host")
    argv = _sudo(["journalctl", "-u", name, "-n", "200", "-f", "--no-pager"])
    return await _stream_subprocess(request, argv)


# --- apt updates (list open; refresh/upgrade gated) -------------------------
@app.get("/api/apt/upgradable")
def apt_upgradable():
    if not shutil.which("apt"):
        raise HTTPException(501, "apt is not available on this host")
    rc, out, _err = _run_text(["apt", "list", "--upgradable"], timeout=40)
    pkgs = []
    for line in out.splitlines():
        line = line.strip()
        if "/" not in line or line.lower().startswith("listing"):
            continue
        try:
            name = line.split("/", 1)[0]
            rest = line.split()
            version = rest[1] if len(rest) > 1 else ""
            current = ""
            if "upgradable from:" in line:
                current = line.split("upgradable from:", 1)[1].strip().rstrip("]").strip()
            pkgs.append({"name": name, "version": version, "current": current})
        except Exception:
            continue
    global _apt_status
    _apt_status = {**_apt_status, "count": len(pkgs), "updated": time.time()}
    return {"packages": pkgs, "count": len(pkgs), "status": _apt_status}


@app.get("/api/apt/status")
def apt_status():
    return _apt_status


@app.post("/api/apt/refresh")
async def apt_refresh(request: Request, _auth: None = Depends(require_auth)):
    _require_controls()
    if not shutil.which("apt-get"):
        raise HTTPException(501, "apt-get is not available on this host")
    _apt_status["last_refresh"] = time.time()
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    return await _stream_subprocess(request, _sudo(["apt-get", "update"]), env=env)


@app.post("/api/apt/upgrade")
async def apt_upgrade(request: Request, _auth: None = Depends(require_auth)):
    _require_controls()
    if not shutil.which("apt-get"):
        raise HTTPException(501, "apt-get is not available on this host")
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    return await _stream_subprocess(request, _sudo(["apt-get", "-y", "upgrade"]), env=env)


# --- Workspace idle auto-stop config (gated) --------------------------------
class IdleRequest(BaseModel):
    minutes: int = 0


@app.put("/api/workspaces/{name}/idle")
def set_workspace_idle(name: str, req: IdleRequest, _auth: None = Depends(require_auth)):
    if not _db_get(name):
        raise HTTPException(404, f"Workspace '{name}' not found.")
    minutes = max(0, min(1440, int(req.minutes)))
    _db.execute("UPDATE workspaces SET idle_timeout_min=? WHERE name=?", (minutes, name))
    _db.commit()
    if minutes == 0:
        _idle_since.pop(name, None)
    return {"name": name, "idle_timeout_min": minutes}


# ---------------------------------------------------------------------------
# File explorer  (host-level, UNAUTHENTICATED — runs as the app's OS user)
#
# Per the design decision, this is NOT confined to a base directory: it starts
# at FILE_ROOT (the app user's home) but may navigate anywhere that user can
# read/write. It is exposed on the LAN with no auth, exactly like the rest of
# the app — see the security note in the README. Handlers are plain `def` so
# FastAPI runs the blocking file I/O in a threadpool.
# ---------------------------------------------------------------------------
TEXT_READ_CAP = 1024 * 1024  # 1 MiB — larger files are flagged, not returned


def _resolve_file_path(raw: str | None, default: Path | None = None) -> Path:
    if raw is None or raw == "":
        return default if default is not None else FILE_ROOT
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(400, f"Invalid path: {raw!r}")


@app.get("/api/files/list")
def files_list(path: str | None = Query(None)):
    d = _resolve_file_path(path)
    if not d.exists():
        raise HTTPException(404, f"Not found: {d}")
    if not d.is_dir():
        raise HTTPException(400, f"Not a directory: {d}")
    entries = []
    try:
        it = list(d.iterdir())
    except PermissionError:
        raise HTTPException(403, f"Permission denied: {d}")
    except OSError as e:
        raise HTTPException(400, str(e))
    for e in it:
        try:
            st = e.stat()  # follows symlinks
            is_dir = _stat.S_ISDIR(st.st_mode)
        except OSError:
            try:
                st = e.lstat()  # broken symlink — report the link itself
            except OSError:
                continue
            is_dir = False
        entries.append(
            {
                "name": e.name,
                "is_dir": is_dir,
                "is_symlink": e.is_symlink(),
                "size": st.st_size,
                "mtime": st.st_mtime,
                "mode": _stat.filemode(st.st_mode),
            }
        )
    entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    parent = str(d.parent) if d.parent != d else None
    return {"path": str(d), "parent": parent, "entries": entries}


@app.get("/api/files/suggest")
def files_suggest(q: str = Query("")):
    """Directory-path autocomplete for the New Workspace dialog.

    Given a partial path, return matching *directories* under it (both the
    Existing-path source and the Jupyter env field want a folder). Hidden entries
    appear only when the typed segment starts with '.', matching shell tab
    completion — so '.venv' is reachable by typing a dot. Unauthenticated and
    roams the filesystem exactly like the rest of the file API (see the README).
    """
    raw = (q or "").strip()
    if raw == "":
        base, prefix = FILE_ROOT, ""
    else:
        p = Path(raw).expanduser()
        if raw.endswith("/"):
            base, prefix = p, ""
        else:
            base, prefix = p.parent, p.name
    try:
        base = base.resolve()
    except (OSError, RuntimeError, ValueError):
        return {"suggestions": []}
    if not base.is_dir():
        return {"suggestions": []}
    show_hidden = prefix.startswith(".")
    pref_low = prefix.lower()
    out = []
    try:
        for e in sorted(base.iterdir(), key=lambda x: x.name.lower()):
            if not show_hidden and e.name.startswith("."):
                continue
            if pref_low and not e.name.lower().startswith(pref_low):
                continue
            try:
                if not e.is_dir():
                    continue
            except OSError:
                continue
            out.append({"name": e.name, "path": str(e)})
            if len(out) >= 60:
                break
    except (PermissionError, OSError):
        return {"suggestions": []}
    return {"suggestions": out}


@app.get("/api/files/read")
def files_read(path: str = Query(...)):
    p = _resolve_file_path(path)
    if not p.exists() or not p.is_file():
        raise HTTPException(404, f"Not a file: {p}")
    size = p.stat().st_size
    if size > TEXT_READ_CAP:
        return {"path": str(p), "content": None, "truncated": True, "binary": False, "size": size}
    try:
        raw = p.read_bytes()
    except PermissionError:
        raise HTTPException(403, f"Permission denied: {p}")
    except OSError as e:
        raise HTTPException(400, str(e))
    if b"\x00" in raw:
        return {"path": str(p), "content": None, "truncated": False, "binary": True, "size": size}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"path": str(p), "content": None, "truncated": False, "binary": True, "size": size}
    return {"path": str(p), "content": text, "truncated": False, "binary": False, "size": size}


class FileWriteRequest(BaseModel):
    path: str
    content: str


@app.put("/api/files/write")
def files_write(req: FileWriteRequest):
    p = _resolve_file_path(req.path)
    if p.is_dir():
        raise HTTPException(400, f"Path is a directory: {p}")
    try:
        p.write_text(req.content, encoding="utf-8")
    except PermissionError:
        raise HTTPException(403, f"Permission denied: {p}")
    except OSError as e:
        raise HTTPException(400, str(e))
    return {"path": str(p), "size": p.stat().st_size}


class PathRequest(BaseModel):
    path: str


@app.post("/api/files/mkdir", status_code=201)
def files_mkdir(req: PathRequest):
    p = _resolve_file_path(req.path)
    try:
        p.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise HTTPException(409, f"Already exists: {p}")
    except PermissionError:
        raise HTTPException(403, f"Permission denied: {p}")
    except OSError as e:
        raise HTTPException(400, str(e))
    return {"path": str(p)}


class RenameRequest(BaseModel):
    src: str
    dst: str


@app.post("/api/files/rename")
def files_rename(req: RenameRequest):
    s = _resolve_file_path(req.src)
    d = _resolve_file_path(req.dst)
    if not s.exists() and not s.is_symlink():
        raise HTTPException(404, f"Not found: {s}")
    if d.exists():
        raise HTTPException(409, f"Target already exists: {d}")
    try:
        s.rename(d)
    except PermissionError:
        raise HTTPException(403, f"Permission denied")
    except OSError as e:
        raise HTTPException(400, str(e))
    return {"src": str(s), "dst": str(d)}


@app.delete("/api/files")
def files_delete(path: str = Query(...), recursive: bool = Query(False)):
    p = _resolve_file_path(path)
    if not p.exists() and not p.is_symlink():
        raise HTTPException(404, f"Not found: {p}")
    try:
        if p.is_dir() and not p.is_symlink():
            if recursive:
                shutil.rmtree(p)
            else:
                p.rmdir()  # fails if not empty
        else:
            p.unlink()
    except PermissionError:
        raise HTTPException(403, f"Permission denied: {p}")
    except OSError as e:
        raise HTTPException(400, str(e))
    return {"path": str(p)}


@app.get("/api/files/download")
def files_download(path: str = Query(...)):
    p = _resolve_file_path(path)
    if not p.exists() or not p.is_file():
        raise HTTPException(404, f"Not a file: {p}")
    return FileResponse(str(p), filename=p.name)


@app.post("/api/files/upload", status_code=201)
async def files_upload(path: str = Form(...), file: UploadFile = File(...)):
    d = _resolve_file_path(path)
    if not d.is_dir():
        raise HTTPException(400, f"Target is not a directory: {d}")
    # Strip any path components from the client-supplied filename.
    name = Path(file.filename or "upload").name or "upload"
    dest = d / name
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
    except PermissionError:
        raise HTTPException(403, f"Permission denied: {dest}")
    except OSError as e:
        raise HTTPException(400, str(e))
    finally:
        await file.close()
    return {"path": str(dest), "name": dest.name, "size": dest.stat().st_size}


# ---------------------------------------------------------------------------
# Terminal (web SSH)  — Linux-only, PTY-backed
#
# A "session" is the real `ssh` client spawned inside a pseudo-terminal that
# lives server-side (tmux-like): it keeps running while no browser is attached
# and can be reattached after a page reload. Authentication is delegated to SSH
# itself — the password / key-passphrase / host-key-fingerprint prompts appear
# interactively in xterm.js, and the app never sees or stores a password.
# ---------------------------------------------------------------------------
_TERM_BUF_CAP = 128 * 1024  # bytes of recent output retained for reattach replay
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,253}$")
_USER_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}$")


def _ssh_available() -> bool:
    return _PTY and bool(shutil.which("ssh"))


class TermSession:
    __slots__ = (
        "id", "pid", "fd", "host", "user", "port",
        "cols", "rows", "created", "buf", "ws", "lock", "alive",
    )

    def __init__(self, sid, pid, fd, host, user, port, cols, rows):
        self.id = sid
        self.pid = pid
        self.fd = fd
        self.host = host
        self.user = user
        self.port = port
        self.cols = cols
        self.rows = rows
        self.created = time.time()
        self.buf = bytearray()
        self.ws: WebSocket | None = None
        self.lock = asyncio.Lock()
        self.alive = True


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


async def _send_to_ws(sess: "TermSession", data: bytes) -> None:
    # Serialize sends per-session so PTY output reaches the browser in order.
    async with sess.lock:
        ws = sess.ws
        if ws is not None:
            try:
                await ws.send_bytes(data)
            except Exception:
                pass


def _on_master_readable(sess: "TermSession") -> None:
    """asyncio reader callback: drain the PTY master, buffer + forward output."""
    try:
        data = os.read(sess.fd, 65536)
    except (OSError, BlockingIOError):
        data = b""
    if not data:  # EOF — the ssh process exited (logout / connection closed)
        _terminate_session(sess, kill=False)
        return
    sess.buf += data
    if len(sess.buf) > _TERM_BUF_CAP:
        del sess.buf[: len(sess.buf) - _TERM_BUF_CAP]
    if sess.ws is not None:
        asyncio.create_task(_send_to_ws(sess, bytes(data)))


def _terminate_session(sess: "TermSession", kill: bool = True) -> None:
    """Tear a session down: unhook the reader, kill ssh, close the fd, notify."""
    was_alive = sess.alive
    sess.alive = False
    if sess.fd is not None:
        try:
            asyncio.get_event_loop().remove_reader(sess.fd)
        except Exception:
            pass
    if kill and was_alive:
        try:
            os.kill(sess.pid, signal.SIGTERM)
        except Exception:
            pass
    try:
        os.waitpid(sess.pid, os.WNOHANG)
    except Exception:
        pass
    if sess.fd is not None:
        try:
            os.close(sess.fd)
        except Exception:
            pass
        sess.fd = None
    ws = sess.ws
    sess.ws = None
    if ws is not None:
        asyncio.create_task(_close_ws(ws))
    _term_sessions.pop(sess.id, None)


async def _close_ws(ws: WebSocket) -> None:
    try:
        await ws.close()
    except Exception:
        pass


def _term_info(sess: "TermSession") -> dict:
    return {
        "id": sess.id,
        "host": sess.host,
        "user": sess.user,
        "port": sess.port,
        "cols": sess.cols,
        "rows": sess.rows,
        "created": sess.created,
        "alive": sess.alive,
        "attached": sess.ws is not None,
    }


class TermCreateRequest(BaseModel):
    host: Optional[str] = "127.0.0.1"
    user: Optional[str] = None
    port: Optional[int] = 22
    cols: Optional[int] = 80
    rows: Optional[int] = 24

    @field_validator("host")
    @classmethod
    def _v_host(cls, v):
        v = (v or "127.0.0.1").strip()
        if not _HOST_RE.match(v):
            raise ValueError("Invalid host")
        return v

    @field_validator("user")
    @classmethod
    def _v_user(cls, v):
        if v is None or v == "":
            return None
        v = v.strip()
        if not _USER_RE.match(v):
            raise ValueError("Invalid username")
        return v

    @field_validator("port")
    @classmethod
    def _v_port(cls, v):
        if v is None:
            return 22
        if not (1 <= int(v) <= 65535):
            raise ValueError("Port out of range")
        return int(v)


@app.get("/api/terminal/sessions")
async def term_list():
    return {
        "available": _ssh_available(),
        "sessions": [_term_info(s) for s in _term_sessions.values()],
    }


@app.post("/api/terminal/sessions", status_code=201)
async def term_create(req: TermCreateRequest):
    if not _PTY:
        raise HTTPException(501, "Terminal is only available on Linux hosts.")
    if not shutil.which("ssh"):
        raise HTTPException(501, "The 'ssh' client was not found on this host.")

    host = req.host or "127.0.0.1"
    user = req.user or ""
    port = req.port or 22
    cols = max(20, min(500, req.cols or 80))
    rows = max(5, min(200, req.rows or 24))
    target = f"{user}@{host}" if user else host
    # -tt forces remote PTY allocation; ServerAliveInterval keeps idle sessions
    # from silently dying. Host-key checking is intentionally left at the SSH
    # default so the fingerprint prompt appears interactively in the terminal.
    argv = ["ssh", "-tt", "-p", str(port), "-o", "ServerAliveInterval=30", target]

    sid = uuid.uuid4().hex[:12]
    pid, fd = pty.fork()
    if pid == 0:
        # Child: replace ourselves with ssh. pty.fork() has already made the
        # slave our controlling terminal and dup'd it onto stdio.
        #
        # The manager usually runs as a systemd/background process with no TERM
        # in its environment, so ssh would forward an empty TERM and the remote
        # shell breaks ("TERM environment variable not set" → clear fails, zsh
        # line-editor/autosuggestions garble input). xterm.js speaks
        # xterm-256color, so advertise that to the remote (overriding whatever
        # the server process inherited — the real client is always xterm.js).
        os.environ["TERM"] = os.environ.get("TERM_OVERRIDE") or "xterm-256color"
        try:
            os.execvp("ssh", argv)
        except Exception:
            os._exit(127)
    # Parent
    try:
        os.set_blocking(fd, False)
    except OSError:
        pass
    _set_winsize(fd, rows, cols)
    sess = TermSession(sid, pid, fd, host, user, port, cols, rows)
    _term_sessions[sid] = sess
    asyncio.get_event_loop().add_reader(fd, _on_master_readable, sess)
    return _term_info(sess)


@app.delete("/api/terminal/sessions/{sid}")
async def term_delete(sid: str):
    sess = _term_sessions.get(sid)
    if not sess:
        raise HTTPException(404, "No such session")
    _terminate_session(sess, kill=True)
    return {"id": sid, "closed": True}


@app.websocket("/api/terminal/sessions/{sid}/attach")
async def term_attach(websocket: WebSocket, sid: str):
    sess = _term_sessions.get(sid)
    if not sess or not sess.alive:
        await websocket.close(code=4404)
        return
    await websocket.accept()
    # A single client is "attached" at a time; a new attach supersedes the old.
    prev = sess.ws
    sess.ws = websocket
    if prev is not None:
        await _close_ws(prev)
    # Replay recent output so the reattached client sees the current screen.
    if sess.buf:
        try:
            await websocket.send_bytes(bytes(sess.buf))
        except Exception:
            pass
    try:
        while True:
            msg = await websocket.receive_text()
            try:
                payload = json.loads(msg)
            except (ValueError, TypeError):
                continue
            kind = payload.get("type")
            if kind == "input" and sess.fd is not None:
                try:
                    os.write(sess.fd, payload.get("data", "").encode("utf-8"))
                except OSError:
                    break
            elif kind == "resize" and sess.fd is not None:
                rows = int(payload.get("rows", sess.rows))
                cols = int(payload.get("cols", sess.cols))
                sess.rows, sess.cols = rows, cols
                _set_winsize(sess.fd, rows, cols)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if sess.ws is websocket:
            sess.ws = None


_static = Path(__file__).parent / "static"
if _static.exists():
    app.mount("/static", StaticFiles(directory=str(_static)), name="static")

_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _asset_version() -> str:
    """Cache-buster for /static assets: newest mtime of app.js + styles.css.

    StaticFiles sends no Cache-Control, so browsers may heuristically cache a
    stale app.js after a redeploy. Appending ?v=<mtime> forces a fresh fetch
    whenever either file changes.
    """
    latest = 0
    for name in ("app.js", "styles.css"):
        try:
            latest = max(latest, int((_static / name).stat().st_mtime))
        except OSError:
            pass
    return str(latest)


@app.get("/")
def serve_index(request: Request):
    return _templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "controls_enabled": ENABLE_SYSTEM_CONTROLS,
            "terminal_available": _ssh_available(),
            "auth_required": _auth_required(),
            "authed": _is_authed(request),
            "asset_v": _asset_version(),
        },
    )


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=MANAGER_PORT, reload=False)
