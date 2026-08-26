# System Panel &amp; Workspace Manager

A lightweight, self-hosted **system dashboard** and workspace manager for [code-server](https://github.com/coder/code-server) on a Raspberry Pi (or any Linux box). Accessible from any device on your local network — the responsive UI works on a phone, tablet, or laptop.

## What it does

### System dashboard (default tab)

Live host metrics, polled every ~2s and drawn as gauges, bars, and client-side sparklines — **no charting library, no heavy dependencies**. Everything is read from Linux `/proc`, `/sys`, and a few tiny commands (`vcgencmd`, `ip`) first; `psutil` is used only as an optional fallback and is **not** required.

- **CPU** — aggregate and per-core usage, load average, current frequency, governor
- **Memory** — used / available / cached / buffers and swap
- **Temperature** — every thermal zone, plus the Pi SoC sensor
- **Raspberry Pi health** — throttling / under-voltage flags (now &amp; since boot), core voltage, ARM/core clocks, GPU memory split, fan speed, battery (all shown only when present)
- **Storage** — per-filesystem usage and read/write I/O rates
- **Network** — per-interface ↓/↑ throughput, IP addresses, sparklines
- **Processes** — top consumers by CPU and memory, with a per-row **Kill** button
- **Host info** — model, OS, kernel, arch, IPs, uptime, boot time
- **Controls** — Reboot, Shutdown, and restart-a-service (see [System controls](#system-controls))

Non-Linux hosts (e.g. a Windows/macOS dev machine) degrade gracefully: unavailable metrics show `—` and a "limited metrics on this platform" hint, with `psutil` filling in what it can.

### Workspace manager (Workspaces tab)

- **Create** workspaces — empty folder, git clone, or import an existing path
- **Start / Stop** individual `code-server` instances on demand
- **Open** any workspace in the browser in one click
- **Delete** workspaces (optionally wiping files from disk)
- **Auto-restart** previously-running workspaces when the manager reboots
- Live per-workspace log streaming

### File explorer (Files tab)

A **host-level** file browser that runs as the OS user the manager runs as — separate from the per-workspace explorer code-server already gives you.

- Browse starting at the app user's **home** directory; navigate up to `/` and anywhere that user can read (path is shown in the bar)
- **View / edit** text files inline (files over 1 MB and binaries are flagged, not shown — use Download)
- **Download** any file, **upload** into the current folder
- **New folder**, **rename**, and **delete** (recursive for folders)

> The explorer is **unauthenticated** and roams the whole filesystem as the app user — see [Security posture](#security-posture) below.

### Terminal (Terminal tab, Linux only)

A browser terminal that is really a **web SSH client** — authentication is delegated to SSH itself, so there is no unauthenticated shell.

- **New session** opens a real `ssh` connection (default host `127.0.0.1`, i.e. this Pi) inside a server-side PTY, bridged to [xterm.js](https://xtermjs.org/) over a WebSocket
- The password, key passphrase, and host-key fingerprint prompts appear **in the terminal** — the app never sees or stores a password
- Sessions are **server-side and shared**: they survive page reloads and can be re-attached from another device; `exit`/logout ends them, or use the **Close** button
- Requires an SSH server on the target (`sudo apt install openssh-server && sudo systemctl enable --now ssh`) and the `ssh` client on the host (ships with Raspberry Pi OS)

The tab is hidden on non-Linux hosts (the terminal uses the stdlib `pty` module, which is Linux/Unix only).

## Prerequisites

```bash
# On the Pi
sudo apt update && sudo apt install python3 python3-pip git -y

# Install code-server (if not already installed)
curl -fsSL https://code-server.dev/install.sh | sh
```

## Quick start (no service)

```bash
cd workspace-manager
pip3 install --user -r requirements.txt
./start.sh
# → http://<pi-ip>:3000
```

## Install as a systemd service (runs on boot)

```bash
cd workspace-manager
sudo bash install.sh
# → Workspace Manager auto-starts at boot
# → http://<pi-ip>:3000
```

## Configuration

All settings are environment variables (set them in the service or before running `start.sh`):

| Variable | Default | Description |
|---|---|---|
| `PORT` | `3000` | Port the manager UI listens on |
| `WORKSPACES_DIR` | `~/workspaces` | Where new workspace folders are created |
| `FILE_ROOT` | `~` (home) | Directory the Files tab opens at. **Not a jail** — navigation can still roam anywhere the app user can read |
| `BASE_PORT` | `8090` | First port to allocate for code-server |
| `MAX_PORT` | `8190` | Last port in the allocation range |
| `CODE_SERVER_BIN` | `code-server` | Path or name of the code-server binary |
| `CODE_SERVER_AUTH` | `none` | code-server `--auth` value (`none` or `password`) |
| `STATE_FILE` | `./state.json` | JSON file used to persist workspace state |
| `ENABLE_SYSTEM_CONTROLS` | `1` | Master switch for Reboot / Shutdown / Kill / service controls. Set to `0` (or `false`/`no`/`off`) to disable — endpoints return `403` and the UI hides the buttons |

### Example: custom workspaces directory

```bash
WORKSPACES_DIR=/mnt/usb/projects PORT=3000 ./start.sh
```

### Example: read-only dashboard (no controls)

```bash
ENABLE_SYSTEM_CONTROLS=0 ./start.sh
```

### Richer metrics on non-Linux hosts (optional)

The dashboard needs no extra packages on Linux/Pi. On a non-Linux dev machine you can optionally install `psutil` to fill in metrics that would otherwise be blank:

```bash
pip3 install --user psutil
```

## System controls

The dashboard can **reboot** or **shut down** the host, **kill** a process, and **restart a systemd service**. These are convenience actions with safety rails, not a hardened admin panel:

- Every destructive action requires a **double-confirm** in the UI.
- The manager refuses to signal `pid <= 1` or its own process, and validates service names against a strict pattern.
- `ENABLE_SYSTEM_CONTROLS=0` disables all of them at once (endpoints `403`, buttons hidden).

### Granting privilege (so the buttons actually work)

The systemd unit runs as your normal user, so `systemctl reboot` / `poweroff` and service restarts need privilege — otherwise the UI shows a clear "permission denied" message instead of acting. Grant just what's needed with a polkit rule:

```javascript
// /etc/polkit-1/rules.d/50-workspace-manager.rules
// Let user "pi" reboot, power off, and manage services without a password.
polkit.addRule(function(action, subject) {
    if (subject.user !== "pi") return;
    if (action.id === "org.freedesktop.login1.reboot" ||
        action.id === "org.freedesktop.login1.power-off" ||
        action.id === "org.freedesktop.systemd1.manage-units") {
        return polkit.Result.YES;
    }
});
```

Replace `pi` with the user the service runs as. (Alternatively, run the unit as `root`, or add a narrow `sudoers` entry — but the polkit rule above is the least-privilege option.)

> **Security caveat:** with `CODE_SERVER_AUTH=none` and controls enabled, **anyone on your LAN can reboot or shut down the host** — there is no authentication on these endpoints. This is fine on a trusted home network. If it isn't, set `ENABLE_SYSTEM_CONTROLS=0`, put the manager behind an authenticating reverse proxy, or restrict network access.

## Project structure

```
workspace-manager/
├-- main.py            # FastAPI backend — workspaces + /api/system|files|terminal/* + Jinja render
├-- sysinfo.py         # Metric collectors (/proc, /sys, vcgencmd) + control helpers
├-- templates/         # Jinja2 templates (server-rendered shell)
│   ├-- base.html      #   HTML head (Tailwind CDN + styles.css) + blocks
│   ├-- index.html     #   extends base; includes the partials + boot script (+ xterm CDN)
│   ├-- macros.html    #   reusable card() shell macro
│   └-- partials/      #   _nav, _dashboard, _workspaces, _files, _terminal, _modals, _log_drawer
├-- static/
│   ├-- app.js         # Client logic — polls /api/system/*, files explorer, xterm.js SSH terminal
│   └-- styles.css     # Keyframes, responsive workspace/files-table rules, xterm sizing, scrollbars
├-- requirements.txt   # fastapi + uvicorn + jinja2 + python-multipart (psutil optional, not required)
├-- start.sh           # Quick-start script
└-- install.sh         # Auto-install as systemd service
```

> The Files explorer (uploads) needs `python-multipart`; the Terminal uses stdlib `pty` plus the WebSocket support already bundled with `uvicorn[standard]`. xterm.js loads from a CDN — no build step, matching the Tailwind-CDN approach.

## Security posture

The manager is built for a **trusted LAN** and has **no application-level authentication** — the same assumption behind `CODE_SERVER_AUTH=none` and the [system controls](#system-controls). Know what that means for each feature:

- **Workspaces / code-server** — by default `CODE_SERVER_AUTH=none`, so any device on your network can open any workspace without a password. Set `CODE_SERVER_AUTH=password` and configure code-server's own `~/.config/code-server/config.yaml` to require one.
- **Files tab** — the file API is **unauthenticated** and runs as the app OS user across the whole LAN. Anyone who can reach the manager can **read, write, upload, and delete any file that user can**, anywhere on the filesystem (there is intentionally no jail). This is the largest blast radius in the app. If that isn't acceptable, put the manager behind an authenticating reverse proxy or restrict network access.
- **Terminal tab** — this is the **safest** part: it never accepts a password itself. Creating a session spawns the real `ssh` client, so a valid SSH credential on the target host is required and authentication is handled entirely by SSH. The WebSocket is same-origin (served from the same host); no cross-origin access is enabled.

For a hostile or shared network, the recommended posture is: `ENABLE_SYSTEM_CONTROLS=0`, `CODE_SERVER_AUTH=password`, and the manager behind an authenticating reverse proxy (or firewalled to trusted hosts).

## Accessing from other devices

Once running, open `http://<raspberry-pi-ip>:3000` from any browser on the same network. The manager UI shows the Pi's IP address in the top bar for easy sharing.
