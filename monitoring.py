"""
monitoring.py — Live CPU/RAM/disk/GPU/VM snapshot for the resource panel
(admin-only by default, optionally also on the public page). No historical
tracking, just a fresh reading each time the page loads/auto-refreshes.
"""
import json
import logging
import os
import subprocess
import threading
import time
from datetime import datetime, timezone

import psutil

_logger = logging.getLogger(__name__)

# Pseudo/virtual filesystems to skip when listing disks - psutil.disk_partitions(all=False)
# already filters most of these, but this is extra insurance across platforms/setups.
_IGNORED_FSTYPES = {
    "tmpfs", "devtmpfs", "proc", "sysfs", "devfs", "overlay", "squashfs",
    "autofs", "cgroup", "cgroup2", "debugfs", "tracefs", "mqueue",
    "hugetlbfs", "pstore", "bpf", "binfmt_misc", "securityfs", "configfs",
    "fusectl", "rpc_pipefs", "nsfs",
}

# Per-disk read/write byte counters from the previous call, keyed by the same device
# key used to look them up in psutil.disk_io_counters(perdisk=True) (e.g.
# "PhysicalDrive0" on Windows) - one entry per disk instead of one global baseline,
# since each disk's rate needs its own delta. A disk's entry stays None until its
# second reading has something to compare against.
_perdisk_io_cache = {}

# Same idea for network throughput (aggregate across all interfaces).
_net_cache = {"time": None, "sent_bytes": None, "recv_bytes": None}

# The throughput rates themselves, as the background loop last computed them. A rate
# is a delta between two readings, and when every caller computed its own - request
# threads, the health loop, the Discord bot - each one moved the shared baseline for
# all the others: two callers milliseconds apart turned a steady transfer into a spike
# and a false high-load badge. The loop now takes the readings, one per tick, and
# callers read the result. disk_io is keyed like _perdisk_io_cache ("PhysicalDriveN").
_RATES_CACHE = {"network": None, "disk_io": {}, "updated_at": None}

# Best-effort Windows-only data that requires a PowerShell/CIM subprocess call (CPU
# temperature, per-disk temperature/drive-letter mapping, Hyper-V VMs) - populated by
# a background thread (see start_background_refresh()) instead of queried live inside
# a request handler, per the project's standing rule against slow I/O in the request
# path. Empty/None by default, which is exactly correct on non-Windows (nothing ever
# populates it there, and every reader already treats "no data" as "feature not
# available here" the same way GPU detection does when there's no NVIDIA card.
_WINDOWS_CACHE = {"vms": [], "cpu_temp_c": None, "disk_details": {}, "updated_at": None}

# Cross-platform CPU utilisation, refreshed by the same background thread. psutil
# offers two forms: cpu_percent(interval=N) *sleeps* N seconds to measure a window,
# and cpu_percent(interval=None) returns usage since the previous call without
# blocking at all. get_resource_snapshot() used the blocking form, which put a fixed
# 0.2s stall into every public page load and every 10s auto-refresh of the resources
# page - small, but squarely the kind of thing the "no slow I/O in a request handler"
# rule exists to keep out of the request path. The thread now owns the sampling and
# request handlers read this, exactly like _WINDOWS_CACHE above.
_CPU_CACHE = {"per_core": [], "updated_at": None, "sampled_at": None, "max_age": None}

# A cpu_percent(interval=None) window shorter than this is too small to mean
# anything - and psutil's very first call for a process always answers 0.0 whatever
# the real load is, so the first sample is a baseline, never a reading.
MIN_CPU_SAMPLE_WINDOW_SECONDS = 1.0

# What the blocking fallback below samples over, when no background reading exists
# yet. Same value get_resource_snapshot() used to block for on every single call.
CPU_FALLBACK_SAMPLE_SECONDS = 0.2

# Disk usage for every mounted volume, refreshed by the background loop on a thread of
# its own (see _dispatch_disk_refresh()). psutil.disk_partitions()/disk_usage() used to
# run inside get_resource_snapshot() on every call - the Server tab, the kiosk, the
# device API and the main page's high-load badge - and on Windows a spun-down disk or a
# mapped network drive that has gone away can hold that call for seconds. `generation`
# is bumped by clear_caches(), so a refresh that started before a clear can't publish
# into the emptied cache afterwards.
_DISK_CACHE = {"disks": [], "updated_at": None, "generation": 0}
_disk_job = {"running": False, "token": None}
_disk_job_lock = threading.Lock()

# Volume labels, keyed by device. A partition's label doesn't change while the
# machine is running, and looking it up is the one part of a disk snapshot that can
# genuinely stall: on Windows GetVolumeInformationW against a spun-down drive blocks
# until it spins up. Looked up once per device per process instead of on every page
# load. A None result is cached too - "this device has no label" is an answer.
_volume_label_cache = {}


def _severity(percent):
    if percent >= 85:
        return "crit"
    if percent >= 60:
        return "warn"
    return "ok"


