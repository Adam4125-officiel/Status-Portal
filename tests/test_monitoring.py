import os
import threading
import time
from types import SimpleNamespace

import pytest

import monitoring


def test_severity_thresholds():
    assert monitoring._severity(10) == "ok"
    assert monitoring._severity(59.9) == "ok"
    assert monitoring._severity(60) == "warn"
    assert monitoring._severity(84.9) == "warn"
    assert monitoring._severity(85) == "crit"
    assert monitoring._severity(100) == "crit"


def test_get_resource_snapshot_shape():
    snap = monitoring.get_resource_snapshot()
    assert 0 <= snap["cpu_percent"] <= 100
    assert snap["cpu_severity"] in ("ok", "warn", "crit")
    assert isinstance(snap["cpu_per_core"], list) and len(snap["cpu_per_core"]) >= 1
    assert isinstance(snap["disks"], list)
    assert isinstance(snap["gpus"], list)


def test_perdisk_io_rate_needs_two_samples():
    monitoring._perdisk_io_cache.pop("PhysicalDrive0", None)
    counters = SimpleNamespace(read_bytes=1000, write_bytes=500)
    assert monitoring._get_perdisk_io_rate("PhysicalDrive0", counters) is None
    time.sleep(0.05)
    counters2 = SimpleNamespace(read_bytes=2000, write_bytes=1500)
    second = monitoring._get_perdisk_io_rate("PhysicalDrive0", counters2)
    assert second is not None
    assert "read_mb_s" in second and "write_mb_s" in second

    # A different key has its own independent baseline.
    monitoring._perdisk_io_cache.pop("PhysicalDrive1", None)
    assert monitoring._get_perdisk_io_rate("PhysicalDrive1", counters) is None


def test_vm_snapshot_is_noop_off_windows():
    if os.name != "nt":
        assert monitoring.get_vm_snapshot() == []


def test_vm_snapshot_parses_powershell_output(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    fake_json = '[{"Name":"web01","State":"Running","Uptime":{"TotalSeconds":3661}}]'
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(returncode=0, stdout=fake_json, stderr=""))
    vms = monitoring.get_vm_snapshot()
    assert vms == [{"name": "web01", "state": "Running", "uptime": "1h 1m"}]


def test_vm_snapshot_handles_single_vm_as_dict(monkeypatch):
    """ConvertTo-Json returns a bare object (not a list) when there's exactly one VM -
    a well-known PowerShell gotcha that must not be mistaken for a parse failure."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    fake_json = '{"Name":"web01","State":"Off","Uptime":{"TotalSeconds":0}}'
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(returncode=0, stdout=fake_json, stderr=""))
    vms = monitoring.get_vm_snapshot()
    assert len(vms) == 1 and vms[0]["name"] == "web01"


def test_vm_snapshot_logs_stderr_on_failure(monkeypatch, caplog):
    """Regression guard: a failing query must not be silently indistinguishable from
    'no VMs' - the actual PowerShell error (e.g. an elevation/permissions failure)
    must reach the log so it's diagnosable."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(
                             returncode=1, stdout="", stderr="Get-VM : requires elevation"))
    with caplog.at_level("ERROR"):
        vms = monitoring.get_vm_snapshot()
    assert vms == []
    assert "requires elevation" in caplog.text


def test_vm_snapshot_falls_back_to_pwsh(monkeypatch):
    """If 'powershell' isn't on PATH, 'pwsh' (PowerShell 7+) should be tried next."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        if cmd[0] == "powershell":
            raise FileNotFoundError()
        return SimpleNamespace(returncode=0, stdout='[{"Name":"vm1","State":"Running","Uptime":{}}]', stderr="")

    monkeypatch.setattr(monitoring.subprocess, "run", fake_run)
    vms = monitoring.get_vm_snapshot()
    assert calls == ["powershell", "pwsh"]
    assert vms[0]["name"] == "vm1"


def test_vm_snapshot_returns_empty_when_no_shell_found(monkeypatch, caplog):
    monkeypatch.setattr(monitoring.os, "name", "nt")

    def fake_run(cmd, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(monitoring.subprocess, "run", fake_run)
    with caplog.at_level("ERROR"):
        assert monitoring.get_vm_snapshot() == []
    assert "neither" in caplog.text


def test_query_cpu_temp_converts_tenths_kelvin_to_celsius(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(returncode=0, stdout="2931", stderr=""))
    # 293.1 K -> 19.95 C, rounded to 1 decimal
    assert monitoring._query_cpu_temp() == pytest.approx(20.0, abs=0.01)


def test_query_cpu_temp_returns_none_when_sensor_unavailable(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert monitoring._query_cpu_temp() is None


def test_query_cpu_temp_is_noop_off_windows():
    if os.name != "nt":
        assert monitoring._query_cpu_temp() is None


def test_query_windows_disk_details_parses_output(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    fake_json = ('[{"DiskNumber":0,"TemperatureC":42.5,"DriveLetters":["C"]},'
                 '{"DiskNumber":1,"TemperatureC":null,"DriveLetters":["D","E"]}]')
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(returncode=0, stdout=fake_json, stderr=""))
    details = monitoring._query_windows_disk_details()
    assert details["C"] == {"disk_number": 0, "temp_c": 42.5}
    assert details["D"] == {"disk_number": 1, "temp_c": None}
    assert details["E"] == {"disk_number": 1, "temp_c": None}


def test_query_windows_disk_details_treats_zero_temperature_as_no_reading(monkeypatch):
    """Get-StorageReliabilityCounter returns a literal 0 (not null) for some drives
    it can't properly read - observed on a drive whose SMART temperature is only
    exposed as attribute 190 "Airflow Temperature" rather than attribute 194
    "Temperature"/"Drive Temperature". 0C is never a real reading, so it should
    display the same as no reading at all, not as if the drive were freezing."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    fake_json = '{"DiskNumber":2,"TemperatureC":0,"DriveLetters":["F"]}'
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(returncode=0, stdout=fake_json, stderr=""))
    details = monitoring._query_windows_disk_details()
    assert details["F"] == {"disk_number": 2, "temp_c": None}


