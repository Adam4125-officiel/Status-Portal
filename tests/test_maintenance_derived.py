"""Maintenance derived at read time (2.1.1).

A window no longer writes 'maintenance' + manual_override=1 into the service. Whether a
service is in maintenance is read from the windows in progress (db.list_services()), its
checks keep running, and nothing opens an incident or sends a down alert while a window
covers it - from any source. docs/HISTORY.md -> "Maintenance that still opened an
incident" has how the stored version broke.

The loop tests drive the real run_health_checks() against a real closed port; only the
sleep between cycles is replaced, so each test decides what happens between them."""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from test_app import _closed_port_url, _end_maintenance_window_now, _slow_arr_server
from test_device_api import HEADERS
from test_device_api import URL as DEVICE_URL
from test_device_api import _enable as _enable_device_api

import db
import health as health_module
import notifications

CYCLE_SLEEP = 98765  # the loop's own sleep; any other value is a retry and really sleeps


class _Stop(Exception):
    pass


def _run_cycles(monkeypatch, between):
    """Runs the real health-check loop for len(between) + 1 cycles. between[i] runs after
    cycle i+1, in place of the sleep before the next one."""
    steps = list(between)
    real_sleep = time.sleep

    def fake_sleep(seconds):
        if seconds != CYCLE_SLEEP:
            return real_sleep(seconds)
        if not steps:
            raise _Stop
        steps.pop(0)()

    monkeypatch.setattr(health_module.config, "CHECK_INTERVAL_SECONDS", CYCLE_SLEEP)
    monkeypatch.setattr(health_module.time, "sleep", fake_sleep)
    monkeypatch.setattr(health_module, "_check_low_disk_space", lambda snapshot: None)
    monkeypatch.setattr(health_module.monitoring, "get_resource_snapshot", dict)
    with pytest.raises(_Stop):
        health_module.run_health_checks()


def _window(service_id, title="Planned work"):
    now = datetime.now(timezone.utc)
    return db.create_maintenance_window({
        "title": title,
        "starts_at": (now - timedelta(minutes=5)).isoformat(),
        "ends_at": (now + timedelta(hours=1)).isoformat(),
    }, [service_id])


def _down_service(name="Bazarr", **extra):
    for service in db.list_services():
        db.delete_service(service["id"])
    data = {"name": name, "url": "http://bazarr.example", "auto_check": 1,
            "check_url": _closed_port_url(), "auto_incident": 1, "retry_count": 0}
    data.update(extra)
    return db.create_service(data)