def _refresh_cpu_cache():
    """Publishes a fresh non-blocking CPU reading for request handlers to read.
    Skips publishing when the window since the previous sample was too short to be
    meaningful (which is exactly what the first call after startup is)."""
    per_core = psutil.cpu_percent(interval=None, percpu=True) or []
    now = time.time()
    previous = _CPU_CACHE["sampled_at"]
    if previous is not None and now - previous >= MIN_CPU_SAMPLE_WINDOW_SECONDS:
        _CPU_CACHE["per_core"] = per_core
        _CPU_CACHE["updated_at"] = now
    _CPU_CACHE["sampled_at"] = now


def _published_recently(updated_at):
    """Whether something the background loop stamped at `updated_at` is still current.
    max_age is set when the loop starts; without a loop, any published value counts."""
    max_age = _CPU_CACHE["max_age"]
    return updated_at is not None and (max_age is None or time.time() - updated_at <= max_age)


def _get_cpu_percentages():
    """Per-core CPU usage, from the background cache when it has a fresh reading.

    Falls back to a live blocking sample when nothing has published yet (the first
    seconds after startup, a caller that never started the background thread, or
    unit tests) or when the cache has gone stale enough to suggest the thread died -
    a stale number is worse than a 0.2s wait, and silently showing minutes-old load
    as if it were current is the failure mode worth avoiding here."""
    if _published_recently(_CPU_CACHE["updated_at"]):
        return _CPU_CACHE["per_core"]
    per_core = psutil.cpu_percent(interval=CPU_FALLBACK_SAMPLE_SECONDS, percpu=True) or []
    now = time.time()
    # That call reset psutil's internal per-call baseline, so tell the background
    # thread its next window starts here - otherwise its next publish would report a
    # reading measured over a truncated, meaningless slice of time.
    _CPU_CACHE["sampled_at"] = now
    # With a loop running, this reading is published too. Without that, steady traffic
    # starved the loop: every fallback moved sampled_at, so the loop's window was never
    # the MIN_CPU_SAMPLE_WINDOW_SECONDS it needs to publish, so the cache stayed empty and
    # every request paid another blocking 0.2 s - measured on a cold start, every single
    # request for as long as the traffic lasted (docs/HISTORY.md -> "The CPU sample that
    # never got published"). A 0.2 s sample is a real reading, so it can stand in until
    # the loop's next one. With no loop (tests, an entry point that never started it)
    # nothing is published, or that first reading would be frozen in place for good.
    if _CPU_CACHE["max_age"] is not None:
        _CPU_CACHE["per_core"] = per_core
        _CPU_CACHE["updated_at"] = now
    return per_core


def get_resource_snapshot():
    per_core = _get_cpu_percentages()
    cpu_percent = round(sum(per_core) / len(per_core), 1) if per_core else 0.0
    mem = psutil.virtual_memory()
    return {
        "cpu_percent": cpu_percent,
        "cpu_severity": _severity(cpu_percent),
        "cpu_per_core": [{"percent": c, "severity": _severity(c)} for c in per_core],
        "cpu_temp_c": _WINDOWS_CACHE["cpu_temp_c"],  # cache-only - see _WINDOWS_CACHE docstring
        "mem_percent": mem.percent,
        "mem_severity": _severity(mem.percent),
        "mem_used_gb": round(mem.used / (1024 ** 3), 1),
        "mem_total_gb": round(mem.total / (1024 ** 3), 1),
        "disks": _get_disks(),
        "network": _current_network_rate(),
        "gpus": _get_gpu_snapshot(),
    }


def _refresh_rates():
    """Takes this tick's network and per-disk I/O readings and publishes the rates
    since the previous tick. Only the background loop calls this, so every rate is
    measured over one steady loop interval instead of "since whoever asked last"."""
    disk_io = {}
    if os.name == "nt":
        for key, counters in (psutil.disk_io_counters(perdisk=True) or {}).items():
            disk_io[key] = _get_perdisk_io_rate(key, counters)
    _RATES_CACHE["network"] = _get_network_rate()
    _RATES_CACHE["disk_io"] = disk_io
    _RATES_CACHE["updated_at"] = time.time()


def _rates_from_the_loop():
    """True when callers should read _RATES_CACHE rather than take readings of their
    own: the loop is running and has published recently. With no loop at all (tests,
    an entry point that never started it) or a dead one, callers compute the rate
    themselves as before - a reading beats a frozen number."""
    return _CPU_CACHE["max_age"] is not None and (
        _RATES_CACHE["updated_at"] is None or _published_recently(_RATES_CACHE["updated_at"]))


def _current_network_rate():
    if _rates_from_the_loop():
        return _RATES_CACHE["network"]
    return _get_network_rate()