def test_query_windows_disk_details_handles_single_disk_as_dict(monkeypatch):
    """Same PowerShell/ConvertTo-Json gotcha as the Hyper-V VM query: exactly one
    result comes back as a bare object, not a one-item array."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    fake_json = '{"DiskNumber":0,"TemperatureC":30,"DriveLetters":"C"}'
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda *a, **k: SimpleNamespace(returncode=0, stdout=fake_json, stderr=""))
    details = monitoring._query_windows_disk_details()
    assert details == {"C": {"disk_number": 0, "temp_c": 30.0}}


def test_query_windows_disk_details_empty_off_windows():
    if os.name != "nt":
        assert monitoring._query_windows_disk_details() == {}


def test_get_cached_vm_snapshot_reads_windows_cache(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setitem(monitoring._WINDOWS_CACHE, "vms", [{"name": "web01", "state": "Running", "uptime": "1h"}])
    assert monitoring.get_cached_vm_snapshot() == [{"name": "web01", "state": "Running", "uptime": "1h"}]


def test_get_cached_vm_snapshot_empty_off_windows():
    if os.name != "nt":
        assert monitoring.get_cached_vm_snapshot() == []


def test_evaluate_high_load_no_thresholds_never_triggers():
    snapshot = {"cpu_percent": 99, "disks": [], "network": {"up_mb_s": 500, "down_mb_s": 500}}
    result = monitoring.evaluate_high_load(snapshot, {})
    assert result == {"active": False, "reasons": []}


def test_evaluate_high_load_cpu_threshold():
    snapshot = {"cpu_percent": 95, "disks": [], "network": None}
    result = monitoring.evaluate_high_load(snapshot, {"cpu_percent": 90})
    assert result["active"] is True
    assert "CPU 95%" in result["reasons"][0]

    result = monitoring.evaluate_high_load({"cpu_percent": 50, "disks": [], "network": None},
                                            {"cpu_percent": 90})
    assert result == {"active": False, "reasons": []}


def test_evaluate_high_load_disk_io_sums_only_disks_with_a_reading():
    snapshot = {
        "cpu_percent": 10,
        "disks": [
            {"io": {"read_mb_s": 80, "write_mb_s": 40}},
            {"io": None},  # not correlated to a physical disk - contributes nothing
        ],
        "network": None,
    }
    result = monitoring.evaluate_high_load(snapshot, {"disk_io_mbs": 100})
    assert result["active"] is True
    assert "Disk I/O 120 MB/s" in result["reasons"]


def test_evaluate_high_load_network_threshold():
    snapshot = {"cpu_percent": 10, "disks": [], "network": {"up_mb_s": 60, "down_mb_s": 60}}
    result = monitoring.evaluate_high_load(snapshot, {"network_mbs": 100})
    assert result["active"] is True
    assert "Network 120 MB/s" in result["reasons"]


def test_evaluate_low_disk_no_threshold_never_triggers():
    snapshot = {"disks": [{"path": "/", "percent": 99}]}
    assert monitoring.evaluate_low_disk(snapshot, None) == []
    assert monitoring.evaluate_low_disk(snapshot, 0) == []


def test_evaluate_low_disk_returns_disks_at_or_above_threshold():
    snapshot = {"disks": [
        {"path": "/", "percent": 92},
        {"path": "/data", "percent": 50},
    ]}
    result = monitoring.evaluate_low_disk(snapshot, 90)
    assert [d["path"] for d in result] == ["/"]

    assert monitoring.evaluate_low_disk(snapshot, 95) == []


def test_control_vm_rejects_unknown_name(monkeypatch):
    """The allow-list check: a name that isn't a currently-live VM must be refused
    before any PowerShell command is ever built, regardless of platform."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring, "get_vm_snapshot", lambda: [{"name": "web01", "state": "Running", "uptime": "1h"}])
    calls = []
    monkeypatch.setattr(monitoring.subprocess, "run", lambda *a, **k: calls.append(a) or SimpleNamespace(
        returncode=0, stdout="", stderr=""))

    success, message = monitoring.control_vm("not-a-real-vm", "stop")

    assert success is False
    assert "not-a-real-vm" in message
    assert calls == []  # never even attempted the PowerShell call


def test_control_vm_rejects_unknown_action(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring, "get_vm_snapshot", lambda: [{"name": "web01", "state": "Running", "uptime": "1h"}])
    success, message = monitoring.control_vm("web01", "delete-everything")
    assert success is False
    assert "Unknown" in message


def test_control_vm_not_available_on_non_windows(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "posix")
    success, message = monitoring.control_vm("web01", "start")
    assert success is False
    assert "Windows" in message


def test_control_vm_sends_correct_powershell_command_for_a_known_vm(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring, "get_vm_snapshot", lambda: [{"name": "web01", "state": "Off", "uptime": "0m"}])
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(monitoring.subprocess, "run", fake_run)
    success, message = monitoring.control_vm("web01", "start")

    assert success is True
    assert "web01" in message
    assert "Start-VM" in captured["cmd"][-1]
    assert "web01" in captured["cmd"][-1]


