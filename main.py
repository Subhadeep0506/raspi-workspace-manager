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
import socket
import sqlite3
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import quote

try:
    import psutil as _psutil

    _PSUTIL = True
except ImportError:
    _PSUTIL = False

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, field_validator

import sysinfo

WORKSPACES_DIR = Path(os.environ.get("WORKSPACES_DIR", Path.home() / "workspaces"))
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
        "code_server_found": code_server_found,
        "controls_enabled": ENABLE_SYSTEM_CONTROLS,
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


_static = Path(__file__).parent / "static"
if _static.exists():
    app.mount("/static", StaticFiles(directory=str(_static)), name="static")

_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@app.get("/")
def serve_index(request: Request):
    return _templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"controls_enabled": ENABLE_SYSTEM_CONTROLS},
    )


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=MANAGER_PORT, reload=False)