def evaluate_high_load(snapshot, thresholds):
    """Pure function, no DB/network access - takes a snapshot (from
    get_resource_snapshot()) and admin-configured thresholds
    ({"cpu_percent", "disk_io_mbs", "network_mbs"}, any of which may be missing/None
    to disable that check) and returns {"active": bool, "reasons": [str, ...]}.
    Deliberately DB-free so both app.py and discord_bot.py can call it after
    fetching thresholds themselves, without this module needing to import db.py.

    Disk I/O is summed only across disks that actually reported a rate (per-disk
    I/O is Windows-only and best-effort - see _get_disk_snapshots()); a disk with no
    I/O reading contributes nothing to the total rather than being treated as 0."""
    reasons = []

    cpu_percent = snapshot.get("cpu_percent") or 0
    cpu_threshold = thresholds.get("cpu_percent")
    if cpu_threshold and cpu_percent >= cpu_threshold:
        reasons.append(f"CPU {cpu_percent}%")

    disk_io_mb_s = sum(
        d["io"]["read_mb_s"] + d["io"]["write_mb_s"] for d in snapshot.get("disks", []) if d.get("io")
    )
    disk_io_threshold = thresholds.get("disk_io_mbs")
    if disk_io_threshold and disk_io_mb_s >= disk_io_threshold:
        reasons.append(f"Disk I/O {round(disk_io_mb_s, 1)} MB/s")

    network = snapshot.get("network")
    network_mb_s = (network["up_mb_s"] + network["down_mb_s"]) if network else 0
    network_threshold = thresholds.get("network_mbs")
    if network_threshold and network_mb_s >= network_threshold:
        reasons.append(f"Network {round(network_mb_s, 1)} MB/s")

    return {"active": bool(reasons), "reasons": reasons}


def evaluate_low_disk(snapshot, threshold_percent):
    """Pure function, no DB/network access - same shape as evaluate_high_load()
    above. Returns the list of disks (from snapshot["disks"]) whose used percent
    is at or above threshold_percent. threshold_percent may be None/0/missing to
    disable the check entirely (returns []).

    Unlike high load (I/O throughput - can be fine even when busy), this is a
    fundamentally different failure mode: a disk can be completely idle and still
    be nearly full, so it's evaluated as its own separate check rather than folded
    into evaluate_high_load()."""
    if not threshold_percent:
        return []
    return [d for d in snapshot.get("disks", []) if d.get("percent") is not None and d["percent"] >= threshold_percent]


def _get_disk_snapshots():
    """All real, distinct disks/drives - not just one configured path. The same
    physical/logical device is often bind-mounted at several paths (very common under
    Docker: /etc/resolv.conf, /etc/hosts, etc. all point at the same underlying disk as
    the root filesystem) - those are deduplicated down to one entry per device, keeping
    whichever mountpoint has the shortest path as the more meaningful label.
    Running inside Docker only shows what's actually mounted into the container (the
    overlay root fs + any declared volumes), not arbitrary other host disks - that's a
    Docker limitation, not something this function can work around.

    Temperature and per-disk I/O are Windows-only, best-effort, and cache-only (see
    _WINDOWS_CACHE) - both come from None/absent on any other platform, or if the
    disk couldn't be correlated to a physical disk (e.g. a network drive)."""
    best_by_device = {}
    for part in psutil.disk_partitions(all=False):
        if part.fstype.lower() in _IGNORED_FSTYPES:
            continue
        device = part.device or part.mountpoint
        existing = best_by_device.get(device)
        if existing is None or len(part.mountpoint) < len(existing.mountpoint):
            best_by_device[device] = part

    by_drive_letter = _WINDOWS_CACHE["disk_details"]
    # The loop's rates when it is publishing them (see _RATES_CACHE); only without one
    # does this take its own readings, as it always used to.
    loop_rates = _RATES_CACHE["disk_io"] if _rates_from_the_loop() else None
    perdisk_counters = (psutil.disk_io_counters(perdisk=True) or {}
                        if os.name == "nt" and loop_rates is None else {})

    disks = []
    for part in best_by_device.values():
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        label = _get_volume_label(part.mountpoint, part.device)
        temp_c = None
        io = None
        if os.name == "nt" and part.mountpoint:
            detail = by_drive_letter.get(part.mountpoint[0].upper())
            if detail:
                temp_c = detail["temp_c"]
                key = f"PhysicalDrive{detail['disk_number']}"
                if loop_rates is not None:
                    io = loop_rates.get(key)
                else:
                    counters = perdisk_counters.get(key)
                    if counters is not None:
                        io = _get_perdisk_io_rate(key, counters)
        disks.append({
            "path": part.mountpoint,
            "label": label,
            "display_name": f"{label} ({part.mountpoint})" if label else part.mountpoint,
            "percent": usage.percent,
            "severity": _severity(usage.percent),
            "used_gb": round(usage.used / (1024 ** 3), 1),
            "total_gb": round(usage.total / (1024 ** 3), 1),
            "free_gb": round(usage.free / (1024 ** 3), 1),
            "temp_c": temp_c,
            "io": io,
        })
    return disks


def _get_disks():
    """Disk usage for a caller in the request path: the background loop's reading.

    * Loop running and the reading current: the cache.
    * A refresh is still in flight (a drive is taking its time): the last reading, even
      if old - waiting on the same stuck drive in a request handler is exactly what
      this exists to avoid.
    * No loop (tests, an entry point that never started it), a loop that died, or
      nothing published yet: a live reading, as before."""
    updated_at = _DISK_CACHE["updated_at"]
    max_age = _CPU_CACHE["max_age"]
    if max_age is not None and updated_at is not None:
        if time.time() - updated_at <= max_age or _disk_job["running"]:
            return _DISK_CACHE["disks"]
    return _get_disk_snapshots()


def _run_disk_refresh(generation, token):
    try:
        disks = _get_disk_snapshots()
        if _DISK_CACHE["generation"] == generation:
            _DISK_CACHE.update({"disks": disks, "updated_at": time.time()})
    except Exception:
        _logger.exception("disk usage refresh failed")
    finally:
        # Only the refresh that set the flag clears it: one abandoned long ago (its
        # flag reset by hand) must not mark a newer, still-running refresh as done.
        with _disk_job_lock:
            if _disk_job["token"] is token:
                _disk_job["running"] = False


