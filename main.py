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
"""

import asyncio
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import stat as _stat
import struct
import subprocess
import time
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
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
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
ENABLE_SYSTEM_CONTROLS = os.environ.get("ENABLE_SYSTEM_CONTROLS", "1").lower() not in (
    "0",
    "false",
    "no",
    "off",
)

_processes: dict[str, subprocess.Popen] = {}
_db: sqlite3.Connection | None = None
# Live SSH terminal sessions keyed by session id (see the "Terminal (web SSH)"
# section below). Empty / unused on non-Linux hosts.
_term_sessions: dict[str, "TermSession"] = {}


def _open_db() -> sqlite3.Connection:
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_FILE), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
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
                    "INSERT OR IGNORE INTO workspaces VALUES (?,?,?,?,?,?)",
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
    name: str, path: str, port: int, description: str, autostart: bool, managed: bool
) -> None:
    _db.execute(
        "INSERT INTO workspaces (name,path,port,description,autostart,managed) VALUES (?,?,?,?,?,?)",
        (name, path, port, description, 1 if autostart else 0, 1 if managed else 0),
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


def ws_url(ip: str, port: int, path: str) -> str:
    """Build a code-server URL that forces it to open a specific folder."""
    return f"http://{ip}:{port}/?folder={quote(path, safe='/')}"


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


def _launch(name: str, path: str, port: int) -> subprocess.Popen:
    if port == MANAGER_PORT:
        raise RuntimeError(
            f"Refusing to launch code-server on manager port {MANAGER_PORT}"
        )
    log_dir = WORKSPACES_DIR / ".logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = open(log_dir / f"{name}.log", "a")
    env = os.environ.copy()
    for key in ("PORT", "BASE_PORT", "MAX_PORT"):
        env.pop(key, None)
    proc = subprocess.Popen(
        [
            CODE_SERVER_BIN,
            "--bind-addr",
            f"0.0.0.0:{port}",
            "--auth",
            CODE_SERVER_AUTH,
            "--disable-telemetry",
            path,
        ],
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _db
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
                _processes[ws["name"]] = _launch(ws["name"], ws["path"], port)
            except Exception as exc:
                print(f"[warn] Could not auto-start '{ws['name']}': {exc}")

    yield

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

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError(
                "Name must start with alphanumeric, contain only letters/digits/hyphens/"
                "underscores, and be 1–50 characters."
            )
        return v


@app.get("/api/status")
async def get_status():
    code_server_found = bool(shutil.which(CODE_SERVER_BIN))
    return {
        "ip": get_local_ip(),
        "manager_port": MANAGER_PORT,
        "workspaces_dir": str(WORKSPACES_DIR),
        "file_root": str(FILE_ROOT),
        "code_server_found": code_server_found,
        "controls_enabled": ENABLE_SYSTEM_CONTROLS,
        "terminal_available": _ssh_available(),
        "default_user": os.environ.get("USER") or os.environ.get("USERNAME") or "",
        "platform": sysinfo.platform.system(),
        "is_linux": sysinfo.IS_LINUX,
        "psutil": sysinfo._PSUTIL,
    }


# System dashboard — metrics are read from /proc, /sys and small OS commands
# (see sysinfo.py). These endpoints are declared as plain `def` so FastAPI runs
# them in a threadpool: the file reads and the first-call CPU sample never block
# the event loop.
@app.get("/api/system/info")
def system_info():
    return sysinfo.collect_info()


@app.get("/api/system/metrics")
def system_metrics():
    return sysinfo.collect_metrics()


def _require_controls() -> None:
    if not ENABLE_SYSTEM_CONTROLS:
        raise HTTPException(403, "System controls are disabled (ENABLE_SYSTEM_CONTROLS=0).")


class ServiceRequest(BaseModel):
    action: str = "restart"


@app.post("/api/system/reboot")
def system_reboot():
    _require_controls()
    res = sysinfo.reboot()
    if not res["ok"]:
        raise HTTPException(500, res["message"])
    return res


@app.post("/api/system/shutdown")
def system_shutdown():
    _require_controls()
    res = sysinfo.poweroff()
    if not res["ok"]:
        raise HTTPException(500, res["message"])
    return res


@app.post("/api/system/process/{pid}/kill")
def system_kill(pid: int, sig: int = Query(15, description="Signal number (15=TERM, 9=KILL)")):
    _require_controls()
    res = sysinfo.kill_process(pid, sig)
    if not res["ok"]:
        raise HTTPException(400, res["message"])
    return res


@app.post("/api/system/service/{name}")
def system_service(name: str, req: ServiceRequest):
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
                "running": running,
                "url": ws_url(ip, ws["port"], ws["path"]) if running else None,
                "description": ws["description"],
                "autostart": bool(ws["autostart"]),
                "mem_mb": stats["mem_mb"],
                "cpu_pct": stats["cpu_pct"],
            }
        )
    return result


@app.post("/api/workspaces", status_code=201)
async def create_workspace(req: CreateRequest):
    if _db_get(req.name):
        raise HTTPException(409, f"Workspace '{req.name}' already exists.")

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

        port = alloc_port()
        _db_insert(
            req.name, str(ws_path), port, req.description or "", req.autostart, managed
        )

        if req.autostart:
            _processes[req.name] = _launch(req.name, str(ws_path), port)

        ip = get_local_ip()
        return {
            "name": req.name,
            "path": str(ws_path),
            "port": port,
            "running": req.autostart,
            "url": ws_url(ip, port, str(ws_path)) if req.autostart else None,
            "description": req.description or "",
        }

    except HTTPException:
        raise
    except Exception as exc:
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
        _processes[name] = _launch(name, ws["path"], port)
        _db_set_autostart(name, True)

    ip = get_local_ip()
    return {
        "url": ws_url(ip, port, ws["path"]),
        "already_running": already,
    }


@app.post("/api/workspaces/{name}/stop")
async def stop_workspace(name: str):
    ws = _db_get(name)
    if not ws:
        raise HTTPException(404, f"Workspace '{name}' not found.")

    proc = _processes.pop(name, None)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    elif _PSUTIL and is_port_alive(ws["port"]) and ws["port"] != MANAGER_PORT:
        try:
            for conn in _psutil.net_connections(kind="tcp"):
                if conn.laddr.port == ws["port"] and conn.status == "LISTEN":
                    _psutil.Process(conn.pid).terminate()
                    break
        except Exception:
            pass
    else:
        raise HTTPException(409, f"Workspace '{name}' is not running (or not managed).")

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
    return RedirectResponse(ws_url(ip, ws["port"], ws["path"]))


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
            "asset_v": _asset_version(),
        },
    )


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=MANAGER_PORT, reload=False)
