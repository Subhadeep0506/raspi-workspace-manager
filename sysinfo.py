"""
System metrics + machine-control helpers for the dashboard.

Design goals:
  * Read Linux /proc and /sys and a few tiny commands (vcgencmd, ip) FIRST.
  * Fall back to psutil ONLY when a native source is unavailable (e.g. a non-Linux
    dev machine). psutil is optional and never required.
  * Degrade gracefully: any field that cannot be read becomes None instead of
    raising, so the API/UI just shows a "—" placeholder.

Rates (CPU %, network throughput, disk I/O, per-process CPU %) are computed from
the delta between successive calls, using a small module-level state cache plus a
monotonic clock. The first call primes the cache (rates read 0 / a short sample).
"""

import os
import platform
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

try:
    import psutil as _psutil

    _PSUTIL = True
except ImportError:  # optional
    _psutil = None
    _PSUTIL = False

try:
    import pwd as _pwd  # POSIX-only; used to resolve process owners
except ImportError:
    _pwd = None

IS_LINUX = platform.system() == "Linux"
_PROC = Path("/proc")
_SYS = Path("/sys")

# Rate/delta state carried between collect_metrics() calls.
_state: dict = {"cpu": None, "net": None, "disk": None, "proc": None}


# --------------------------------------------------------------------------- #
# Low-level safe readers
# --------------------------------------------------------------------------- #
def _read_text(path) -> str | None:
    try:
        return Path(path).read_text(errors="replace")
    except Exception:
        return None


def _read_int(path) -> int | None:
    t = _read_text(path)
    if t is None:
        return None
    try:
        return int(t.strip())
    except ValueError:
        return None


def _run(cmd: list[str], timeout: float = 2.0) -> str | None:
    """Run a command, return trimmed stdout on success, else None."""
    if not shutil.which(cmd[0]):
        return None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return None


def _first_float(text: str | None):
    if not text:
        return None
    m = re.search(r"[-+]?\d*\.?\d+", text)
    return float(m.group()) if m else None


# --------------------------------------------------------------------------- #
# CPU
# --------------------------------------------------------------------------- #
def _read_cpu_times():
    """Return (aggregate (total, idle), {cpuN: (total, idle)}) from /proc/stat."""
    t = _read_text("/proc/stat")
    if not t:
        return None
    agg = None
    per: dict[str, tuple[int, int]] = {}
    for line in t.splitlines():
        if not line.startswith("cpu"):
            break
        parts = line.split()
        try:
            nums = [int(x) for x in parts[1:]]
        except ValueError:
            continue
        # user nice system idle iowait irq softirq steal guest guest_nice
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        if parts[0] == "cpu":
            agg = (total, idle)
        else:
            per[parts[0]] = (total, idle)
    if agg is None:
        return None
    return agg, per


def _cpu_pct(prev, cur):
    if not prev or not cur:
        return None
    dt = cur[0] - prev[0]
    di = cur[1] - prev[1]
    if dt <= 0:
        return None
    return round(100.0 * (dt - di) / dt, 1)


def _cpu_freqs():
    """Current per-core frequency in Hz from scaling_cur_freq (kHz)."""
    freqs = []
    base = _SYS / "devices/system/cpu"
    if not base.exists():
        return freqs
    i = 0
    while True:
        f = base / f"cpu{i}" / "cpufreq" / "scaling_cur_freq"
        v = _read_int(f)
        if v is None:
            break
        freqs.append(v * 1000)  # kHz -> Hz
        i += 1
    return freqs


def _loadavg():
    t = _read_text("/proc/loadavg")
    if not t:
        if _PSUTIL and hasattr(os, "getloadavg"):
            try:
                return {"load": list(os.getloadavg()), "procs_running": None, "procs_total": None}
            except Exception:
                return {}
        return {}
    parts = t.split()
    load = [float(x) for x in parts[:3]] if len(parts) >= 3 else None
    running = total = None
    if len(parts) >= 4 and "/" in parts[3]:
        r, tot = parts[3].split("/")
        running, total = int(r), int(tot)
    return {"load": load, "procs_running": running, "procs_total": total}


