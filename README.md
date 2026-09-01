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
- **Metrics history** — the CPU / memory / temperature / load / network / disk series are persisted to SQLite and charted over **1h – 30d**, alongside a throttle / under-voltage **event timeline** (see [Metrics history &amp; alerts](#metrics-history--alerts))
- **Alerts** — threshold rules delivered to [ntfy](https://ntfy.sh) and browser notifications, edited live in a dashboard card (see [Metrics history &amp; alerts](#metrics-history--alerts))
- **Controls** — Reboot, Shutdown, and restart-a-service (see [System controls](#system-controls))

Non-Linux hosts (e.g. a Windows/macOS dev machine) degrade gracefully: unavailable metrics show `—` and a "limited metrics on this platform" hint, with `psutil` filling in what it can.

### Workspace manager (Workspaces tab)

- **Create** workspaces — empty folder, git clone, or import an existing path
- **Pick a workspace type** at creation: **code-server** (VS Code in the browser) or **[Jupyter Lab](#jupyter-lab-workspaces)**
- **Start / Stop** individual instances on demand
- **Open** any workspace in the browser in one click
- **Delete** workspaces (optionally wiping files from disk)
- **Auto-restart** previously-running workspaces when the manager reboots
- **Idle auto-stop** (per-workspace, opt-in) — reclaim RAM by stopping a workspace after it has had no active connections and low CPU for a timeout (see [Idle auto-stop](#idle-auto-stop))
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
- **Copy / paste** — since `Ctrl+C` is SIGINT in a terminal, copy with **`Ctrl+Shift+C`** (or `Ctrl+Insert`, or right-click a selection) and paste with **`Ctrl+Shift+V`** (or `Shift+Insert`, or right-click). Plain **`Ctrl+V`** also pastes the system clipboard via the browser's native paste. Over plain-HTTP LAN the async clipboard is blocked, so `Ctrl+Shift+V` falls back to text you copied *within* the terminal — use `Ctrl+V` (or serve over HTTPS) to paste from other apps
- Requires an SSH server on the target (`sudo apt install openssh-server && sudo systemctl enable --now ssh`) and the `ssh` client on the host (ships with Raspberry Pi OS)

The tab is hidden on non-Linux hosts (the terminal uses the stdlib `pty` module, which is Linux/Unix only).

### Services (Services tab, Linux only)

A **systemd** control panel for the host's services.

- **List** every service unit with its active / sub state and description, with a live **filter** box
- **Start / Stop / Restart / Enable / Disable** any unit (these are **gated** — see [Authentication](#authentication-the-password-gate))
- Stream a unit's logs live with **`journalctl -u <unit> -f`** in an in-panel viewer that stops when you close it
- Listing and status are **read-only and open**; only the state-changing actions require login (and the sudoers grant below to work as the non-root service user)

### Updates (Updates tab, Debian/Raspberry Pi OS)

An **apt** update panel.

- **List upgradable packages** (`apt list --upgradable`) with current → available versions — read-only, no root needed
- **Refresh** streams `apt-get update` and **Upgrade all** streams `apt-get -y upgrade` live into an output pane; both are **gated** and survive tab switches
- Shows the time and result of the last refresh

## Prerequisites

```bash
# On the Pi
sudo apt update && sudo apt install python3 python3-pip git -y

# Install code-server (if not already installed)
curl -fsSL https://code-server.dev/install.sh | sh
```

To also enable the **[Jupyter Lab workspace type](#jupyter-lab-workspaces)**, install it globally with [uv](https://docs.astral.sh/uv/) (`install.sh` does this for you; only needed for the manual quick-start):

```bash
# Installs uv if missing, then JupyterLab globally (no PEP 668 / pip --user hassle)
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install jupyterlab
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
| `JUPYTER_BIN` | `jupyter-lab` | Path or name of the JupyterLab binary (the entry point `uv tool install jupyterlab` exposes). Drives the [Jupyter workspace type](#jupyter-lab-workspaces); if not found, that type is hidden |
| `CODE_SERVER_CERT` | _(unset)_ | TLS cert for code-server. When set (with the key below) workspaces are served over **HTTPS** — required for notebook/markdown rendering (see below). `install.sh` sets this automatically |
| `CODE_SERVER_CERT_KEY` | _(unset)_ | TLS private key matching `CODE_SERVER_CERT` |
| `STATE_FILE` | `./state.json` | JSON file used to persist workspace state |
| `ENABLE_SYSTEM_CONTROLS` | `1` | Master switch for Reboot / Shutdown / Kill / service controls. Set to `0` (or `false`/`no`/`off`) to disable — endpoints return `403` and the UI hides the buttons |
| `WSMGR_PASSWORD` | _(unset)_ | Password that **gates every host-mutating action** (reboot/shutdown/kill, service control, apt refresh/upgrade, systemctl, alert/idle config writes). **Unset = fail-closed:** those actions return `401` and stay locked. Read-only endpoints are unaffected. See [Authentication](#authentication-the-password-gate) |
| `WSMGR_SESSION_SECRET` | _(random per boot)_ | HMAC key for the signed session cookie. Leave unset and a fresh random key is generated each boot (logins simply drop on restart); set a stable value to keep sessions valid across restarts |
| `SAMPLE_MS` | `2000` | How often the server samples host metrics. One server-side sampler feeds the dashboard poll, history, alerts, and idle checks (so metrics work with no browser open) |
| `HIST_RAW_MS` | `30000` | How often a raw history row is persisted to SQLite (the sampler runs more often; only every `HIST_RAW_MS` is written, to spare the SD card) |
| `HIST_RAW_KEEP_H` | `2` | Hours to keep raw history rows before pruning (rolled up to 1-minute averages) |
| `HIST_MIN_KEEP_D` | `7` | Days to keep 1-minute rows before pruning (rolled up to hourly averages) |
| `HIST_HOUR_KEEP_D` | `30` | Days to keep hourly rows (and the event timeline) before pruning |
| `IDLE_CPU_PCT` | `3.0` | CPU% below which a workspace counts as idle for [auto-stop](#idle-auto-stop) (combined with having no active connections) |

### Example: custom workspaces directory

```bash
WORKSPACES_DIR=/mnt/usb/projects PORT=3000 ./start.sh
```

### Example: read-only dashboard (no controls)

```bash
ENABLE_SYSTEM_CONTROLS=0 ./start.sh
```

### HTTPS for code-server (notebooks &amp; Markdown preview)

code-server renders **Jupyter notebooks** and the **Markdown preview** inside webviews that register a *service worker*. Browsers only allow service workers over a **trusted secure context** — plain `http://<lan-ip>` is not one, so over the LAN these features silently fail to render (`Could not register service worker … SSL certificate error`). Accessing via `http://localhost` works because loopback is exempt, which is why it looks fine on the Pi itself but not from another device.

To fix this, `install.sh` provisions HTTPS for the spawned code-server instances automatically, using [mkcert](https://github.com/FiloSottile/mkcert):

- It installs `mkcert` (and `libnss3-tools`) if missing, creates a **local CA**, and issues a cert covering the Pi's LAN IP, `localhost`, and `<hostname>.local`.
- The cert/key land in `~/.config/workspace-manager/` and are passed to code-server via `CODE_SERVER_CERT` / `CODE_SERVER_CERT_KEY`; the manager then links to workspaces over `https://`.

**One-time per client browser** — because a click-through of a cert warning is *not* enough for service workers, you must trust the local CA on each device you browse from:

1. Find the CA on the Pi: `mkcert -CAROOT` → e.g. `~/.local/share/mkcert/rootCA.pem`.
2. Copy `rootCA.pem` to the client (download it via the **Files** tab, or `scp`).
3. On Windows: double-click → *Install Certificate* → *Local Machine* → *Trusted Root Certification Authorities*. On macOS/Linux with mkcert installed, run `mkcert -install` after copying `CAROOT` there. Restart the browser.

Once the CA is trusted, notebooks and Markdown preview render, with no warnings. If the Pi's IP later changes (DHCP), re-run `install.sh` to reissue the cert — because it's signed by the same CA, no re-trust is needed on clients. On a dev box without `mkcert`/`openssl`, code-server stays on plain HTTP and everything except those webview features works.

### Jupyter Lab workspaces

Besides code-server, a workspace can be a **[Jupyter Lab](https://jupyter.org/)** instance. Pick the type with the icon chooser at the top of the **New Workspace** dialog; everything else (folder source, start/stop, open, logs, delete, autostart) works the same for both.

**One global JupyterLab, many environments.** A single JupyterLab install (`jupyter-lab`) serves the UI for every Jupyter workspace — but each workspace's **notebooks run in a Python environment you pick at creation**, so different workspaces can use different interpreters.

- When you choose **Jupyter Lab**, an **Environment** dropdown appears, auto-populated with interpreters the manager discovers (`~/.virtualenvs/*`, `~/venvs/*`, `~/.venv`, each workspace's `.venv`, conda/mamba envs, and the system Python). Pick one, or choose **Custom path…** and type the path to an env root or a `python` binary.
- The chosen env is registered as a Jupyter **kernelspec** named `wsmgr-<workspace>` (`ipykernel` is installed into it via `uv` first if missing — that's the *only* thing the manager adds), and JupyterLab launches with it as the notebook's default kernel. The env must **already exist**; the manager never creates one.
- **Open** lands on `https://<pi-ip>:<port>/lab` (HTTPS when the shared cert is configured — see above; plain HTTP otherwise). Stopping/starting relaunches from the stored type + env, and **autostart** restores it after a reboot. Deleting the workspace also removes its `wsmgr-<workspace>` kernelspec.

**Setup.** `install.sh` installs JupyterLab **globally** for the app user with [uv](https://docs.astral.sh/uv/) — `uv tool install jupyterlab` — installing `uv` itself first if it isn't present (both land on `~/.local/bin`, already on the service `PATH`). Using uv avoids Bookworm's [PEP 668](https://peps.python.org/pep-0668/) *externally-managed-environment* block that trips `pip --user`. It's best-effort: if uv or JupyterLab can't be installed, the Jupyter type is simply hidden (a "JupyterLab not found" badge shows), exactly like a missing code-server — nothing else is affected. To install it yourself later: `uv tool install jupyterlab`.

> **No auth (LAN-trusted).** Jupyter runs **token-less** (`--IdentityProvider.token=`), matching this app's `code-server --auth none` posture — anyone on your network can open any Jupyter workspace. See [Security posture](#security-posture).

### Metrics history &amp; alerts

The dashboard's **History** and **Alerts** cards turn the live metrics into a persisted, alertable time-series — all with the **stdlib** (`sqlite3`, `urllib`), **no new dependencies**.

**History &amp; the event timeline.** A single server-side sampler writes metrics to `workspaces.db` and rolls them up to spare the SD card: raw samples → **1-minute averages** → **hourly averages**, pruned on the `HIST_*_KEEP_*` schedule (defaults: raw 2h, minute 7d, hourly 30d — [Configuration](#configuration)). Pick a metric (CPU, memory, temperature, load, net ↓/↑, disk I/O, root usage) and a range (**1h / 6h / 24h / 30d**) and the card charts it from the appropriate tier. Alongside it, a **throttle / under-voltage event timeline** records every *edge* — each time the Pi's under-voltage or throttling flag turns on or off — so you can see brown-outs after the fact even if no browser was open.

**Threshold alerts → ntfy + browser notifications.** In the **Alerts** card you add rules live (stored in SQLite): *metric* `>` / `<` *threshold*, sustained for *duration*, with a *cooldown* between re-fires. When a rule breaches, the manager:

- **POSTs to [ntfy](https://ntfy.sh)** — set the **server** (default `https://ntfy.sh`) and a **topic** in the card. On your phone/desktop, subscribe to that same topic in the ntfy app (or `https://ntfy.sh/<your-topic>`), and pushes arrive with a title, priority, and tags. Self-hosted ntfy works too — just point the server field at it.
- **Fires a browser notification** — click **Enable browser notifications** once (grants the Web Notifications permission); a persistent stream then raises a desktop notification on each alert while the dashboard is open in any tab.

Both channels honour the per-rule cooldown, and every fired alert is also written to the event timeline. Available metrics include `cpu_pct`, `mem_pct`, `temp_c`, `disk_root_pct`, plus the boolean Pi conditions `under_voltage` / `throttled`, and `workspace_down`. Editing rules or the ntfy config is a [gated](#authentication-the-password-gate) action.

### Idle auto-stop

Each workspace has an opt-in **Auto-stop when idle** setting (the clock button on its row). Give it a timeout in minutes and the manager will **stop that workspace to reclaim RAM** once it has been idle that long. "Idle" means **both** conditions hold: **no active TCP connection** to the workspace's port **and** its CPU usage is below `IDLE_CPU_PCT` (default 3%). An open editor/notebook tab or any CPU activity resets the timer.

Auto-stop **does not** disable the workspace's autostart flag — a reboot (or a manual **Start**) brings it right back; it only frees the memory of something you've walked away from. Setting the timeout is a [gated](#authentication-the-password-gate) action; the auto-stop itself runs headless in the server's sampler loop, so it works with no browser connected.

### Richer metrics on non-Linux hosts (optional)

The dashboard needs no extra packages on Linux/Pi. On a non-Linux dev machine you can optionally install `psutil` to fill in metrics that would otherwise be blank:

```bash
pip3 install --user psutil
```

## Authentication (the password gate)

Read-only features stay open on the trusted LAN, but **every host-mutating action is gated behind a password**. Set one with **`WSMGR_PASSWORD`** (see [Configuration](#configuration)); the auth uses only the **stdlib** (`hmac`, `hashlib`, `secrets`) — no new dependencies, no external identity provider.

- **What's gated:** Reboot / Shutdown / Kill, restart-a-service, all **Services** actions (start/stop/restart/enable/disable + journal stream), all **Updates** actions (apt refresh/upgrade), and settings writes (alert rules, ntfy config, per-workspace idle config).
- **What stays open:** every read-only endpoint — metrics, history, the event timeline, the service and package *listings*, the Files tab, and the Terminal (which authenticates via SSH itself). Existing **workspace create / start / stop / delete** are also unchanged (not gated), to keep that workflow friction-free.
- **How it works:** logging in checks the password with `hmac.compare_digest` and sets an **HttpOnly, signed session cookie** (`wsmgr_session`, an HMAC over an expiry). The cookie flows automatically to fetch, SSE, and WebSocket requests, so streaming endpoints are covered by the same gate. In the UI a **lock indicator** in the top bar shows the state; any gated action while logged-out pops a **login modal** and then replays the original request. A **Logout** button clears the session.
- **Fail-closed:** if `WSMGR_PASSWORD` is **unset**, gated actions don't silently run as open — they return `401 "Set WSMGR_PASSWORD to enable this action"`. Powerful actions are simply unavailable until you configure a password. `ENABLE_SYSTEM_CONTROLS=0` still disables the relevant controls entirely, on top of the gate.

`install.sh` writes `WSMGR_PASSWORD` (and an optional stable `WSMGR_SESSION_SECRET`) into a root-owned `/etc/workspace-manager.env` (mode `0600`), loaded by the unit — so the secret never lands in the world-readable service file:

```bash
# Set a password when installing (note the -E so sudo keeps the variable):
WSMGR_PASSWORD='choose-a-strong-one' sudo -E bash install.sh
```

## System controls

The dashboard can **reboot** or **shut down** the host, **kill** a process, and **restart a systemd service**. These are convenience actions with safety rails, not a hardened admin panel:

- Every destructive action requires a **double-confirm** in the UI **and** a login when `WSMGR_PASSWORD` is set (see [Authentication](#authentication-the-password-gate)).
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

### Privilege for the Services &amp; Updates panels (sudoers drop-in)

The **Services** and **Updates** tabs run `systemctl start|stop|restart|enable|disable`, `journalctl -u`, and `apt-get update` / `apt-get -y upgrade` — all of which need root. The backend invokes them via `sudo -n` (non-interactive), so `install.sh` installs an **opt-in, least-privilege sudoers drop-in** at `/etc/sudoers.d/workspace-manager` granting the service user **NOPASSWD** for *exactly* those commands (and `env_keep` for `DEBIAN_FRONTEND` so unattended upgrades don't prompt). The file is validated with `visudo -cf` before it's installed, and removed by `install.sh uninstall`.

- Skip it with `INSTALL_SUDOERS=0` (or `ENABLE_SYSTEM_CONTROLS=0` for a read-only dashboard). Without the grant, those actions surface a clear **"insufficient privilege — run install.sh's sudoers step"** message instead of hanging on a password prompt.
- It grants nothing beyond those specific commands, and is fully revocable — just delete the file.

> **Security caveat:** these actions are gated by the [password](#authentication-the-password-gate), but Reboot / Shutdown remain sensitive. With `WSMGR_PASSWORD` **unset** they are fail-closed (unavailable); with it set, anyone who knows the password on your LAN can reboot, shut down, or upgrade the host. On a trusted home network that's the point; if it isn't, set `ENABLE_SYSTEM_CONTROLS=0`, put the manager behind an authenticating reverse proxy, or restrict network access.

## Project structure

```
workspace-manager/
├-- main.py            # FastAPI backend — workspaces + /api/system|files|terminal|services|apt/* + auth + Jinja render
├-- sysinfo.py         # Metric collectors (/proc, /sys, vcgencmd) + control helpers (systemctl/service_action)
├-- templates/         # Jinja2 templates (server-rendered shell)
│   ├-- base.html      #   HTML head (Tailwind CDN + styles.css) + blocks
│   ├-- index.html     #   extends base; includes the partials + boot script (+ xterm CDN)
│   ├-- macros.html    #   reusable card() shell macro
│   └-- partials/      #   _sidebar, _topbar, _dashboard, _workspaces, _services, _apt, _files, _terminal, _modals, _log_drawer
├-- static/
│   ├-- app.js         # Client logic — metrics poll + history/alerts, services/apt panels, files, xterm SSH, auth modal
│   └-- styles.css     # Keyframes, responsive workspace/files-table rules, xterm sizing, scrollbars
├-- requirements.txt   # fastapi + uvicorn + jinja2 + python-multipart (psutil optional, not required)
├-- workspaces.db      # SQLite (WAL) — workspace state, metrics history, event timeline, alert rules, settings
├-- start.sh           # Quick-start script
└-- install.sh         # Auto-install as systemd service (+ secrets env file & sudoers drop-in)
```

> The Files explorer (uploads) needs `python-multipart`; the Terminal uses stdlib `pty` plus the WebSocket support already bundled with `uvicorn[standard]`. History, alerts, auth, and the services/apt streams all use the **standard library only** (`sqlite3`, `hmac`, `urllib`, `asyncio`) — `requirements.txt` is unchanged. xterm.js loads from a CDN — no build step, matching the Tailwind-CDN approach.

## Security posture

The manager is built for a **trusted LAN**. Its **read-only** surface (metrics, history, listings) has **no application-level authentication** — the same assumption behind `CODE_SERVER_AUTH=none`. **Host-mutating actions, however, are gated** behind [`WSMGR_PASSWORD`](#authentication-the-password-gate) and fail-closed when it's unset. Know what that means for each feature:

- **Host management (system controls, Services, Updates, settings)** — gated by the password when set; **unavailable** (fail-closed) when unset. This is the one authenticated surface. The Services/Updates actions additionally need the [sudoers drop-in](#privilege-for-the-services--updates-panels-sudoers-drop-in) to work as the non-root service user. Choose a strong `WSMGR_PASSWORD` and keep the manager off untrusted networks.

- **Workspaces / code-server** — by default `CODE_SERVER_AUTH=none`, so any device on your network can open any workspace without a password. Set `CODE_SERVER_AUTH=password` and configure code-server's own `~/.config/code-server/config.yaml` to require one.
- **Workspaces / Jupyter Lab** — spawned **token-less** to match the code-server posture above, so any device on your network can open any Jupyter workspace and run code as the app OS user. Notebooks execute in the env you picked at creation; `ipykernel` is installed there via `uv` and a `--user` kernelspec is registered — all as the app user. There's no per-workspace password; if that isn't acceptable, put the manager behind an authenticating reverse proxy or restrict network access.
- **Files tab** — the file API is **unauthenticated** and runs as the app OS user across the whole LAN. Anyone who can reach the manager can **read, write, upload, and delete any file that user can**, anywhere on the filesystem (there is intentionally no jail). This is the largest blast radius in the app. If that isn't acceptable, put the manager behind an authenticating reverse proxy or restrict network access.
- **Terminal tab** — this is the **safest** part: it never accepts a password itself. Creating a session spawns the real `ssh` client, so a valid SSH credential on the target host is required and authentication is handled entirely by SSH. The WebSocket is same-origin (served from the same host); no cross-origin access is enabled.

For a hostile or shared network, the recommended posture is: a strong `WSMGR_PASSWORD` (or `ENABLE_SYSTEM_CONTROLS=0` to drop host controls entirely), `CODE_SERVER_AUTH=password`, and the manager behind an authenticating reverse proxy (or firewalled to trusted hosts).

## Accessing from other devices

Once running, open `http://<raspberry-pi-ip>:3000` from any browser on the same network. The manager UI shows the Pi's IP address in the top bar for easy sharing.