def _dispatch_disk_refresh():
    """Starts a disk refresh on its own short-lived thread unless one is still running,
    and returns the thread (None when skipped). Off the loop's thread for the same
    reason as the Windows jobs: a stuck drive must not hold up the CPU sample."""
    token = object()
    with _disk_job_lock:
        if _disk_job["running"]:
            return None
        _disk_job.update({"running": True, "token": token})
        generation = _DISK_CACHE["generation"]
    thread = threading.Thread(target=_run_disk_refresh, args=(generation, token), daemon=True,
                              name="monitoring-disks")
    thread.start()
    return thread


def _get_volume_label(mountpoint, device):
    """Cached wrapper around _query_volume_label() - see _volume_label_cache."""
    key = device or mountpoint
    if key not in _volume_label_cache:
        _volume_label_cache[key] = _query_volume_label(mountpoint, device)
    return _volume_label_cache[key]


def _query_volume_label(mountpoint, device):
    """Best-effort human-readable volume/partition label (e.g. "Media" instead of a
    bare drive letter or mountpoint). Returns None if unavailable - unlabeled
    partitions, or a lookup method that isn't supported here - callers fall back to
    showing the raw path instead.

    Exception handling is narrowed to what these two lookups can actually raise
    (OSError from a filesystem/WinAPI call that fails, TypeError/AttributeError from
    a ctypes argument or attribute mismatch on an unexpected Windows configuration)
    rather than a bare `except Exception`, so a real bug here surfaces as a real
    traceback instead of silently reading as just another unlabeled disk."""
    try:
        if os.name == "nt":
            import ctypes
            buf = ctypes.create_unicode_buffer(261)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(mountpoint), buf, ctypes.sizeof(buf),
                None, None, None, None, 0)
            return buf.value if ok and buf.value else None
        by_label_dir = "/dev/disk/by-label"
        if os.path.isdir(by_label_dir):
            real_device = os.path.realpath(device)
            for entry in os.listdir(by_label_dir):
                if os.path.realpath(os.path.join(by_label_dir, entry)) == real_device:
                    return entry
    except (OSError, TypeError, AttributeError) as exc:
        _logger.debug("Could not read volume label for %s (%s): %s", mountpoint, device, exc)
    return None


def _get_perdisk_io_rate(key, counters):
    """Read/write throughput for one disk, computed from the delta since the last
    call for that same key - same pattern as the old system-wide version, just with
    one cache entry per disk instead of a single global one. Returns None on that
    disk's first-ever reading (no baseline yet)."""
    now = time.time()
    cache = _perdisk_io_cache.setdefault(key, {"time": None, "read_bytes": None, "write_bytes": None})
    result = None
    if cache["time"] is not None:
        elapsed = now - cache["time"]
        if elapsed > 0:
            read_rate = max(counters.read_bytes - cache["read_bytes"], 0) / elapsed
            write_rate = max(counters.write_bytes - cache["write_bytes"], 0) / elapsed
            result = {
                "read_mb_s": round(read_rate / (1024 ** 2), 2),
                "write_mb_s": round(write_rate / (1024 ** 2), 2),
            }
    cache["time"] = now
    cache["read_bytes"] = counters.read_bytes
    cache["write_bytes"] = counters.write_bytes
    return result


def _get_network_rate():
    """Aggregate upload/download throughput across all network interfaces, computed
    from the delta since the last call - same delta-cache pattern as
    _get_perdisk_io_rate(). Returns None on the very first call (no baseline yet)."""
    counters = psutil.net_io_counters()
    if counters is None:
        return None
    now = time.time()
    result = None
    if _net_cache["time"] is not None:
        elapsed = now - _net_cache["time"]
        if elapsed > 0:
            up_rate = max(counters.bytes_sent - _net_cache["sent_bytes"], 0) / elapsed
            down_rate = max(counters.bytes_recv - _net_cache["recv_bytes"], 0) / elapsed
            result = {
                "up_mb_s": round(up_rate / (1024 ** 2), 2),
                "down_mb_s": round(down_rate / (1024 ** 2), 2),
            }
    _net_cache["time"] = now
    _net_cache["sent_bytes"] = counters.bytes_sent
    _net_cache["recv_bytes"] = counters.bytes_recv
    return result


# NVML is initialised once, on first use, and left initialised for the life of the process.
# nvmlInit()/nvmlShutdown() on every call leaks about 7 KB of the kernel's non-paged "NVRM"
# pool per cycle on real drivers (observed on Windows, driver 621.01), reclaimed only when
# the process exits - at the 10s refresh that is ~2.6 MB/h. Deliberately NOT cleared by
# clear_caches(): it holds a driver session, not a reading, and re-initialising on every
# admin "clear caches" click would just leak again. Only an NVML error resets it.
_nvml_state = {"initialised": False}
_nvml_lock = threading.Lock()


def _nvml_drop(pynvml):
    """Forget the NVML session after an error so the next call re-initialises it
    (driver reset, GPU lost, NVML uninitialised). Best-effort shutdown; caller holds the lock."""
    _nvml_state["initialised"] = False
    try:
        pynvml.nvmlShutdown()
    except Exception:
        pass