# --------------------------------------------------------------------------- #
# Memory
# --------------------------------------------------------------------------- #
def _meminfo() -> dict:
    t = _read_text("/proc/meminfo")
    if not t:
        return {}
    d = {}
    for line in t.splitlines():
        k, _, rest = line.partition(":")
        v = rest.strip().split()
        if v:
            try:
                d[k] = int(v[0]) * 1024  # kB -> bytes
            except ValueError:
                pass
    return d


def _memory() -> dict:
    mi = _meminfo()
    if mi:
        total = mi.get("MemTotal")
        avail = mi.get("MemAvailable")
        free = mi.get("MemFree")
        cached = mi.get("Cached", 0) + mi.get("SReclaimable", 0)
        buffers = mi.get("Buffers", 0)
        if total is not None and avail is not None:
            used = total - avail
        elif total is not None and free is not None:
            used = total - free
        else:
            used = None
        stot = mi.get("SwapTotal")
        sfree = mi.get("SwapFree")
        sused = (stot - sfree) if stot is not None and sfree is not None else None
        return {
            "total": total,
            "used": used,
            "free": free,
            "available": avail,
            "buffers": buffers,
            "cached": cached,
            "percent": round(100 * used / total, 1) if total and used is not None else None,
            "swap_total": stot,
            "swap_used": sused,
            "swap_free": sfree,
            "swap_percent": round(100 * sused / stot, 1) if stot and sused is not None else None,
        }
    if _PSUTIL:
        vm = _psutil.virtual_memory()
        sm = _psutil.swap_memory()
        return {
            "total": vm.total,
            "used": vm.total - vm.available,
            "free": vm.free,
            "available": vm.available,
            "buffers": getattr(vm, "buffers", None),
            "cached": getattr(vm, "cached", None),
            "percent": vm.percent,
            "swap_total": sm.total,
            "swap_used": sm.used,
            "swap_free": sm.free,
            "swap_percent": sm.percent,
        }
    return {}


# --------------------------------------------------------------------------- #
# Temperatures / Raspberry Pi health
# --------------------------------------------------------------------------- #
def _thermal_zones():
    zones = []
    base = _SYS / "class/thermal"
    if base.exists():
        for zone in sorted(base.glob("thermal_zone*")):
            milli = _read_int(zone / "temp")
            if milli is None:
                continue
            ztype = _read_text(zone / "type")
            zones.append(
                {"name": (ztype or zone.name).strip(), "temp_c": round(milli / 1000.0, 1)}
            )
    if not zones and _PSUTIL and hasattr(_psutil, "sensors_temperatures"):
        try:
            for label, entries in _psutil.sensors_temperatures().items():
                for e in entries:
                    zones.append({"name": e.label or label, "temp_c": round(e.current, 1)})
        except Exception:
            pass
    return zones


_THROTTLE_BITS = [
    (0, "under_voltage", "Under-voltage", "now"),
    (1, "arm_freq_capped", "ARM frequency capped", "now"),
    (2, "throttled", "Throttled", "now"),
    (3, "soft_temp_limit", "Soft temperature limit", "now"),
    (16, "under_voltage_occurred", "Under-voltage occurred", "since_boot"),
    (17, "arm_freq_capped_occurred", "ARM frequency capping occurred", "since_boot"),
    (18, "throttled_occurred", "Throttling occurred", "since_boot"),
    (19, "soft_temp_limit_occurred", "Soft temperature limiting occurred", "since_boot"),
]


def _rpi_health() -> dict:
    """Raspberry-Pi-specific readings via vcgencmd. Empty on non-Pi hosts."""
    out: dict = {}
    thr = _run(["vcgencmd", "get_throttled"])
    if thr and "throttled=" in thr:
        try:
            val = int(thr.split("=")[1], 16)
            flags = []
            for bit, key, label, when in _THROTTLE_BITS:
                if val & (1 << bit):
                    flags.append({"key": key, "label": label, "when": when})
            out["throttled_hex"] = f"0x{val:x}"
            out["throttle_flags"] = flags
        except (ValueError, IndexError):
            pass
    volt = _run(["vcgencmd", "measure_volts", "core"])
    v = _first_float(volt)
    if v is not None:
        out["core_volt"] = round(v, 4)
    arm = _first_float(_run(["vcgencmd", "measure_clock", "arm"]))
    core = _first_float(_run(["vcgencmd", "measure_clock", "core"]))
    if arm:
        out["arm_clock_hz"] = int(arm)
    if core:
        out["core_clock_hz"] = int(core)
    return out