def _incidents(sid):
    conn = db.get_db()
    rows = conn.execute("SELECT * FROM incidents WHERE service_id=?", (sid,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_async",
                        lambda title, msg, **kw: calls.append((kw.get("kind"), title)))
    return calls


def test_overlapping_windows_open_nothing_until_the_last_one_ends(isolated_db, monkeypatch, sent):
    """The whole decision in one run of the real loop: a service that is really down,
    with auto_incident on *and* a linked integration with auto_incident on (the Bazarr
    setup), under two overlapping windows. No incident and no down alert from either
    source while any window covers it; the public side says 'maintenance' while the
    stored status says 'down'; and exactly one incident, with one alert, on the first
    cycle after the last window ends."""
    sid = _down_service()
    db.create_integration({"name": "Bazarr", "kind": "arr", "base_url": _closed_port_url(),
                            "api_key": "k", "enabled": 1, "service_id": sid, "auto_incident": 1})
    first = _window(sid, "First")
    windows = {}

    def during(label):
        def check():
            service = db.get_service(sid)
            assert service["status"] == "maintenance", label
            assert service["checked_status"] == "down", label  # the check really ran
            assert service["manual_override"] == 0, label
            assert _incidents(sid) == [], label
            assert not any(kind == "down" for kind, _ in sent), label
        return check

    def open_second():
        during("after cycle 1")()
        windows["second"] = _window(sid, "Second")

    def end_first():
        during("after cycle 2")()
        _end_maintenance_window_now(first)
        assert db.get_service(sid)["status"] == "maintenance"  # the second still covers it

    def end_second():
        during("after cycle 3")()
        _end_maintenance_window_now(windows["second"])

    _run_cycles(monkeypatch, [open_second, end_first, end_second])

    incidents = _incidents(sid)
    assert len(incidents) == 1 and incidents[0]["status"] == "investigating"
    assert [title for kind, title in sent if kind == "down"] == ["Bazarr is down"]
    assert db.get_service(sid)["status"] == "down"
    started = [title for kind, title in sent if kind == "maintenance" and "started" in title]
    assert started == ["Maintenance started: Bazarr", "Maintenance started: Bazarr"]


def test_checks_during_a_window_are_left_out_of_uptime(isolated_db, monkeypatch, sent):
    """The checks run, and their history rows say 'maintenance', so planned downtime
    doesn't count as an outage."""
    sid = _down_service()
    _window(sid)
    _run_cycles(monkeypatch, [lambda: None])
    assert db.get_uptime_percentage(sid) is None  # nothing counted, nothing against it
    daily = db.get_daily_history()[sid]
    (checks, down, maintenance), = daily.values()
    assert (checks, down, maintenance) == (2, 0, 2)


def test_an_incident_open_before_the_window_resolves_during_it(isolated_db, monkeypatch, sent):
    """Only the open side is held back. The web check's resolve side still runs, so an
    incident opened before the window closes when the service answers again - it reads
    the *stored* status as the previous one, not the 'maintenance' visitors see."""
    sid = _down_service()
    _run_cycles(monkeypatch, [])
    (incident,) = _incidents(sid)

    _window(sid)
    server, url = _slow_arr_server(0)
    try:
        conn = db.get_db()
        conn.execute("UPDATE services SET check_url=? WHERE id=?", (url, sid))
        conn.commit()
        conn.close()
        _run_cycles(monkeypatch, [])
    finally:
        server.shutdown()
    assert db.get_incident(incident["id"])["status"] == "resolved"
    assert db.get_service(sid)["status"] == "maintenance"
    assert db.get_service(sid)["checked_status"] == "operational"


def test_no_retries_during_a_window(isolated_db):
    """A failed check is retried to avoid a false alarm - there is no alarm to avoid
    during a window, and a retry would only show "retrying" over "Maintenance"."""
    sid = _down_service(retry_count=3, retry_interval_seconds=2)
    _window(sid)
    db.process_maintenance_windows()
    started = time.monotonic()
    status, _ = health_module._check_service_status(db.get_service(sid))
    assert status == "down"
    assert time.monotonic() - started < 1.5


def test_a_dependency_in_maintenance_doesnt_degrade_its_dependents(isolated_db):
    """Same as before 2.1.1, when the dependency's row said 'maintenance': the loop's
    dependency snapshot reads the displayed status, so a dependency that is down inside
    its own window doesn't drag the services that depend on it to 'degraded'."""
    dep = _down_service("NAS")
    server, url = _slow_arr_server(0)
    try:
        app = db.create_service({"name": "Jellyfin", "url": "", "auto_check": 1,
                                  "check_url": url, "retry_count": 0})
        db.set_service_dependencies(app, [dep])
        db.record_check_result(dep, "down", None)
        _window(dep)
        db.process_maintenance_windows()
        services = db.list_services()
        status_by_id = {s["id"]: s["status"] for s in services}
        health_module._check_and_record_service(next(s for s in services if s["id"] == app),
                                                status_by_id)
    finally:
        server.shutdown()
    assert db.get_service(app)["status"] == "operational"


def test_every_visitor_facing_output_still_says_maintenance(client):
    """External readers - /api/status, the device API (Status-ESP, the Jelly Portal
    plugin), the badges, the public page - see exactly what they saw before 2.1.1:
    'maintenance', and manual_override 1 on /api/status. What the check really says
    stays on the admin side."""
    sid = _down_service()
    db.record_check_result(sid, "down", None)
    _window(sid)
    db.process_maintenance_windows()

    published = next(s for s in client.get("/api/status").get_json()["services"] if s["id"] == sid)
    assert published["status"] == "maintenance"
    assert published["manual_override"] == 1
    assert published["retrying"] is False and published["in_grace_period"] is False
    assert "checked_status" not in published and "in_maintenance" not in published
    assert client.get("/api/status").get_json()["overall"] == "maintenance"

    _enable_device_api()
    summary = json.loads(client.get(DEVICE_URL + "?services=all", headers=HEADERS).get_data(as_text=True))
    assert summary["services"]["maintenance"] == 1 and summary["services"]["down"] == 0
    assert [i["status"] for i in summary["services"]["items"]] == ["maintenance"]

    assert b">maintenance</text>" in client.get(f"/badge/{sid}.svg").data
    assert b">maintenance</text>" in client.get("/badge.svg").data
    page = client.get("/").get_data(as_text=True)
    assert "Maintenance" in page and ">Down<" not in page


def test_the_admin_sees_what_the_checks_really_say(client):
    sid = _down_service()
    db.record_check_result(sid, "down", None)
    _window(sid)
    db.process_maintenance_windows()
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    assert "(checks: down)" in client.get("/admin/services").get_data(as_text=True)
    assert "In maintenance: Bazarr (checks say down)" in client.get("/admin").get_data(as_text=True)
    form = client.get(f"/admin/services/{sid}/edit").get_data(as_text=True)
    # The form is prefilled with the stored status - saving it must not write
    # 'maintenance' into the service.
    assert '<option value="down" selected' in form
    assert '<option value="maintenance" selected' not in form


def test_deleting_a_window_in_progress_ends_the_maintenance_at_once(isolated_db):
    sid = _down_service()
    db.record_check_result(sid, "down", None)
    mid = _window(sid)
    db.process_maintenance_windows()
    db.delete_maintenance_window(mid)
    assert db.get_service(sid)["status"] == "down"


# ---------------------------------------------------------------------------
# The one-time cleanup on upgrade (db._migrate_maintenance_off_services)
# ---------------------------------------------------------------------------
# Each test writes what 2.1.0's process_maintenance_windows() left behind (the
# snapshots only 2.1.0 writes, and the service row it overwrote), then runs init_db()
# again - what the first start of 2.1.1 does.

def _old_window(sid, starts, ends, pre, ended):
    """A window as 2.1.0 stored it once applied: its own pre-window snapshot."""
    mid = db.create_maintenance_window({"title": f"{starts}-{ends}", "starts_at": starts,
                                        "ends_at": ends}, [sid])
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET applied=1, ended=?, pre_status=?, "
                 "pre_manual_override=? WHERE id=?", (int(ended), pre[0], pre[1], mid))
    conn.execute("UPDATE maintenance_window_services SET pre_status=?, pre_manual_override=? "
                 "WHERE window_id=?", (pre[0], pre[1], mid))
    conn.commit()
    conn.close()
    return mid