def _get_gpu_snapshot():
    """Best-effort NVIDIA GPU stats via the optional nvidia-ml-py package.
    Returns [] (never raises) if it's not installed or there's no NVIDIA GPU -
    this section simply doesn't render rather than breaking the page.

    Never call nvmlInit()/nvmlShutdown() per call - see _nvml_state. The lock is held for
    the whole query: the background loop, request threads and the Discord bot can all
    arrive here, and a failure in one must not drop the session under another's feet."""
    try:
        import pynvml
    except Exception:
        return []
    with _nvml_lock:
        try:
            if not _nvml_state["initialised"]:
                pynvml.nvmlInit()
                _nvml_state["initialised"] = True
            gpus = []
            for i in range(pynvml.nvmlDeviceGetCount()):
                handle = pynvml.nvmlDeviceGetHandleByIndex(i)
                name = pynvml.nvmlDeviceGetName(handle)
                if isinstance(name, bytes):
                    name = name.decode()
                util = pynvml.nvmlDeviceGetUtilizationRates(handle)
                mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
                try:
                    temp_c = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
                except Exception:
                    temp_c = None  # a specific card/driver not exposing this shouldn't drop the rest
                gpus.append({
                    "name": name,
                    "util_percent": util.gpu,
                    "severity": _severity(util.gpu),
                    "mem_used_gb": round(mem.used / (1024 ** 3), 1),
                    "mem_total_gb": round(mem.total / (1024 ** 3), 1),
                    "temp_c": temp_c,
                })
            return gpus
        except Exception:
            _nvml_drop(pynvml)
            return []


# Hyper-V's VMState enum, as a fallback in case ConvertTo-Json ever serializes it as
# its underlying integer instead of a name (ToString() in the PowerShell command below
# should already prevent this - this is a second line of defense, not the primary fix).
_VM_STATE_NAMES = {
    "0": "Unknown", "1": "Other", "2": "Running", "3": "Off", "4": "Stopping",
    "6": "Saved", "7": "Paused", "9": "Starting", "10": "Snapshotting",
    "11": "Saving", "13": "Pausing", "14": "Resuming", "17": "FastSaved", "18": "FastSaving",
}


def _normalize_vm_state(state):
    return _VM_STATE_NAMES.get(str(state), str(state))