def _fans():
    fans = []
    base = _SYS / "class/hwmon"
    if base.exists():
        for hw in base.glob("hwmon*"):
            for f in sorted(hw.glob("fan*_input")):
                rpm = _read_int(f)
                if rpm is not None:
                    fans.append({"name": f.name.replace("_input", ""), "rpm": rpm})
    return fans


def _battery():
    base = _SYS / "class/power_supply"
    if not base.exists():
        return None
    for bat in base.glob("BAT*"):
        cap = _read_int(bat / "capacity")
        status = _read_text(bat / "status")
        if cap is not None:
            return {"percent": cap, "status": (status or "").strip() or None}
    if _PSUTIL and hasattr(_psutil, "sensors_battery"):
        try:
            b = _psutil.sensors_battery()
            if b:
                return {
                    "percent": round(b.percent, 1),
                    "status": "Charging" if b.power_plugged else "Discharging",
                }
        except Exception:
            pass
    return None


# --------------------------------------------------------------------------- #
# Disks
# --------------------------------------------------------------------------- #
_PSEUDO_FS = {
    "proc", "sysfs", "devtmpfs", "tmpfs", "devpts", "cgroup", "cgroup2",
    "overlay", "squashfs", "mqueue", "debugfs", "tracefs", "securityfs",
    "pstore", "autofs", "configfs", "fusectl", "hugetlbfs", "binfmt_misc",
    "bpf", "nsfs", "ramfs", "fuse.gvfsd-fuse",
}


def _disks():
    out = []
    seen = set()
    mounts = _read_text("/proc/mounts")
    if mounts:
        for line in mounts.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            dev, mnt, fstype = parts[0], parts[1], parts[2]
            if fstype in _PSEUDO_FS or not dev.startswith("/dev/"):
                continue
            if mnt in seen:
                continue
            seen.add(mnt)
            try:
                st = os.statvfs(mnt)
                total = st.f_blocks * st.f_frsize
                if total == 0:
                    continue
                free = st.f_bavail * st.f_frsize
                used = total - st.f_bfree * st.f_frsize
                out.append(
                    {
                        "device": dev,
                        "mount": mnt,
                        "fstype": fstype,
                        "total": total,
                        "used": used,
                        "free": free,
                        "percent": round(100 * used / total, 1),
                    }
                )
            except Exception:
                continue
    elif _PSUTIL:
        for p in _psutil.disk_partitions(all=False):
            try:
                u = _psutil.disk_usage(p.mountpoint)
                out.append(
                    {
                        "device": p.device,
                        "mount": p.mountpoint,
                        "fstype": p.fstype,
                        "total": u.total,
                        "used": u.used,
                        "free": u.free,
                        "percent": u.percent,
                    }
                )
            except Exception:
                continue
    return out


def _disk_io(now: float):
    """Aggregate read/write bytes-per-sec from /proc/diskstats deltas."""
    t = _read_text("/proc/diskstats")
    if not t:
        return {"read_bps": None, "write_bps": None}
    read_sectors = write_sectors = 0
    for line in t.splitlines():
        f = line.split()
        if len(f) < 10:
            continue
        name = f[2]
        # whole disks only: skip partitions, loop and ram devices
        if name.startswith(("loop", "ram")) or re.search(r"\d$", name):
            continue
        try:
            read_sectors += int(f[5])
            write_sectors += int(f[9])
        except ValueError:
            continue
    cur = (read_sectors * 512, write_sectors * 512, now)
    prev = _state.get("disk")
    _state["disk"] = cur
    if not prev:
        return {"read_bps": 0, "write_bps": 0}
    dt = cur[2] - prev[2]
    if dt <= 0:
        return {"read_bps": 0, "write_bps": 0}
    return {
        "read_bps": max(0, round((cur[0] - prev[0]) / dt)),
        "write_bps": max(0, round((cur[1] - prev[1]) / dt)),
    }


# --------------------------------------------------------------------------- #
# Network
# --------------------------------------------------------------------------- #
def _net_counters():
    """{iface: (rx_bytes, tx_bytes)} from /proc/net/dev."""
    t = _read_text("/proc/net/dev")
    if not t:
        return None
    res = {}
    for line in t.splitlines():
        if ":" not in line:
            continue
        iface, _, data = line.partition(":")
        iface = iface.strip()
        nums = data.split()
        if len(nums) < 16:
            continue
        try:
            res[iface] = (int(nums[0]), int(nums[8]))  # rx_bytes, tx_bytes
        except ValueError:
            continue
    return res