def test_control_vm_escapes_single_quotes_in_name(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring, "get_vm_snapshot",
                         lambda: [{"name": "O'Brien-VM", "state": "Off", "uptime": "0m"}])
    captured = {}
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda cmd, **k: captured.update(cmd=cmd) or SimpleNamespace(
                             returncode=0, stdout="ok", stderr=""))

    success, _ = monitoring.control_vm("O'Brien-VM", "stop")

    assert success is True
    assert "O''Brien-VM" in captured["cmd"][-1]  # PowerShell single-quote escaping


def test_control_host_uses_fixed_argument_list(monkeypatch):
    """No string interpolation anywhere in the command - always a fixed list of
    literal arguments, regardless of platform."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    captured = {}
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda cmd, **k: captured.update(cmd=cmd) or SimpleNamespace(
                             returncode=0, stdout="", stderr=""))

    success, message = monitoring.control_host("restart")

    assert success is True
    assert captured["cmd"] == ["shutdown", "/r", "/t", "5"]
    assert isinstance(captured["cmd"], list)


def test_control_host_posix_command(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "posix")
    captured = {}
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda cmd, **k: captured.update(cmd=cmd) or SimpleNamespace(
                             returncode=0, stdout="", stderr=""))

    success, message = monitoring.control_host("shutdown")

    assert success is True
    assert captured["cmd"] == ["shutdown", "-h", "now"]


def test_control_host_rejects_unknown_action():
    success, message = monitoring.control_host("format-drive")
    assert success is False
    assert "Unknown" in message


def test_control_host_treats_nonzero_returncode_as_failure(monkeypatch, caplog):
    """Regression test: the OS command can run without raising a Python exception
    and still refuse (e.g. insufficient privileges reported via exit code/stderr,
    not an exception) - this must not be silently reported as success."""
    monkeypatch.setattr(monitoring.os, "name", "posix")
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda cmd, **k: SimpleNamespace(
                             returncode=1, stdout="", stderr="shutdown: Need to be root"))

    with caplog.at_level("ERROR"):
        success, message = monitoring.control_host("shutdown")

    assert success is False
    assert "Need to be root" in message
    assert "Need to be root" in caplog.text


def test_control_host_logs_info_on_success(monkeypatch, caplog):
    monkeypatch.setattr(monitoring.os, "name", "posix")
    monkeypatch.setattr(monitoring.subprocess, "run",
                         lambda cmd, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))

    with caplog.at_level("INFO"):
        success, message = monitoring.control_host("restart")

    assert success is True
    assert "accepted" in caplog.text


def test_control_host_handles_subprocess_failure(monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "posix")

    def raise_error(cmd, **kwargs):
        raise PermissionError("not permitted")

    monkeypatch.setattr(monitoring.subprocess, "run", raise_error)
    success, message = monitoring.control_host("restart")
    assert success is False
    assert "not permitted" in message


# ---------------------------------------------------------------------------
# CPU sampling off the request path
# ---------------------------------------------------------------------------
@pytest.fixture
def clean_cpu_cache():
    """_CPU_CACHE is a module-level global; reset it so these tests don't inherit a
    reading left behind by whatever ran before them."""
    saved = dict(monitoring._CPU_CACHE)
    monitoring._CPU_CACHE.update({"per_core": [], "updated_at": None,
                                  "sampled_at": None, "max_age": None})
    yield
    monitoring._CPU_CACHE.update(saved)


def test_snapshot_reads_the_cpu_cache_without_blocking(clean_cpu_cache, monkeypatch):
    """The whole point of the change: with a fresh cached reading, get_resource_snapshot()
    must not call the *blocking* form of psutil.cpu_percent at all."""
    monitoring._CPU_CACHE.update({"per_core": [10.0, 30.0], "updated_at": time.time(),
                                  "max_age": 60})

    def _explode(*args, **kwargs):
        raise AssertionError("psutil.cpu_percent must not be called when the cache is fresh")

    monkeypatch.setattr(monitoring.psutil, "cpu_percent", _explode)
    snapshot = monitoring.get_resource_snapshot()
    assert snapshot["cpu_percent"] == 20.0
    assert [c["percent"] for c in snapshot["cpu_per_core"]] == [10.0, 30.0]


def test_falls_back_to_a_live_sample_when_no_reading_has_been_published(clean_cpu_cache, monkeypatch):
    calls = []
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: calls.append(interval) or [50.0])
    assert monitoring._get_cpu_percentages() == [50.0]
    # The blocking form, i.e. a real interval - not psutil's meaningless 0.0 first call.
    assert calls == [monitoring.CPU_FALLBACK_SAMPLE_SECONDS]


def test_falls_back_when_the_cached_reading_has_gone_stale(clean_cpu_cache, monkeypatch):
    """A dead background thread must show a fresh number, not a silently frozen one."""
    monitoring._CPU_CACHE.update({"per_core": [99.0], "updated_at": time.time() - 500,
                                  "max_age": 35})
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: [7.0])
    assert monitoring._get_cpu_percentages() == [7.0]


def test_with_a_loop_running_one_fallback_serves_the_requests_after_it(clean_cpu_cache, monkeypatch):
    """Found driving the real server: from a cold start under steady traffic every
    request blocked 0.2 s, for as long as the traffic lasted, because each fallback moved
    sampled_at and the loop never got a window long enough to publish. The fallback's
    own reading is now published while a loop runs."""
    monitoring._CPU_CACHE["max_age"] = 35
    calls = []
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: calls.append(interval) or [33.0])
    for _ in range(5):
        assert monitoring._get_cpu_percentages() == [33.0]
    assert calls == [monitoring.CPU_FALLBACK_SAMPLE_SECONDS]  # one blocking sample, not five


def test_a_fallback_no_longer_starves_the_loop(clean_cpu_cache, monkeypatch):
    """The loop's tick right after a fallback still skips publishing (its window is too
    short), but the cache holds the fallback's reading, so nothing blocks meanwhile and
    the following tick publishes normally."""
    monitoring._CPU_CACHE["max_age"] = 35
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: [12.0] if interval else [64.0])
    monitoring._get_cpu_percentages()                  # cold: one blocking fallback
    monitoring._refresh_cpu_cache()                    # tick < 1 s later: skips
    assert monitoring._published_recently(monitoring._CPU_CACHE["updated_at"])
    monitoring._CPU_CACHE["sampled_at"] -= monitoring.MIN_CPU_SAMPLE_WINDOW_SECONDS + 1
    monitoring._refresh_cpu_cache()                    # next tick: publishes its own
    assert monitoring._CPU_CACHE["per_core"] == [64.0]


def test_without_a_loop_a_fallback_reading_is_never_frozen_in_place(clean_cpu_cache, monkeypatch):
    """No loop means nothing would ever replace a published reading, so the fallback
    must keep measuring each time instead of publishing."""
    readings = iter([[10.0], [90.0]])
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: next(readings))
    assert monitoring._get_cpu_percentages() == [10.0]
    assert monitoring._get_cpu_percentages() == [90.0]


def test_cpu_cache_refresh_ignores_a_too_short_first_window(clean_cpu_cache, monkeypatch):
    """psutil's first cpu_percent(interval=None) call always answers 0.0 regardless of
    load - publishing it would show an idle CPU on a busy machine."""
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: [0.0])
    monitoring._refresh_cpu_cache()
    assert monitoring._CPU_CACHE["updated_at"] is None
    assert monitoring._CPU_CACHE["sampled_at"] is not None

    monitoring._CPU_CACHE["sampled_at"] -= monitoring.MIN_CPU_SAMPLE_WINDOW_SECONDS + 1
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: [42.0])
    monitoring._refresh_cpu_cache()
    assert monitoring._CPU_CACHE["per_core"] == [42.0]
    assert monitoring._CPU_CACHE["updated_at"] is not None


def test_volume_label_is_looked_up_once_per_device(monkeypatch):
    monitoring._volume_label_cache.clear()
    calls = []
    monkeypatch.setattr(monitoring, "_query_volume_label",
                        lambda mp, dev: calls.append(dev) or "Media")
    assert monitoring._get_volume_label("/mnt/media", "/dev/sdb1") == "Media"
    assert monitoring._get_volume_label("/mnt/media", "/dev/sdb1") == "Media"
    assert calls == ["/dev/sdb1"]

    # "no label" is an answer too, and must not be re-queried on every page load.
    monkeypatch.setattr(monitoring, "_query_volume_label",
                        lambda mp, dev: calls.append(dev) or None)
    assert monitoring._get_volume_label("/mnt/other", "/dev/sdc1") is None
    assert monitoring._get_volume_label("/mnt/other", "/dev/sdc1") is None
    assert calls == ["/dev/sdb1", "/dev/sdc1"]
    monitoring._volume_label_cache.clear()


def test_query_volume_label_swallows_oserror_and_logs_at_debug(monkeypatch, caplog):
    """Regression test for the security-audit fix narrowing this from a bare
    `except Exception: pass`: an OSError from the /dev/disk/by-label lookup (e.g. a
    permissions problem or a race with the directory disappearing) is still the
    expected "can't read a label here" case and must still degrade to None, now with
    a debug-level trace instead of total silence."""
    monkeypatch.setattr(monitoring.os, "name", "posix")
    monkeypatch.setattr(monitoring.os.path, "isdir", lambda p: True)

    def raise_oserror(p):
        raise OSError("Permission denied")
    monkeypatch.setattr(monitoring.os, "listdir", raise_oserror)

    with caplog.at_level("DEBUG", logger="monitoring"):
        result = monitoring._query_volume_label("/mnt/media", "/dev/sdb1")
    assert result is None
    assert "Could not read volume label" in caplog.text


def test_query_volume_label_no_longer_swallows_unexpected_exceptions(monkeypatch):
    """The old bare `except Exception: pass` would have hidden this; narrowing to
    (OSError, TypeError, AttributeError) means a genuine bug here (anything else)
    must propagate instead of quietly reading as "no label available"."""
    monkeypatch.setattr(monitoring.os, "name", "posix")
    monkeypatch.setattr(monitoring.os.path, "isdir", lambda p: True)

    def raise_value_error(p):
        raise ValueError("something actually went wrong")
    monkeypatch.setattr(monitoring.os, "listdir", raise_value_error)

    with pytest.raises(ValueError):
        monitoring._query_volume_label("/mnt/media", "/dev/sdb1")


def test_background_refresh_now_starts_on_every_platform(monkeypatch):
    """It used to return early off Windows. The CPU half of the loop applies
    everywhere, and that's what keeps the blocking sample out of the request path."""
    started = []
    monkeypatch.setattr(monitoring.threading, "Thread",
                        lambda **kwargs: started.append(kwargs) or SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(monitoring.os, "name", "posix")
    # Restored afterwards: a max_age left behind tells every later test in this
    # process that a background loop is running.
    monkeypatch.setitem(monitoring._CPU_CACHE, "max_age", None)
    monitoring.start_background_refresh(10)
    assert len(started) == 1
    assert monitoring._CPU_CACHE["max_age"] == 35


def test_cache_summary_reports_iso_timestamps(clean_cpu_cache):
    """The caches stamp themselves with time.time() floats; static/js/local_time.js
    parses ISO strings and silently leaves anything else showing its raw fallback
    text, so the conversion has to happen before the template sees it."""
    monitoring._CPU_CACHE.update({"per_core": [5.0], "updated_at": 1_700_000_000.0})
    entry = next(c for c in monitoring.cache_summary() if c["name"].startswith("CPU"))
    assert entry["updated_at"].startswith("2023-11-14T")
    assert entry["entries"] == 1

    monitoring._CPU_CACHE["updated_at"] = None
    entry = next(c for c in monitoring.cache_summary() if c["name"].startswith("CPU"))
    assert entry["updated_at"] is None


def test_clear_caches_resets_every_module_cache(clean_cpu_cache):
    monitoring._WINDOWS_CACHE.update({"vms": [{"name": "vm1"}], "cpu_temp_c": 45,
                                      "disk_details": {"C": {}}, "updated_at": 1.0})
    monitoring._CPU_CACHE.update({"per_core": [3.0], "updated_at": 1.0, "sampled_at": 1.0})
    monitoring._volume_label_cache["/dev/sda1"] = "Media"
    monitoring._perdisk_io_cache["PhysicalDrive0"] = {"time": 1.0, "read_bytes": 1, "write_bytes": 1}
    monitoring._net_cache.update({"time": 1.0, "sent_bytes": 1, "recv_bytes": 1})
    monitoring._RATES_CACHE.update({"network": {"up_mb_s": 1, "down_mb_s": 1},
                                    "disk_io": {"PhysicalDrive0": {}}, "updated_at": 1.0})

    monitoring.clear_caches()
    assert monitoring._RATES_CACHE == {"network": None, "disk_io": {}, "updated_at": None}

    assert monitoring._WINDOWS_CACHE["vms"] == []
    assert monitoring._WINDOWS_CACHE["cpu_temp_c"] is None
    assert monitoring._CPU_CACHE["updated_at"] is None
    assert monitoring._volume_label_cache == {}
    assert monitoring._perdisk_io_cache == {}
    assert monitoring._net_cache["time"] is None


# ---------------------------------------------------------------------------
# Windows queries on their own cadence, off the CPU sampler's thread (PERF-01)
# ---------------------------------------------------------------------------
@pytest.fixture
def fake_windows_jobs(monkeypatch):
    """Both Windows jobs replaced by recorders, their schedule reset, and every
    thread they start joined before the test ends."""
    calls = []
    for name in list(monitoring._WINDOWS_JOBS):
        interval, _ = monitoring._WINDOWS_JOBS[name]
        monkeypatch.setitem(monitoring._WINDOWS_JOBS, name,
                            (interval, lambda name=name: calls.append(name)))
    for job in monitoring._windows_job_state.values():
        job.update({"due_at": 0.0, "running": False})
    yield calls
    for job in monitoring._windows_job_state.values():
        job.update({"due_at": 0.0, "running": False})


def _run_due(now):
    for thread in monitoring._dispatch_due_windows_jobs(now):
        thread.join(timeout=5)


def test_each_windows_job_runs_on_its_own_cadence(fake_windows_jobs):
    """VMs and CPU temperature every minute, the disk mapping and temperatures every
    twelve - not all three PowerShell queries every ten seconds."""
    _run_due(1000)
    assert sorted(fake_windows_jobs) == ["disk_details", "vms_and_cpu_temp"]
    fake_windows_jobs.clear()
    _run_due(1030)
    assert fake_windows_jobs == []
    _run_due(1060)
    assert fake_windows_jobs == ["vms_and_cpu_temp"]
    fake_windows_jobs.clear()
    _run_due(1000 + 12 * 60)
    assert sorted(fake_windows_jobs) == ["disk_details", "vms_and_cpu_temp"]


def test_a_job_still_running_is_not_started_again(monkeypatch, fake_windows_jobs):
    release = threading.Event()
    starts = []

    def hanging():
        starts.append(1)
        release.wait(timeout=5)

    monkeypatch.setitem(monitoring._WINDOWS_JOBS, "disk_details", (1, hanging))
    first = monitoring._dispatch_due_windows_jobs(1000)
    monitoring._dispatch_due_windows_jobs(2000)      # long past due, but still running
    release.set()
    for thread in first:
        thread.join(timeout=5)
    assert starts == [1]
    _run_due(3000)
    assert starts == [1, 1]


def test_the_cpu_sample_keeps_refreshing_while_a_powershell_query_hangs(monkeypatch, clean_cpu_cache):
    """The point of moving the queries off the loop's thread: a PowerShell call stuck
    until its timeout must not hold up the CPU sample, or the cache goes stale and
    every page falls back to a blocking psutil read."""
    monkeypatch.setattr(monitoring.os, "name", "nt")
    release = threading.Event()
    entered = threading.Event()

    def hanging_powershell(*args, **kwargs):
        entered.set()
        release.wait(timeout=10)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(monitoring.subprocess, "run", hanging_powershell)
    monkeypatch.setattr(monitoring.psutil, "cpu_percent",
                        lambda interval=None, percpu=False: [25.0])
    for job in monitoring._windows_job_state.values():
        job.update({"due_at": 0.0, "running": False})
    try:
        monitoring._CPU_CACHE["sampled_at"] = time.time() - 5
        started = time.monotonic()
        monitoring._background_tick()
        assert entered.wait(timeout=5)             # a query is now stuck in PowerShell
        assert time.monotonic() - started < 2      # ...and the tick didn't wait for it
        first = monitoring._CPU_CACHE["updated_at"]
        assert monitoring._CPU_CACHE["per_core"] == [25.0]

        monitoring._CPU_CACHE["sampled_at"] = time.time() - 5
        monitoring._background_tick()               # the next tick, query still stuck
        assert monitoring._CPU_CACHE["updated_at"] > first
        assert any(job["running"] for job in monitoring._windows_job_state.values())
    finally:
        release.set()
        for thread in threading.enumerate():
            if thread.name.startswith("monitoring-") and thread is not threading.current_thread():
                thread.join(timeout=10)
        for job in monitoring._windows_job_state.values():
            job.update({"due_at": 0.0, "running": False})


def test_the_windows_jobs_fill_the_same_cache_as_before(monkeypatch):
    """Same values exposed, just refreshed on their own schedules."""
    monkeypatch.setattr(monitoring, "get_vm_snapshot", lambda: [{"name": "vm1"}])
    monkeypatch.setattr(monitoring, "_query_cpu_temp", lambda: 41.5)
    monkeypatch.setattr(monitoring, "_query_windows_disk_details",
                        lambda: {"C": {"disk_number": 0, "temp_c": 30.0}})
    monkeypatch.setitem(monitoring._WINDOWS_CACHE, "vms", [])
    monitoring._refresh_vms_and_cpu_temp()
    monitoring._refresh_disk_details()
    assert monitoring._WINDOWS_CACHE["vms"] == [{"name": "vm1"}]
    assert monitoring._WINDOWS_CACHE["cpu_temp_c"] == 41.5
    assert monitoring._WINDOWS_CACHE["disk_details"] == {"C": {"disk_number": 0, "temp_c": 30.0}}
    monitoring.clear_caches()


def test_clearing_the_caches_makes_every_windows_job_due_again(fake_windows_jobs):
    """Otherwise the disk mapping would stay empty for up to twelve minutes after the
    admin's clear-caches button, and every disk's temperature and I/O with it."""
    _run_due(1000)
    fake_windows_jobs.clear()
    monitoring.clear_caches()
    _run_due(1001)
    assert sorted(fake_windows_jobs) == ["disk_details", "vms_and_cpu_temp"]


# ---------------------------------------------------------------------------
# Throughput rates computed by the loop, not by whoever asks (PERF-08)
# ---------------------------------------------------------------------------
@pytest.fixture
def running_loop(monkeypatch):
    """What a started background loop looks like to readers, restored afterwards."""
    monkeypatch.setitem(monitoring._CPU_CACHE, "max_age", 35)
    saved = dict(monitoring._RATES_CACHE), dict(monitoring._net_cache)
    yield
    monitoring._RATES_CACHE.update(saved[0])
    monitoring._net_cache.update(saved[1])


def _net_counters(sent, recv):
    return SimpleNamespace(bytes_sent=sent, bytes_recv=recv)


def test_callers_read_the_rate_the_loop_published(running_loop, monkeypatch):
    """Two callers milliseconds apart used to each move the shared baseline, turning a
    steady transfer into a spike. Now neither takes a reading at all."""
    monitoring._RATES_CACHE.update({"network": {"up_mb_s": 1.5, "down_mb_s": 4.0},
                                    "disk_io": {}, "updated_at": time.time()})

    def explode():
        raise AssertionError("a caller must not take its own network reading")

    monkeypatch.setattr(monitoring.psutil, "net_io_counters", explode)
    baseline = dict(monitoring._net_cache)
    first = monitoring.get_resource_snapshot()["network"]
    second = monitoring.get_resource_snapshot()["network"]
    assert first == second == {"up_mb_s": 1.5, "down_mb_s": 4.0}
    assert monitoring._net_cache == baseline


def test_the_loop_measures_each_rate_over_one_tick(running_loop, monkeypatch):
    readings = iter([_net_counters(0, 0), _net_counters(10 * 1024 ** 2, 20 * 1024 ** 2)])
    monkeypatch.setattr(monitoring.psutil, "net_io_counters", lambda: next(readings))
    clock = iter([1000.0, 1000.0, 1010.0, 1010.0])
    monkeypatch.setattr(monitoring.time, "time", lambda: next(clock))
    monitoring._net_cache.update({"time": None, "sent_bytes": None, "recv_bytes": None})

    monitoring._refresh_rates()
    assert monitoring._RATES_CACHE["network"] is None       # first tick: a baseline only
    monitoring._refresh_rates()
    assert monitoring._RATES_CACHE["network"] == {"up_mb_s": 1.0, "down_mb_s": 2.0}


def test_per_disk_io_is_read_from_the_loop_too(running_loop, monkeypatch):
    monkeypatch.setattr(monitoring.os, "name", "nt")
    monkeypatch.setattr(monitoring, "_get_volume_label", lambda mountpoint, device: None)
    monkeypatch.setattr(monitoring.psutil, "disk_partitions", lambda all=False: [
        SimpleNamespace(device="C:\\", mountpoint="C:\\", fstype="NTFS")])
    monkeypatch.setattr(monitoring.psutil, "disk_usage", lambda path: SimpleNamespace(
        percent=50.0, used=50 * 1024 ** 3, total=100 * 1024 ** 3, free=50 * 1024 ** 3))
    monkeypatch.setitem(monitoring._WINDOWS_CACHE, "disk_details",
                        {"C": {"disk_number": 0, "temp_c": 33.0}})
    monitoring._RATES_CACHE.update({"network": None, "updated_at": time.time(),
                                    "disk_io": {"PhysicalDrive0": {"read_mb_s": 5.0, "write_mb_s": 1.0}}})

    def explode(*args, **kwargs):
        raise AssertionError("a caller must not take its own disk reading")

    monkeypatch.setattr(monitoring.psutil, "disk_io_counters", explode)
    [disk] = monitoring._get_disk_snapshots()
    assert disk["io"] == {"read_mb_s": 5.0, "write_mb_s": 1.0}
    assert disk["temp_c"] == 33.0


def test_before_the_loop_publishes_there_is_no_rate_rather_than_a_callers_own(running_loop, monkeypatch):
    """The first tick after startup (or after clear_caches) has nothing yet. Readers
    get "no reading", the same answer the very first call always gave."""
    monitoring._RATES_CACHE.update({"network": None, "disk_io": {}, "updated_at": None})
    monkeypatch.setattr(monitoring.psutil, "net_io_counters",
                        lambda: (_ for _ in ()).throw(AssertionError("no own reading")))
    assert monitoring.get_resource_snapshot()["network"] is None


@pytest.mark.parametrize("state", ["no loop", "dead loop"])
def test_without_a_live_loop_callers_measure_for_themselves(running_loop, monkeypatch, state):
    """Tests, an entry point that never started the loop, or a loop that died: a real
    reading beats a frozen number, so the old per-call delta is still there."""
    if state == "no loop":
        monkeypatch.setitem(monitoring._CPU_CACHE, "max_age", None)
        monitoring._RATES_CACHE.update({"network": None, "updated_at": None})
    else:
        monitoring._RATES_CACHE.update({"network": {"up_mb_s": 9.0, "down_mb_s": 9.0},
                                        "updated_at": time.time() - 500})
    monitoring._net_cache.update({"time": time.time() - 10, "sent_bytes": 0, "recv_bytes": 0})
    monkeypatch.setattr(monitoring.psutil, "net_io_counters",
                        lambda: _net_counters(10 * 1024 ** 2, 10 * 1024 ** 2))
    rate = monitoring.get_resource_snapshot()["network"]
    assert rate is not None and rate != {"up_mb_s": 9.0, "down_mb_s": 9.0}
    assert 0.8 < rate["up_mb_s"] < 1.2


def test_every_tick_publishes_fresh_rates(running_loop, monkeypatch):
    monkeypatch.setattr(monitoring.psutil, "cpu_percent", lambda interval=None, percpu=False: [1.0])
    # A real disk refresh thread would outlive this test; that part has its own tests.
    monkeypatch.setattr(monitoring, "_dispatch_disk_refresh", lambda: None)
    monitoring._RATES_CACHE["updated_at"] = None
    monitoring._background_tick()
    assert monitoring._RATES_CACHE["updated_at"] is not None

# ---------------------------------------------------------------------------
# NVML session: initialised once, never shut down per call (NVRM pool leak)
# ---------------------------------------------------------------------------
def _fake_pynvml(monkeypatch, fail_on=None):
    """A pynvml stand-in that counts init/shutdown. fail_on: name of a call that raises."""
    import sys
    calls = {"init": 0, "shutdown": 0, "fail": fail_on}

    def maybe_fail(name):
        if calls["fail"] == name:
            raise RuntimeError("NVML_ERROR_GPU_IS_LOST")

    def init():
        calls["init"] += 1

    def shutdown():
        calls["shutdown"] += 1

    def util(handle):
        maybe_fail("util")
        return SimpleNamespace(gpu=42)

    mod = SimpleNamespace(
        nvmlInit=init, nvmlShutdown=shutdown,
        nvmlDeviceGetCount=lambda: 1,
        nvmlDeviceGetHandleByIndex=lambda i: object(),
        nvmlDeviceGetName=lambda h: b"Fake GPU",
        nvmlDeviceGetUtilizationRates=util,
        nvmlDeviceGetMemoryInfo=lambda h: SimpleNamespace(used=1024 ** 3, total=6 * 1024 ** 3),
        nvmlDeviceGetTemperature=lambda h, kind: 50,
        NVML_TEMPERATURE_GPU=0,
    )
    monkeypatch.setitem(sys.modules, "pynvml", mod)
    monitoring._nvml_state["initialised"] = False
    return calls


def test_gpu_snapshot_initialises_nvml_once_and_never_shuts_it_down(monkeypatch):
    calls = _fake_pynvml(monkeypatch)
    for _ in range(25):
        gpus = monitoring._get_gpu_snapshot()
    assert gpus and gpus[0]["name"] == "Fake GPU" and gpus[0]["util_percent"] == 42
    assert calls["init"] == 1
    assert calls["shutdown"] == 0


def test_gpu_snapshot_reinitialises_after_an_nvml_error(monkeypatch):
    calls = _fake_pynvml(monkeypatch, fail_on="util")
    assert monitoring._get_gpu_snapshot() == []
    assert calls["init"] == 1 and calls["shutdown"] == 1  # best-effort drop of the dead session
    assert monitoring._nvml_state["initialised"] is False
    calls["fail"] = None  # driver recovered
    assert monitoring._get_gpu_snapshot()[0]["name"] == "Fake GPU"
    assert calls["init"] == 2


def test_gpu_snapshot_survives_a_failing_shutdown_during_recovery(monkeypatch):
    import sys
    calls = _fake_pynvml(monkeypatch, fail_on="util")
    sys.modules["pynvml"].nvmlShutdown = lambda: (_ for _ in ()).throw(RuntimeError("uninitialised"))
    assert monitoring._get_gpu_snapshot() == []
    assert monitoring._nvml_state["initialised"] is False


def test_gpu_snapshot_keeps_the_gpu_when_only_temperature_fails(monkeypatch):
    import sys
    calls = _fake_pynvml(monkeypatch)
    def boom(h, kind):
        raise RuntimeError("not supported")
    sys.modules["pynvml"].nvmlDeviceGetTemperature = boom
    gpus = monitoring._get_gpu_snapshot()
    assert gpus[0]["temp_c"] is None and calls["init"] == 1 and calls["shutdown"] == 0


def test_gpu_snapshot_is_empty_without_pynvml(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "pynvml", None)  # makes `import pynvml` raise ImportError
    assert monitoring._get_gpu_snapshot() == []


def test_clear_caches_does_not_drop_the_nvml_session(monkeypatch):
    calls = _fake_pynvml(monkeypatch)
    monitoring._get_gpu_snapshot()
    monitoring.clear_caches()
    monitoring._get_gpu_snapshot()
    assert calls["init"] == 1 and calls["shutdown"] == 0


# ---------------------------------------------------------------------------
# Disk usage comes from the background loop, not from the request (audit #P3)
# ---------------------------------------------------------------------------
@pytest.fixture
def clean_disk_cache():
    monitoring.clear_caches()
    with monitoring._disk_job_lock:
        monitoring._disk_job.update({"running": False, "token": None})
    yield
    monitoring.clear_caches()
    with monitoring._disk_job_lock:
        monitoring._disk_job.update({"running": False, "token": None})


def _no_live_disk_reads(monkeypatch):
    monkeypatch.setattr(monitoring, "_get_disk_snapshots",
                        lambda: (_ for _ in ()).throw(AssertionError("live disk read")))


def test_a_current_disk_reading_is_served_from_the_cache(running_loop, clean_disk_cache, monkeypatch):
    monitoring._DISK_CACHE.update({"disks": [{"path": "/cached"}], "updated_at": time.time()})
    _no_live_disk_reads(monkeypatch)
    assert monitoring._get_disks() == [{"path": "/cached"}]


def test_a_stuck_refresh_serves_the_last_reading_instead_of_waiting(
        running_loop, clean_disk_cache, monkeypatch):
    """The failure this exists for: a drive that hangs disk_usage() must not hang every
    page that shows a disk, too."""
    monitoring._DISK_CACHE.update({"disks": [{"path": "/old"}], "updated_at": time.time() - 3600})
    monitoring._disk_job["running"] = True
    _no_live_disk_reads(monkeypatch)
    assert monitoring._get_disks() == [{"path": "/old"}]


@pytest.mark.parametrize("state", ["no loop", "dead loop", "nothing published"])
def test_without_a_working_loop_disks_are_read_live(running_loop, clean_disk_cache, monkeypatch, state):
    if state == "no loop":
        monkeypatch.setitem(monitoring._CPU_CACHE, "max_age", None)
        monitoring._DISK_CACHE.update({"disks": [{"path": "/cached"}], "updated_at": time.time()})
    elif state == "dead loop":
        monitoring._DISK_CACHE.update({"disks": [{"path": "/cached"}], "updated_at": time.time() - 3600})
    monkeypatch.setattr(monitoring, "_get_disk_snapshots", lambda: [{"path": "/live"}])
    assert monitoring._get_disks() == [{"path": "/live"}]


def test_a_refresh_publishes_and_never_overlaps_itself(clean_disk_cache, monkeypatch):
    release = threading.Event()
    calls = []

    def slow_snapshot():
        calls.append(1)
        release.wait(timeout=10)
        return [{"path": "/fresh"}]

    monkeypatch.setattr(monitoring, "_get_disk_snapshots", slow_snapshot)
    first = monitoring._dispatch_disk_refresh()
    assert first is not None
    assert monitoring._dispatch_disk_refresh() is None  # still running: skipped
    release.set()
    first.join(timeout=10)
    assert calls == [1]
    assert monitoring._DISK_CACHE["disks"] == [{"path": "/fresh"}]
    assert monitoring._disk_job["running"] is False


def test_a_refresh_started_before_a_cache_clear_does_not_publish(clean_disk_cache, monkeypatch):
    release = threading.Event()

    def slow_snapshot():
        release.wait(timeout=10)
        return [{"path": "/stale"}]

    monkeypatch.setattr(monitoring, "_get_disk_snapshots", slow_snapshot)
    thread = monitoring._dispatch_disk_refresh()
    monitoring.clear_caches()
    release.set()
    thread.join(timeout=10)
    assert monitoring._DISK_CACHE["disks"] == []
    assert monitoring._DISK_CACHE["updated_at"] is None


def test_the_loop_tick_dispatches_a_disk_refresh(running_loop, clean_disk_cache, monkeypatch):
    monkeypatch.setattr(monitoring.psutil, "cpu_percent", lambda interval=None, percpu=False: [1.0])
    dispatched = []
    monkeypatch.setattr(monitoring, "_dispatch_disk_refresh", lambda: dispatched.append(1))
    monitoring._background_tick()
    assert dispatched == [1]


def test_an_abandoned_refresh_cannot_clear_a_newer_refreshs_running_flag(
        clean_disk_cache, monkeypatch):
    """A refresh left behind (its flag reset by hand, as a test fixture does) finishing
    late must not mark the newer, still-running one as done - that would let a second
    refresh start on top of it. This was a real flaky failure in the suite."""
    gate_old, gate_new = threading.Event(), threading.Event()
    gates = [gate_old, gate_new]
    monkeypatch.setattr(monitoring, "_get_disk_snapshots",
                        lambda: gates.pop(0).wait(timeout=10) and [])
    old = monitoring._dispatch_disk_refresh()
    with monitoring._disk_job_lock:
        monitoring._disk_job.update({"running": False, "token": None})
    new = monitoring._dispatch_disk_refresh()
    gate_old.set()
    old.join(timeout=10)
    assert monitoring._disk_job["running"] is True       # still the new one's
    assert monitoring._dispatch_disk_refresh() is None
    gate_new.set()
    new.join(timeout=10)
    assert monitoring._disk_job["running"] is False

