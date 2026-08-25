# Workspace Manager

A lightweight, self-hosted workspace manager for [code-server](https://github.com/coder/code-server) on a Raspberry Pi (or any Linux box). Accessible from any device on your local network.

## What it does

- **Create** workspaces — empty folder, git clone, or import an existing path
- **Start / Stop** individual `code-server` instances on demand
- **Open** any workspace in the browser in one click
- **Delete** workspaces (optionally wiping files from disk)
- **Auto-restart** previously-running workspaces when the manager reboots
- Clean web UI — works from a phone, tablet, or laptop on the same network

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
| `BASE_PORT` | `8090` | First port to allocate for code-server |
| `MAX_PORT` | `8190` | Last port in the allocation range |
| `CODE_SERVER_BIN` | `code-server` | Path or name of the code-server binary |
| `CODE_SERVER_AUTH` | `none` | code-server `--auth` value (`none` or `password`) |
| `STATE_FILE` | `./state.json` | JSON file used to persist workspace state |

### Example: custom workspaces directory

```bash
WORKSPACES_DIR=/mnt/usb/projects PORT=3000 ./start.sh
```

## Project structure

```
workspace-manager/
├-- main.py          # FastAPI backend (~220 lines)
├-- static/
│   └-- index.html   # Single-page UI (Tailwind CDN + vanilla JS)
├-- requirements.txt # fastapi + uvicorn only
├-- start.sh         # Quick-start script
└-- install.sh       # Auto-install as systemd service
```

## Security note

By default, `CODE_SERVER_AUTH=none` — any device on your network can access any workspace without a password. This is fine for a home/private LAN. To require a password, set `CODE_SERVER_AUTH=password` and configure code-server's password via its own `~/.config/code-server/config.yaml`.

## Accessing from other devices

Once running, open `http://<raspberry-pi-ip>:3000` from any browser on the same network. The manager UI shows the Pi's IP address in the top bar for easy sharing.