def _net_rates(now: float):
    cur = _net_counters()
    interfaces = []
    if cur is None:
        _state["net"] = None
        return interfaces
    prev = _state.get("net")
    _state["net"] = {"data": cur, "ts": now}
    dt = (now - prev["ts"]) if prev else 0
    for iface, (rx, tx) in sorted(cur.items()):
        rx_bps = tx_bps = 0
        if prev and iface in prev["data"] and dt > 0:
            prx, ptx = prev["data"][iface]
            rx_bps = max(0, round((rx - prx) / dt))
            tx_bps = max(0, round((tx - ptx) / dt))
        interfaces.append(
            {
                "name": iface,
                "rx_bytes": rx,
                "tx_bytes": tx,
                "rx_bps": rx_bps,
                "tx_bps": tx_bps,
                "is_loopback": iface == "lo",
            }
        )
    return interfaces


def _net_addrs():
    """{iface: [ip, ...]} — addresses are fairly static (part of collect_info)."""
    out: dict[str, list] = {}
    js = _run(["ip", "-j", "addr"])
    if js:
        try:
            import json

            for link in json.loads(js):
                name = link.get("ifname")
                addrs = [
                    a.get("local")
                    for a in link.get("addr_info", [])
                    if a.get("local")
                ]
                if name:
                    out[name] = {"addrs": addrs, "state": link.get("operstate")}
        except Exception:
            pass
    if not out and _PSUTIL:
        try:
            stats = _psutil.net_if_stats()
            for name, addrs in _psutil.net_if_addrs().items():
                ips = [a.address for a in addrs if getattr(a, "family", None) in (2, 10, 23)]
                st = stats.get(name)
                out[name] = {"addrs": ips, "state": "up" if (st and st.isup) else "down"}
        except Exception:
            pass
    return out


def primary_ip() -> str:
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "localhost"


# --------------------------------------------------------------------------- #
# Processes
# --------------------------------------------------------------------------- #
def _read_processes(total_jiffies):
    """Return (list of process dicts, {state: count}). CPU% is delta-based."""
    ncpu = os.cpu_count() or 1
    prev = _state.get("proc") or {}
    prev_total = prev.get("_total")
    new_state: dict = {"_total": total_jiffies}
    states: dict[str, int] = {}
    procs = []
    if not _PROC.exists():
        return _read_processes_psutil()
    for entry in _PROC.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        stat = _read_text(entry / "stat")
        if not stat or ")" not in stat:
            continue
        try:
            rparen = stat.rindex(")")
            comm = stat[stat.index("(") + 1 : rparen]
            rest = stat[rparen + 2 :].split()
            state = rest[0]
            pjiff = int(rest[11]) + int(rest[12])  # utime + stime
        except (ValueError, IndexError):
            continue
        states[state] = states.get(state, 0) + 1
        new_state[pid] = pjiff
        cpu = None
        if prev_total and total_jiffies and pid in prev:
            dtot = total_jiffies - prev_total
            if dtot > 0:
                cpu = round(100.0 * ncpu * (pjiff - prev[pid]) / dtot, 1)
        rss = uid = None
        status = _read_text(entry / "status")
        if status:
            # NB: in /proc/<pid>/status, "Uid:" appears *before* "VmRSS:", so we
            # must not break on Uid — keep scanning until both are found. Kernel
            # threads have no VmRSS line, so rss stays None for them (correct).
            for line in status.splitlines():
                if line.startswith("VmRSS:"):
                    try:
                        rss = int(line.split()[1]) * 1024
                    except (ValueError, IndexError):
                        pass
                elif line.startswith("Uid:"):
                    try:
                        uid = int(line.split()[1])
                    except (ValueError, IndexError):
                        pass
                if rss is not None and uid is not None:
                    break
        user = None
        if uid is not None:
            if _pwd:
                try:
                    user = _pwd.getpwuid(uid).pw_name
                except Exception:
                    user = str(uid)
            else:
                user = str(uid)
        procs.append(
            {"pid": pid, "name": comm, "user": user, "cpu": cpu, "mem": rss, "state": state}
        )
    _state["proc"] = new_state
    return procs, states