def _run_powershell(command, timeout=10):
    """Runs a PowerShell command, trying 'powershell' then falling back to 'pwsh'
    (PowerShell 7+) if the former isn't on PATH - shared by every Windows-only,
    PowerShell/CIM-backed query in this module (Hyper-V VMs, CPU temperature,
    per-disk details). Returns the completed stdout string, or None (after logging
    why) on any failure - trying pwsh after powershell isn't found isn't itself
    logged as an error, since that's an expected fallback, not a failure."""
    for shell in ("powershell", "pwsh"):
        try:
            result = subprocess.run(
                [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                capture_output=True, text=True, timeout=timeout,
            )
        except FileNotFoundError:
            continue  # this shell isn't installed - try the next candidate
        except Exception:
            _logger.exception("PowerShell query via %s failed to run", shell)
            return None
        if result.returncode != 0:
            _logger.error("PowerShell query via %s exited %s: %s", shell, result.returncode,
                          result.stderr.strip() or "(no stderr output)")
            return None
        return result.stdout
    _logger.error("PowerShell query failed: neither 'powershell' nor 'pwsh' found on PATH")
    return None


_VM_QUERY_COMMAND = (
    "Import-Module Hyper-V -ErrorAction SilentlyContinue; "
    "Get-VM | Select-Object Name,@{Name='State';Expression={$_.State.ToString()}},Uptime"
    " | ConvertTo-Json -Compress"
)


def get_vm_snapshot():
    """Best-effort list of Hyper-V VMs (Windows only). Returns [] - never raises - if
    this isn't Windows, PowerShell/Hyper-V isn't available, or the query fails for any
    reason, so the feature silently disables itself instead of crashing the page.
    The single most likely real cause on a real Hyper-V host: Get-VM requires the
    account running this app to be an Administrator or in the "Hyper-V
    Administrators" group - _run_powershell() logs the actual stderr if so.

    Always queries live - this is unit-tested directly by mocking subprocess.run.
    Request handlers should use get_cached_vm_snapshot() instead, which reads the
    background-refreshed cache rather than shelling out on every page load."""
    if os.name != "nt":
        return []
    stdout = _run_powershell(_VM_QUERY_COMMAND)
    if not stdout or not stdout.strip():
        return []  # either the query failed (already logged) or no VMs are defined
    try:
        data = json.loads(stdout)
    except ValueError:
        _logger.exception("Hyper-V VM query returned unparseable output")
        return []
    if isinstance(data, dict):
        data = [data]
    return [
        {
            "name": vm.get("Name", "Unknown"),
            "state": _normalize_vm_state(vm.get("State", "Unknown")),
            "uptime": _format_uptime(vm.get("Uptime") or {}),
        }
        for vm in data
    ]


_VM_ACTION_COMMANDS = {
    "start": "Start-VM -Name '{name}'",
    "stop": "Stop-VM -Name '{name}' -Force",
    "restart": "Restart-VM -Name '{name}' -Force",
}


def control_vm(name, action):
    """Starts/stops/restarts a Hyper-V VM by name (Windows only). This is an
    explicit, one-shot admin action (a button click) - like the existing
    integration "Check now" button, calling out to PowerShell live here is the
    sanctioned exception to the project's rule against slow I/O in a request
    handler, since nothing automatic ever calls this.

    `name` is validated against the *live* get_vm_snapshot() result - an allow-list,
    not string sanitization - before it's ever substituted into the PowerShell
    command: only a name Hyper-V itself currently reports for a real VM is
    accepted, so there is no way to inject an arbitrary command via this parameter.
    A legitimate name containing a single quote is still handled correctly (PowerShell
    single-quote escaping: doubled), it just also has to actually match a live VM
    first. Returns (success: bool, message: str) for a flash message."""
    if os.name != "nt":
        return False, "VM control is only available on Windows with Hyper-V."
    command_template = _VM_ACTION_COMMANDS.get(action)
    if not command_template:
        return False, f"Unknown VM action: {action}"
    live_names = {vm["name"] for vm in get_vm_snapshot()}
    if name not in live_names:
        return False, f"'{name}' isn't a currently known VM - refusing to act on it."
    command = command_template.format(name=name.replace("'", "''"))
    stdout = _run_powershell(command, timeout=30)
    if stdout is None:
        return False, f"Failed to {action} '{name}' - see the server log for details."
    return True, f"'{name}': {action} command sent."


_HOST_ACTION_COMMANDS_NT = {
    "restart": ["shutdown", "/r", "/t", "5"],
    "shutdown": ["shutdown", "/s", "/t", "5"],
}
_HOST_ACTION_COMMANDS_POSIX = {
    "restart": ["shutdown", "-r", "now"],
    "shutdown": ["shutdown", "-h", "now"],
}


def control_host(action):
    """Restarts or shuts down the machine this app is running on - by far the most
    destructive action in this app. Deliberately minimal surface: exactly two fixed
    actions, each a hardcoded argument list with zero user-controlled input
    anywhere, so (unlike control_vm() above) there is no injection surface to
    reason about at all - there's simply nothing to inject into. Same "explicit
    one-shot admin action" exception to the no-slow-I/O-in-a-request-handler rule
    as control_vm(). The admin route calling this requires a typed confirmation on
    top of the usual login+CSRF protection, given the blast radius.

    A short delay (Windows: /t 5; Linux has no equivalent flag, so this is
    immediate there) gives the HTTP response a moment to actually reach the
    browser before the machine goes down. Returns (success: bool, message: str)."""
    commands = _HOST_ACTION_COMMANDS_NT if os.name == "nt" else _HOST_ACTION_COMMANDS_POSIX
    command = commands.get(action)
    if not command:
        return False, f"Unknown host action: {action}"
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    except Exception as e:
        _logger.exception("Failed to %s the host", action)
        return False, f"Failed to {action} the host: {e}"
    if result.returncode != 0:
        # The OS command ran but refused (e.g. insufficient privileges) - this is
        # not a Python exception, so without checking returncode explicitly this
        # would otherwise be silently reported as success even though nothing
        # actually happened. Logged as an error deliberately: this is the one
        # signal an admin has to notice a shutdown/restart request didn't work.
        stderr = result.stderr.strip() or "(no stderr output)"
        _logger.error("Host %s command exited %s: %s", action, result.returncode, stderr)
        return False, f"Host {action} command failed (see server log): {stderr}"
    _logger.info("Host %s command accepted by the OS.", action)
    return True, f"Host {action} command sent."


_CPU_TEMP_QUERY_COMMAND = (
    "$t = (Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature "
    "-ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty CurrentTemperature); "
    "if ($null -eq $t) { '' } else { $t }"
)


def _query_cpu_temp():
    """Best-effort CPU temperature in Celsius (Windows only) via the ACPI thermal
    zone WMI namespace - the only temperature source that doesn't require a
    third-party tool (OpenHardwareMonitor/LibreHardwareMonitor etc.) to be installed
    and running. Well-known-unreliable: many systems block this without admin
    rights, or the ACPI thermal zone reports chassis/motherboard temp rather than
    the CPU package - there's no universal free Windows API for the latter. Returns
    None on any failure or non-Windows, same as every other best-effort sensor here."""
    if os.name != "nt":
        return None
    stdout = _run_powershell(_CPU_TEMP_QUERY_COMMAND)
    if not stdout or not stdout.strip():
        return None
    try:
        tenths_kelvin = float(stdout.strip())
    except ValueError:
        return None
    return round(tenths_kelvin / 10 - 273.15, 1)


_DISK_DETAILS_QUERY_COMMAND = (
    "Get-PhysicalDisk | ForEach-Object { "
    "$pd = $_; "
    "$rel = $pd | Get-StorageReliabilityCounter -ErrorAction SilentlyContinue; "
    "$parts = Get-Partition -DiskNumber $pd.DeviceId -ErrorAction SilentlyContinue | Where-Object DriveLetter; "
    "[PSCustomObject]@{ DiskNumber = $pd.DeviceId; TemperatureC = $rel.Temperature; "
    "DriveLetters = @($parts.DriveLetter) } "
    "} | ConvertTo-Json -Compress -Depth 3"
)


def _query_windows_disk_details():
    """Best-effort per-physical-disk temperature, keyed by drive letter (Windows
    only) - used to enrich the per-disk resource cards with temp and to correlate a
    disk's mountpoint to the PhysicalDriveN key psutil.disk_io_counters(perdisk=True)
    uses on Windows, via the disk number Get-Partition reports for that drive letter.

    Get-StorageReliabilityCounter's Temperature is well-known-unreliable - many
    consumer SATA/NVMe drives return null through it even though the drive itself
    reports a SMART temperature; that's a Windows storage-stack limitation, not
    something fixable here, so a disk with no temperature just shows none rather
    than a guess. A handful of drives (observed: one whose SMART temperature is
    only exposed as attribute 190 "Airflow Temperature" rather than the attribute
    194 "Temperature"/"Drive Temperature" this counter expects) come back as a
    literal 0 instead of null - 0C is never a real drive reading in practice, so
    it's treated the same as "no reading" rather than displayed as if it were one.
    Returns {drive_letter: {"disk_number": int, "temp_c": float|None}}."""
    if os.name != "nt":
        return {}
    stdout = _run_powershell(_DISK_DETAILS_QUERY_COMMAND, timeout=15)
    if not stdout or not stdout.strip():
        return {}
    try:
        data = json.loads(stdout)
    except ValueError:
        _logger.exception("Windows disk-detail query returned unparseable output")
        return {}
    if isinstance(data, dict):
        data = [data]
    by_drive_letter = {}
    for entry in data:
        disk_number = entry.get("DiskNumber")
        if disk_number is None:
            continue
        temp = entry.get("TemperatureC")
        temp_c = float(temp) if isinstance(temp, (int, float)) and temp else None
        letters = entry.get("DriveLetters") or []
        if isinstance(letters, str):
            letters = [letters]
        for letter in letters:
            if letter:
                by_drive_letter[str(letter).upper()] = {"disk_number": disk_number, "temp_c": temp_c}
    return by_drive_letter


def _refresh_vms_and_cpu_temp():
    _WINDOWS_CACHE["vms"] = get_vm_snapshot()
    _WINDOWS_CACHE["cpu_temp_c"] = _query_cpu_temp()
    _WINDOWS_CACHE["updated_at"] = time.time()


def _refresh_disk_details():
    _WINDOWS_CACHE["disk_details"] = _query_windows_disk_details()
    _WINDOWS_CACHE["updated_at"] = time.time()


# The Windows queries, each on its own cadence rather than every loop tick. Every one
# of these is a cold PowerShell start - three every 10s was ~26k a day - and
# Get-PhysicalDisk | Get-StorageReliabilityCounter may wake spun-down drives. VM state
# and CPU temperature are worth a minute's freshness; which disk holds which drive
# letter, and drive temperatures, barely change at all. Name -> (seconds, function);
# a dict so tests can swap an entry.
_WINDOWS_JOBS = {
    "vms_and_cpu_temp": (60, _refresh_vms_and_cpu_temp),
    "disk_details": (12 * 60, _refresh_disk_details),
}
# When each job is next due (time.monotonic()) and whether a run is still in flight.
# 0.0 means "at the next tick", which is what startup and clear_caches() want.
_windows_job_state = {name: {"due_at": 0.0, "running": False} for name in _WINDOWS_JOBS}
_windows_job_lock = threading.Lock()


def _run_windows_job(name, refresh):
    try:
        refresh()
    except Exception:
        _logger.exception("Windows %s refresh failed", name)
    finally:
        with _windows_job_lock:
            _windows_job_state[name]["running"] = False


def _dispatch_due_windows_jobs(now=None):
    """Starts every Windows job that is due and not already running, each on its own
    short-lived thread, and returns those threads.

    Off the loop's thread on purpose: the loop also publishes the CPU sample every
    tick, and running PowerShell inline (up to 10+10+15s when queries time out) is
    what let that sample go stale, dropping every public page back to a blocking
    0.2s psutil read. A job never overlaps itself, so a hung query costs one stuck
    thread until its subprocess timeout, never a pile of them. Due times are counted
    from when a run starts, so a slow run doesn't push the schedule back."""
    now = time.monotonic() if now is None else now
    started = []
    for name, (interval, refresh) in _WINDOWS_JOBS.items():
        with _windows_job_lock:
            job = _windows_job_state[name]
            if job["running"] or now < job["due_at"]:
                continue
            job["running"] = True
            job["due_at"] = now + interval
        thread = threading.Thread(target=_run_windows_job, args=(name, refresh),
                                  daemon=True, name=f"monitoring-{name}")
        thread.start()
        started.append(thread)
    return started


def _background_tick():
    """One pass of the polling loop: the CPU sample and the throughput rates every
    time, a disk usage refresh, and whichever Windows jobs have come due - the last two
    on their own threads, without waiting on them."""
    _refresh_cpu_cache()
    _refresh_rates()
    _dispatch_disk_refresh()
    if os.name == "nt":
        _dispatch_due_windows_jobs()


def _background_refresh_loop(interval_seconds):
    while True:
        try:
            _background_tick()
        except Exception:
            _logger.exception("background refresh error")
        time.sleep(interval_seconds)


def start_background_refresh(interval_seconds=10):
    """Starts this module's polling loop in a background thread, mirroring
    start_background_checker() in health.py and discord_bot.start(). Everything it
    refreshes is something a request handler would otherwise have to wait on, per
    the project's standing rule against slow I/O in the request path: the
    Windows-only PowerShell/CIM queries (VM list, CPU temp, per-disk details), and -
    on every platform - the CPU utilisation sample, which used to block each caller
    for 0.2s. Called once from app.py/serve_waitress.py at startup.

    Unlike before, this is no longer a no-op on non-Windows: the CPU half applies
    everywhere. The Windows half still only runs where it means anything."""
    # Tolerate one missed tick before falling back to a live sample, so an ordinary
    # scheduling hiccup doesn't reintroduce the blocking call it was meant to remove.
    _CPU_CACHE["max_age"] = interval_seconds * 3 + 5
    thread = threading.Thread(target=_background_refresh_loop, args=(interval_seconds,),
                               daemon=True, name="monitoring-refresh")
    thread.start()
    _refresh_thread["thread"] = thread
    return thread


# The thread start_background_refresh() started, if any. Held only so the admin panel
# can report whether it is still alive: if it dies, every reading it publishes silently
# goes stale (CPU falls back to a live blocking sample, the Windows caches simply stop
# updating) and until now the only trace of that was a line in the log.
_refresh_thread = {"thread": None}


def refresh_thread_alive():
    """True/False once the polling thread has been started, None if it never was -
    which is the honest answer under pytest and anywhere else that imports this module
    without running an entry point, and reads differently from "started and died"."""
    thread = _refresh_thread["thread"]
    return None if thread is None else thread.is_alive()


def clear_caches():
    """Drops every cached reading this module holds, so the next call re-queries the
    machine instead of answering from memory. Backs the admin panel's "clear cached
    data" button; nothing here is persistent, so this is always safe.

    The delta-based caches (per-disk I/O, network throughput) lose their baseline
    along with everything else, which means the very next reading reports no rate at
    all rather than a wrong one - they re-establish themselves on the following
    sample, exactly as they do at startup.

    The NVML session (_nvml_state) is deliberately NOT dropped: it is a driver session,
    not a reading, and shutting it down here would force a re-init - which leaks kernel
    memory on real drivers. conftest resets it for tests instead.

    The Windows jobs are made due again at the next tick. On their own cadence the
    disk mapping would otherwise stay empty for up to twelve minutes, taking every
    disk's temperature and I/O off the resources page with it."""
    _WINDOWS_CACHE.update({"vms": [], "cpu_temp_c": None, "disk_details": {}, "updated_at": None})
    with _windows_job_lock:
        for job in _windows_job_state.values():
            job["due_at"] = 0.0
    _CPU_CACHE.update({"per_core": [], "updated_at": None, "sampled_at": None})
    _DISK_CACHE.update({"disks": [], "updated_at": None,
                        "generation": _DISK_CACHE["generation"] + 1})
    _volume_label_cache.clear()
    _perdisk_io_cache.clear()
    _net_cache.update({"time": None, "sent_bytes": None, "recv_bytes": None})
    _RATES_CACHE.update({"network": None, "disk_io": {}, "updated_at": None})


def _as_iso(epoch):
    """These caches stamp themselves with time.time() floats, but every timestamp
    this app renders is an ISO-8601 UTC string (that's what static/js/local_time.js
    parses to convert into the visitor's own timezone). Converted at the boundary
    rather than changing what the caches store, since nothing else reads them."""
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def cache_summary():
    """What this module currently holds, for the admin panel's cache overview."""
    return [
        {"name": "CPU utilisation sample",
         "entries": len(_CPU_CACHE["per_core"]),
         "detail": "per-core readings", "updated_at": _as_iso(_CPU_CACHE["updated_at"])},
        {"name": "Windows queries (VMs, temperatures, disk mapping)",
         "entries": len(_WINDOWS_CACHE["vms"]),
         "detail": "VMs detected" if os.name == "nt" else "not applicable off Windows",
         "updated_at": _as_iso(_WINDOWS_CACHE["updated_at"])},
        {"name": "Disk usage",
         "entries": len(_DISK_CACHE["disks"]),
         "detail": "volumes", "updated_at": _as_iso(_DISK_CACHE["updated_at"])},
        {"name": "Disk volume labels",
         "entries": len(_volume_label_cache),
         "detail": "devices looked up", "updated_at": None},
    ]


def get_cached_vm_snapshot():
    """Request-handler-safe VM list - reads the background-refreshed cache instead
    of shelling out live. get_vm_snapshot() itself stays a live, directly-callable
    query (that's what's unit-tested by mocking subprocess.run) - this is the cached
    wrapper around it for the hot request path."""
    return _WINDOWS_CACHE["vms"] if os.name == "nt" else []


def _format_uptime(uptime_obj):
    try:
        total_seconds = uptime_obj.get("TotalSeconds", 0)
        days = int(total_seconds // 86400)
        hours = int((total_seconds % 86400) // 3600)
        minutes = int((total_seconds % 3600) // 60)
        if days:
            return f"{days}d {hours}h"
        if hours:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"
    except Exception:
        return "—"