def _set_stored(sid, status, manual_override):
    conn = db.get_db()
    conn.execute("UPDATE services SET status=?, manual_override=? WHERE id=?",
                 (status, manual_override, sid))
    conn.commit()
    conn.close()


def _stored(sid):
    conn = db.get_db()
    row = conn.execute("SELECT status, manual_override FROM services WHERE id=?", (sid,)).fetchone()
    conn.close()
    return tuple(row)


def _upgrade():
    db.init_db()


def _snapshots_left():
    conn = db.get_db()
    count = conn.execute("SELECT COUNT(*) FROM maintenance_window_services WHERE pre_status IS NOT NULL"
                         ).fetchone()[0] + conn.execute(
        "SELECT COUNT(*) FROM maintenance_windows WHERE pre_status IS NOT NULL").fetchone()[0]
    conn.close()
    return count


PAST, LATER, FUTURE = "2000-01-01T00:00", "2000-01-01T06:00", "2099-01-01T00:00"


def test_upgrade_unsticks_a_service_left_by_two_overlapping_windows(isolated_db):
    """The ROADMAP repro: A ran 00:00-12:00, B started at 06:00 while A covered the
    service and snapshotted ('maintenance', 1), A ended (restored the real state),
    then B ended last and put ('maintenance', 1) back. Stuck for good under 2.1.0."""
    sid = _down_service()
    _old_window(sid, PAST, "2000-01-01T12:00", ("operational", 0), ended=True)
    _old_window(sid, LATER, "2000-01-01T18:00", ("maintenance", 1), ended=True)
    _set_stored(sid, "maintenance", 1)
    _upgrade()
    assert _stored(sid) == ("operational", 0)
    assert db.get_service(sid)["status"] == "operational"