def _read_processes_psutil():
    if not _PSUTIL:
        return [], {}
    procs = []
    states: dict[str, int] = {}
    for p in _psutil.process_iter(["pid", "name", "username", "cpu_percent", "memory_info", "status"]):
        try:
            info = p.info
            st = info.get("status") or "?"
            states[st] = states.get(st, 0) + 1
            mi = info.get("memory_info")
            procs.append(
                {
                    "pid": info["pid"],
                    "name": info.get("name"),
                    "user": info.get("username"),
                    "cpu": info.get("cpu_percent"),
                    "mem": mi.rss if mi else None,
                    "state": st,
                }
            )
        except Exception:
            continue
    return procs, states


# --------------------------------------------------------------------------- #
# Static host info
# --------------------------------------------------------------------------- #
def _os_release() -> str | None:
    t = _read_text("/etc/os-release")
    if not t:
        return None
    for line in t.splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return None


def _pi_model() -> str | None:
    dt = _read_text("/sys/firmware/devicetree/base/model")
    if dt:
        return dt.replace("\x00", "").strip()
    cpu = _read_text("/proc/cpuinfo")
    if cpu:
        for line in cpu.splitlines():
            if line.startswith("Model"):
                return line.split(":", 1)[1].strip()
    return None


def _cpu_model() -> str | None:
    cpu = _read_text("/proc/cpuinfo")
    if cpu:
        for key in ("model name", "Hardware", "Processor"):
            for line in cpu.splitlines():
                if line.startswith(key):
                    return line.split(":", 1)[1].strip()
    return platform.processor() or None


def _boot_time():
    up = _read_text("/proc/uptime")
    if up:
        try:
            return time.time() - float(up.split()[0])
        except (ValueError, IndexError):
            pass
    if _PSUTIL:
        try:
            return _psutil.boot_time()
        except Exception:
            pass
    return None


def _uptime_seconds():
    up = _read_text("/proc/uptime")
    if up:
        try:
            return float(up.split()[0])
        except (ValueError, IndexError):
            pass
    bt = _boot_time()
    return (time.time() - bt) if bt else None


def collect_info() -> dict:
    """Slow-changing host facts. Fetched once by the UI."""
    freq_base = _SYS / "devices/system/cpu/cpu0/cpufreq"
    fmin = _read_int(freq_base / "cpuinfo_min_freq")
    fmax = _read_int(freq_base / "cpuinfo_max_freq")
    governor = _read_text(freq_base / "scaling_governor")
    mem = _memory()
    return {
        "hostname": platform.node() or None,
        "os": _os_release() or platform.platform(),
        "kernel": platform.release() or None,
        "arch": platform.machine() or None,
        "model": _pi_model(),
        "cpu_model": _cpu_model(),
        "cpu_count": os.cpu_count(),
        "cpu_freq_min_hz": fmin * 1000 if fmin else None,
        "cpu_freq_max_hz": fmax * 1000 if fmax else None,
        "cpu_governor": governor.strip() if governor else None,
        "mem_total": mem.get("total"),
        "swap_total": mem.get("swap_total"),
        "boot_time": _boot_time(),
        "python": platform.python_version(),
        "primary_ip": primary_ip(),
        "net_addrs": _net_addrs(),
        "disks": _disks(),
        "rpi_firmware": _run(["vcgencmd", "version"]),
        "gpu_mem": _first_float(_run(["vcgencmd", "get_mem", "gpu"])),
        "arm_mem": _first_float(_run(["vcgencmd", "get_mem", "arm"])),
        "platform": platform.system(),
        "is_linux": IS_LINUX,
        "psutil": _PSUTIL,
    }


# --------------------------------------------------------------------------- #
# Live metrics (the polled endpoint)
# --------------------------------------------------------------------------- #
def collect_metrics() -> dict:
    """Live, fast-changing metrics. Polled by the UI (~2s)."""
    now = time.monotonic()

    # --- CPU (aggregate + per-core) ---
    cur = _read_cpu_times()
    prev = _state.get("cpu")
    if cur and prev is None:
        # First call ever: take a brief second sample so we return a real value.
        time.sleep(0.09)
        prev = cur
        cur = _read_cpu_times()
    cpu_pct = per_core = None
    total_jiffies = None
    if cur:
        agg_cur, per_cur = cur
        total_jiffies = agg_cur[0]
        agg_prev, per_prev = prev if prev else (None, {})
        cpu_pct = _cpu_pct(agg_prev, agg_cur)
        per_core = []
        for k in sorted(per_cur, key=lambda s: int(s[3:] or 0)):
            per_core.append(_cpu_pct(per_prev.get(k), per_cur[k]))
        _state["cpu"] = cur

    procs, pstates = _read_processes(total_jiffies)
    top_cpu = sorted(procs, key=lambda p: (p["cpu"] or 0), reverse=True)[:10]
    top_mem = sorted(procs, key=lambda p: (p["mem"] or 0), reverse=True)[:10]
    # Full list (sorted by CPU desc) so the UI can show every process, scrollable.
    all_procs = sorted(procs, key=lambda p: (p["cpu"] or 0), reverse=True)

    return {
        "timestamp": time.time(),
        "uptime": _uptime_seconds(),
        "cpu": {
            "percent": cpu_pct,
            "per_core": per_core,
            "freqs_hz": _cpu_freqs(),
            **_loadavg(),
        },
        "memory": _memory(),
        "temps": _thermal_zones(),
        "rpi": _rpi_health(),
        "fans": _fans(),
        "battery": _battery(),
        "disks": _disks(),
        "disk_io": _disk_io(now),
        "network": _net_rates(now),
        "processes": {
            "total": len(procs),
            "states": pstates,
            "top_cpu": top_cpu,
            "top_mem": top_mem,
            "all": all_procs,
        },
    }


# --------------------------------------------------------------------------- #
# Controls
# --------------------------------------------------------------------------- #
_SERVICE_RE = re.compile(r"^[a-zA-Z0-9@._:-]{1,100}$")


def _power(action: str) -> dict:
    variants = {
        "reboot": [["systemctl", "reboot"], ["shutdown", "-r", "now"], ["reboot"]],
        "poweroff": [["systemctl", "poweroff"], ["shutdown", "-h", "now"], ["poweroff"]],
    }
    errors = []
    for cmd in variants[action]:
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return {"ok": True, "message": f"{action} initiated ({' '.join(cmd)})"}
            errors.append(
                f"{' '.join(cmd)}: {r.stderr.strip() or r.stdout.strip() or f'exit {r.returncode}'}"
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"{' '.join(cmd)}: {e}")
    msg = "; ".join(errors) or f"No usable command found for {action}"
    return {"ok": False, "message": msg}


def reboot() -> dict:
    return _power("reboot")


def poweroff() -> dict:
    return _power("poweroff")


def kill_process(pid: int, sig: int = signal.SIGTERM) -> dict:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return {"ok": False, "message": "pid must be an integer"}
    if pid <= 1:
        return {"ok": False, "message": "Refusing to signal pid <= 1"}
    if pid == os.getpid():
        return {"ok": False, "message": "Refusing to kill the manager itself"}
    try:
        os.kill(pid, sig)
        return {"ok": True, "message": f"Sent signal {sig} to pid {pid}"}
    except ProcessLookupError:
        return {"ok": False, "message": f"No such process {pid}"}
    except PermissionError:
        return {"ok": False, "message": f"Permission denied signalling pid {pid}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e)}


def service_action(name: str, action: str) -> dict:
    if action not in ("restart", "start", "stop", "status", "enable", "disable"):
        return {"ok": False, "message": f"Invalid action '{action}'"}
    if not _SERVICE_RE.match(name or ""):
        return {"ok": False, "message": "Invalid service name"}
    if not shutil.which("systemctl"):
        return {"ok": False, "message": "systemctl is not available on this host"}
    # start/stop/restart/enable/disable need root; status is read-only. When we
    # are not root, prefix `sudo -n` (non-interactive) so a sudoers drop-in can
    # grant exactly these commands — otherwise it fails fast with a clear error.
    argv = ["systemctl", action, name]
    if action != "status" and getattr(os, "geteuid", lambda: 0)() != 0:
        argv = ["sudo", "-n", *argv]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        ok = r.returncode == 0
        out = (r.stdout or r.stderr or "").strip()
        if not ok and ("password is required" in out.lower() or "not allowed" in out.lower()):
            out += "\n(insufficient privilege — run install.sh's sudoers step to grant this)"
        return {"ok": ok, "message": out or (f"{action} {name} ok" if ok else f"exit {r.returncode}")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e)}