def test_upgrade_gives_back_a_service_under_two_windows_still_in_progress(isolated_db):
    sid = _down_service()
    _old_window(sid, PAST, FUTURE, ("degraded", 0), ended=False)
    _old_window(sid, LATER, FUTURE, ("maintenance", 1), ended=False)
    _set_stored(sid, "maintenance", 1)
    _upgrade()
    assert _stored(sid) == ("degraded", 0)
    assert db.get_service(sid)["status"] == "maintenance"  # from the windows, until they end


def test_upgrade_gives_back_a_service_under_one_window_in_progress(isolated_db):
    sid = _down_service()
    _old_window(sid, PAST, FUTURE, ("operational", 0), ended=False)
    _set_stored(sid, "maintenance", 1)
    _upgrade()
    assert _stored(sid) == ("operational", 0)
    assert db.get_service(sid)["in_maintenance"] is True


def test_upgrade_leaves_a_maintenance_set_by_hand_after_a_clean_window(isolated_db):
    sid = _down_service()
    _old_window(sid, PAST, LATER, ("operational", 0), ended=True)
    _set_stored(sid, "maintenance", 1)  # the admin forced it afterwards
    _upgrade()
    assert _stored(sid) == ("maintenance", 1)


def test_upgrade_leaves_a_maintenance_set_by_hand_before_a_window(isolated_db):
    """Forced to maintenance by hand, then a window ran over it: the window's snapshot
    is ('maintenance', 1) with no other window in progress at its start - that is the
    admin's own setting, and it stays."""
    sid = _down_service()
    _old_window(sid, PAST, FUTURE, ("maintenance", 1), ended=False)
    _set_stored(sid, "maintenance", 1)
    _upgrade()
    assert _stored(sid) == ("maintenance", 1)


def test_upgrade_leaves_services_no_window_touched(isolated_db):
    sid = _down_service()
    _set_stored(sid, "maintenance", 1)
    other = db.create_service({"name": "Other", "url": ""})
    _old_window(other, PAST, FUTURE, ("operational", 0), ended=False)
    _set_stored(other, "down", 1)  # forced to something else during the window: not ours
    _upgrade()
    assert _stored(sid) == ("maintenance", 1)
    assert _stored(other) == ("down", 1)


def test_the_snapshots_are_used_once(isolated_db):
    """From 2.1.1 on a window never writes to a service, so a ('maintenance', 1) row
    later is the admin's own choice - a restart must not undo it. The cleanup clears
    the snapshots it used, so there is nothing left for the next start to act on."""
    sid = _down_service()
    _old_window(sid, PAST, FUTURE, ("operational", 0), ended=False)
    _set_stored(sid, "maintenance", 1)
    _upgrade()
    assert _stored(sid) == ("operational", 0)
    assert _snapshots_left() == 0
    _set_stored(sid, "maintenance", 1)  # the admin forces it by hand afterwards
    db.init_db()
    assert _stored(sid) == ("maintenance", 1)


def test_a_rollback_to_2_1_0_and_back_is_cleaned_again(isolated_db):
    """The updater's rollback restores the code, never the database. Updated, rolled
    back to 2.1.0, a window started there (writing a snapshot and ('maintenance', 1)
    into the service again), updated again: the service must not stay forced with its
    checks off. 2.1.1-rc.2 cleaned up once behind a marker and missed exactly this."""
    sid = _down_service()
    _old_window(sid, PAST, LATER, ("operational", 0), ended=True)
    _upgrade()                                        # first update: nothing stuck
    assert _snapshots_left() == 0
    _old_window(sid, PAST, FUTURE, ("degraded", 0), ended=False)   # under 2.1.0 again
    _set_stored(sid, "maintenance", 1)
    _upgrade()                                        # updated once more
    assert _stored(sid) == ("degraded", 0)
    assert db.get_service(sid)["status"] == "maintenance"  # the window still covers it
    assert _snapshots_left() == 0


def test_a_start_with_no_snapshots_touches_nothing(isolated_db):
    sid = _down_service()
    _set_stored(sid, "maintenance", 1)
    db.init_db()
    assert _stored(sid) == ("maintenance", 1)
