import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import db


def test_init_db_retrofits_columns_on_a_pre_existing_database(tmp_path, monkeypatch):
    """Regression test for a real bug: a database created before a given column existed
    (services.group_name/auto_incident, incidents.auto_created,
    integrations.service_id/show_on_public) never got that column, because CREATE
    TABLE IF NOT EXISTS is a no-op once the table already exists - every save touching
    that column then failed with 'no such column'. init_db() must retrofit it without
    losing existing rows."""
    old_db_path = tmp_path / "old_schema.db"
    conn = sqlite3.connect(old_db_path)
    conn.execute("""
        CREATE TABLE services (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, description TEXT DEFAULT '',
            url TEXT NOT NULL, icon TEXT DEFAULT '⚙', status TEXT NOT NULL DEFAULT 'operational',
            manual_override INTEGER NOT NULL DEFAULT 0, auto_check INTEGER NOT NULL DEFAULT 0,
            check_url TEXT DEFAULT '', last_checked TEXT DEFAULT '', response_ms INTEGER DEFAULT NULL,
            sort_order INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT, service_id INTEGER, title TEXT NOT NULL,
            description TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'investigating',
            started_at TEXT NOT NULL, resolved_at TEXT DEFAULT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE integrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL,
            base_url TEXT NOT NULL, api_key TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.execute("INSERT INTO services (name, url) VALUES ('Jellyfin', 'http://server:8096')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(old_db_path))
    db.init_db()  # must not raise, and must not wipe the existing row

    service = db.get_service(1)
    assert service["name"] == "Jellyfin"  # pre-existing data survived
    assert service["auto_incident"] == 1  # backfilled with the column's default
    assert service["group_name"] == ""

    # These must no longer raise "no such column"
    db.update_service(1, {"name": "Jellyfin", "url": "http://server:8096", "auto_incident": 0})
    iid = db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr:8989",
                                  "api_key": "x", "service_id": 1, "show_on_public": 1})
    assert db.list_integrations_for_service(1)[0]["id"] == iid


def test_init_db_seeds_defaults(isolated_db):
    services = db.list_services()
    assert len(services) == 2
    assert {s["name"] for s in services} == {"Jellyfin", "SMB share"}


def test_service_crud(isolated_db):
    db.create_service({"name": "Test", "url": "http://example.com", "group_name": "Media"})
    new = [s for s in db.list_services() if s["name"] == "Test"][0]
    assert new["group_name"] == "Media"

    db.update_service(new["id"], {"name": "Test2", "url": "http://example.com", "group_name": "Other"})
    updated = db.get_service(new["id"])
    assert updated["name"] == "Test2"
    assert updated["group_name"] == "Other"

    db.delete_service(new["id"])
    assert db.get_service(new["id"]) is None


def test_service_ignore_in_overall_status_persists(isolated_db):
    sid = db.create_service({"name": "Test", "url": "http://example.com", "ignore_in_overall_status": 1})
    assert db.get_service(sid)["ignore_in_overall_status"] == 1

    db.update_service(sid, {"name": "Test", "url": "http://example.com", "ignore_in_overall_status": 0})
    assert db.get_service(sid)["ignore_in_overall_status"] == 0


def test_service_show_report_button_defaults_on_and_is_toggleable(isolated_db):
    sid = db.create_service({"name": "Test", "url": "http://example.com"})
    assert db.get_service(sid)["show_report_button"] == 1

    db.update_service(sid, {"name": "Test", "url": "http://example.com", "show_report_button": 0})
    assert db.get_service(sid)["show_report_button"] == 0

    db.update_service(sid, {"name": "Test", "url": "http://example.com", "show_report_button": 1})
    assert db.get_service(sid)["show_report_button"] == 1


def test_service_auto_incident_defaults_on_and_is_toggleable(isolated_db):
    # Default is on (1) when not specified, so existing behavior doesn't change for
    # anyone who doesn't touch the new checkbox.
    sid = db.create_service({"name": "Test", "url": "http://example.com"})
    assert db.get_service(sid)["auto_incident"] == 1

    db.update_service(sid, {"name": "Test", "url": "http://example.com", "auto_incident": 0})
    assert db.get_service(sid)["auto_incident"] == 0

    db.update_service(sid, {"name": "Test", "url": "http://example.com", "auto_incident": 1})
    assert db.get_service(sid)["auto_incident"] == 1


def test_service_links_replace(isolated_db):
    sid = db.list_services()[0]["id"]
    db.replace_service_links(sid, [("Tailscale", "http://100.0.0.1"), ("LAN", "http://192.168.1.1")])
    assert [l["label"] for l in db.list_service_links(sid)] == ["Tailscale", "LAN"]

    db.replace_service_links(sid, [("Only", "http://only.example")])
    links = db.list_service_links(sid)
    assert len(links) == 1 and links[0]["label"] == "Only"


def test_incident_lifecycle_and_updates(isolated_db):
    sid = db.list_services()[0]["id"]
    db.create_incident({"service_id": sid, "title": "Test outage", "status": "investigating"})
    incident = db.list_incidents()[0]
    assert incident["status"] == "investigating"
    assert incident["resolved_at"] is None

    db.create_incident_update(incident["id"], "Looking into it", "identified")
    updates = db.list_incident_updates(incident["id"])
    assert len(updates) == 1
    assert updates[0]["message"] == "Looking into it"

    db.update_incident(incident["id"], {"title": "Test outage", "status": "resolved"})
    resolved = db.get_incident(incident["id"])
    assert resolved["status"] == "resolved"
    assert resolved["resolved_at"] is not None


def test_list_incidents_max_age_days_hides_only_old_resolved(isolated_db):
    sid = db.list_services()[0]["id"]
    old_resolved = db.create_incident({"service_id": sid, "title": "Old resolved", "status": "resolved"})
    still_open = db.create_incident({"service_id": sid, "title": "Still open", "status": "investigating"})
    recent_resolved = db.create_incident({"service_id": sid, "title": "Recent resolved", "status": "resolved"})

    conn = db.get_db()
    conn.execute("UPDATE incidents SET resolved_at='2000-01-01T00:00:00' WHERE id=?", (old_resolved,))
    conn.commit()
    conn.close()

    ids = {i["id"] for i in db.list_incidents(max_age_days=30)}
    assert old_resolved not in ids
    assert still_open in ids
    assert recent_resolved in ids

    # Without a cutoff, everything (including the old resolved one) still shows.
    assert old_resolved in {i["id"] for i in db.list_incidents()}


def test_list_incidents_exclude_ids_returns_the_rest_newest_first(isolated_db):
    sid = db.list_services()[0]["id"]
    ids = [db.create_incident({"service_id": sid, "title": f"Incident {n}", "status": "resolved"}) for n in range(5)]
    first_page = db.list_incidents(limit=2)
    assert [i["id"] for i in first_page] == list(reversed(ids))[:2]

    second_page = db.list_incidents(limit=2, exclude_ids=[i["id"] for i in first_page])
    assert [i["id"] for i in second_page] == list(reversed(ids))[2:4]


def test_list_incidents_exclude_ids_ignores_max_age_days_filter(isolated_db):
    """Regression test for a real bug (2026-08-10): the "load more" endpoint used
    to re-apply the same max_age_days filter as the initial view, so anything
    older than the cutoff was permanently unreachable - the initial page hid it,
    and "load more" hid it again forever, defeating the point of the history
    feature entirely. Paging past the initial view must walk the FULL unfiltered
    timeline."""
    sid = db.list_services()[0]["id"]
    old1 = db.create_incident({"service_id": sid, "title": "Old 1", "status": "resolved"})
    old2 = db.create_incident({"service_id": sid, "title": "Old 2", "status": "resolved"})
    recent = db.create_incident({"service_id": sid, "title": "Recent", "status": "resolved"})
    conn = db.get_db()
    conn.execute("UPDATE incidents SET resolved_at='2000-01-01T00:00:00' WHERE id IN (?, ?)", (old1, old2))
    conn.commit()
    conn.close()

    # Initial (age-filtered) view only shows the recent one.
    initial = db.list_incidents(limit=8, max_age_days=30)
    assert [i["id"] for i in initial] == [recent]

    # "Load more" (as app.py's api_incidents_more() actually calls it: no
    # max_age_days, excluding what's already shown) reveals both older ones.
    more = db.list_incidents(limit=10, exclude_ids=[i["id"] for i in initial])
    assert {i["id"] for i in more} == {old1, old2}


def test_list_incidents_exclude_ids_reaches_items_hidden_in_an_id_space_gap(isolated_db):
    """Regression test for the subtler second version of the same 2026-08-10 bug:
    a still-open incident (never hidden, any age) can sit at a LOWER id than a
    newer incident that got resolved and aged out of the initial view - a gap in
    id-space between what's shown. Any position-based cursor (`id < oldest_shown`)
    skips straight over whatever is hidden inside that gap; excluding the shown
    ids instead cannot, because it never reasons about position at all."""
    sid = db.list_services()[0]["id"]
    old_open = db.create_incident({"service_id": sid, "title": "Old but still open", "status": "investigating"})
    hidden = db.create_incident({"service_id": sid, "title": "Newer but resolved+hidden", "status": "resolved"})
    recent = db.create_incident({"service_id": sid, "title": "Recent", "status": "investigating"})
    conn = db.get_db()
    conn.execute("UPDATE incidents SET resolved_at='2000-01-01T00:00:00' WHERE id=?", (hidden,))
    conn.commit()
    conn.close()

    initial = db.list_incidents(limit=8, max_age_days=30)
    shown_ids = [i["id"] for i in initial]
    assert shown_ids == [recent, old_open]  # `hidden` sits between them in id-space
    assert hidden not in shown_ids

    more = db.list_incidents(limit=10, exclude_ids=shown_ids)
    assert [i["id"] for i in more] == [hidden]


def test_list_incidents_exclude_ids_never_returns_a_visible_item(isolated_db):
    """Regression test for the user-reported symptom that made "Load more" look
    completely broken: with nothing actually hidden, clicking it re-appended the
    entire visible list (an id cursor seeded from the newest shown item returned
    everything below it). Excluding shown ids must return nothing at all here."""
    sid = db.list_services()[0]["id"]
    for n in range(3):
        db.create_incident({"service_id": sid, "title": f"Visible {n}", "status": "resolved"})

    initial = db.list_incidents(limit=8)
    more = db.list_incidents(limit=10, exclude_ids=[i["id"] for i in initial])
    assert more == []


def test_list_ended_maintenance_windows_only_returns_ended(isolated_db):
    sid = db.list_services()[0]["id"]
    ended_id = db.create_maintenance_window({
        "service_id": sid, "title": "Past", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })
    db.create_maintenance_window({
        "service_id": sid, "title": "Upcoming", "starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00",
    })
    db.process_maintenance_windows()
    assert db.get_maintenance_window(ended_id)["ended"] == 1

    history = db.list_ended_maintenance_windows()
    assert [w["id"] for w in history] == [ended_id]
    # The still-upcoming window must never appear in history, and the
    # still-relevant public list must never include the ended one.
    assert ended_id not in {w["id"] for w in db.list_public_maintenance_windows()}


def test_list_ended_maintenance_windows_respects_max_age_days(isolated_db):
    sid = db.list_services()[0]["id"]
    mid = db.create_maintenance_window({
        "service_id": sid, "title": "Long ago", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })
    db.process_maintenance_windows()
    assert db.get_maintenance_window(mid)["ended"] == 1

    assert db.list_ended_maintenance_windows(max_age_days=30) == []
    assert len(db.list_ended_maintenance_windows()) == 1


def test_auto_incident_helpers(isolated_db):
    sid = db.list_services()[0]["id"]
    assert db.get_open_auto_incident_for_service(sid) is None

    iid = db.create_auto_incident(sid, "Service down", "investigating")
    open_incident = db.get_open_auto_incident_for_service(sid)
    assert open_incident is not None
    assert open_incident["id"] == iid
    assert open_incident["auto_created"] == 1

    db.update_incident(iid, {"title": "Service down", "status": "resolved"})
    assert db.get_open_auto_incident_for_service(sid) is None


def test_incident_multi_service_create_and_replace(isolated_db):
    services = db.list_services()
    s1, s2 = services[0]["id"], services[1]["id"]

    iid = db.create_incident({"title": "Storage outage", "status": "investigating"},
                              service_ids=[s1, s2])
    incident = db.get_incident(iid)
    assert {s["id"] for s in incident["services"]} == {s1, s2}
    assert incident["service_id"] == s1  # primary/first stays on the legacy column

    # Editing to drop down to just one service replaces the association entirely.
    db.update_incident(iid, {"title": "Storage outage", "status": "investigating"}, service_ids=[s2])
    incident = db.get_incident(iid)
    assert [s["id"] for s in incident["services"]] == [s2]

    # A status-only update (service_ids omitted) must leave services untouched -
    # this is the path admin_incident_add_update()/the auto-incident lifecycle use.
    db.update_incident(iid, {"title": "Storage outage", "status": "resolved"})
    incident = db.get_incident(iid)
    assert [s["id"] for s in incident["services"]] == [s2]
    assert incident["status"] == "resolved"


def test_incident_with_no_service_stays_general(isolated_db):
    iid = db.create_incident({"title": "General notice", "status": "investigating"})
    incident = db.get_incident(iid)
    assert incident["services"] == []
    assert incident["service_id"] is None


def test_maintenance_window_multi_service_applies_and_restores_independently(isolated_db):
    """Two services in one window each read 'maintenance' while it runs and their own
    stored status after it ends - nothing of theirs is overwritten in between."""
    services = db.list_services()
    s1, s2 = services[0]["id"], services[1]["id"]
    db.update_service(s1, {**db.get_service(s1), "status": "operational"})
    db.update_service(s2, {**db.get_service(s2), "status": "degraded"})

    mid = db.create_maintenance_window({
        "title": "Network switch upgrade", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    }, service_ids=[s1, s2])
    events = db.process_maintenance_windows()
    assert len(events) == 2
    assert db.get_service(s1)["status"] == "maintenance"
    assert db.get_service(s2)["status"] == "maintenance"

    window = db.get_maintenance_window(mid)
    assert {s["id"] for s in window["services"]} == {s1, s2}

    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET ends_at='2000-01-02T00:00' WHERE id=?", (mid,))
    conn.commit()
    conn.close()
    events = db.process_maintenance_windows()
    assert len(events) == 2
    assert db.get_service(s1)["status"] == "operational"  # each back to its own status
    assert db.get_service(s2)["status"] == "degraded"


def _end_window(mid):
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET ends_at='2000-01-02T00:00' WHERE id=?", (mid,))
    conn.commit()
    conn.close()


def test_overlapping_maintenance_windows_dont_leave_the_service_stuck(isolated_db):
    """The 2.1.1 overlap bug (docs/HISTORY.md -> "Maintenance that still opened an
    incident"): a second window started while the first was running snapshotted the
    first one's 'maintenance'/manual_override=1, and put that back when it ended
    last - the service stayed in maintenance for good. Maintenance is derived from
    the windows now, so it holds while either runs and is gone once both have ended,
    whichever order they end in."""
    sid = db.list_services()[0]["id"]
    db.update_service(sid, {"name": "Bazarr", "url": "", "status": "operational"})
    first = db.create_maintenance_window({"service_id": sid, "title": "A",
                                          "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00"})
    db.process_maintenance_windows()
    second = db.create_maintenance_window({"service_id": sid, "title": "B",
                                           "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00"})
    db.process_maintenance_windows()
    assert db.get_service(sid)["status"] == "maintenance"

    _end_window(first)
    db.process_maintenance_windows()
    assert db.get_service(sid)["status"] == "maintenance"  # B still covers it
    assert db.services_in_maintenance() == {sid}

    _end_window(second)
    db.process_maintenance_windows()
    service = db.get_service(sid)
    assert service["status"] == "operational"
    assert service["in_maintenance"] is False
    assert service["manual_override"] == 0
    assert db.services_in_maintenance() == set()


def test_a_window_never_writes_to_the_service_row(isolated_db):
    """status/manual_override stay exactly as the check (or the admin) left them for
    the whole window; only the rows list_services() hands out read 'maintenance'."""
    sid = db.list_services()[0]["id"]
    db.update_service(sid, {"name": "Bazarr", "url": "", "status": "down"})
    mid = db.create_maintenance_window({"service_id": sid, "title": "A",
                                        "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00"})
    db.process_maintenance_windows()
    conn = db.get_db()
    stored = conn.execute("SELECT status, manual_override FROM services WHERE id=?", (sid,)).fetchone()
    conn.close()
    assert tuple(stored) == ("down", 0)
    service = db.get_service(sid)
    assert (service["status"], service["checked_status"], service["in_maintenance"]) == \
        ("maintenance", "down", True)
    assert next(s for s in db.list_services() if s["id"] == sid)["status"] == "maintenance"
    _end_window(mid)
    db.process_maintenance_windows()
    assert db.get_service(sid)["status"] == "down"


def test_check_results_during_a_window_count_as_maintenance_in_the_history(isolated_db):
    """The service row gets the real result (the admin sees it); the history row says
    'maintenance', so the window's checks are left out of the uptime figure."""
    sid = db.list_services()[0]["id"]
    db.record_check_result(sid, "operational", 10)
    db.record_check_result(sid, "down", None, in_maintenance=True)
    db.record_check_result(sid, "down", None, in_maintenance=True)
    assert db.get_service(sid)["checked_status"] == "down"
    assert db.get_uptime_percentage(sid) == 100.0
    conn = db.get_db()
    statuses = [r[0] for r in conn.execute(
        "SELECT status FROM status_history WHERE service_id=? ORDER BY id", (sid,))]
    conn.close()
    assert statuses == ["operational", "maintenance", "maintenance"]


def test_maintenance_window_delete_while_active_restores_all_services(isolated_db):
    services = db.list_services()
    s1, s2 = services[0]["id"], services[1]["id"]
    mid = db.create_maintenance_window({
        "title": "Upgrade", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    }, service_ids=[s1, s2])
    db.process_maintenance_windows()
    assert db.get_service(s1)["status"] == "maintenance"
    assert db.get_service(s2)["status"] == "maintenance"

    db.delete_maintenance_window(mid)
    assert db.get_service(s1)["status"] == "operational"
    assert db.get_service(s2)["status"] == "operational"


def test_maintenance_window_edit_updates_fields_and_services(isolated_db):
    services = db.list_services()
    s1, s2 = services[0]["id"], services[1]["id"]
    mid = db.create_maintenance_window({
        "title": "Upgrade", "starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00",
    }, service_ids=[s1])

    db.update_maintenance_window(mid, {
        "title": "Upgrade (rescheduled)", "starts_at": "2099-02-01T00:00", "ends_at": "2099-02-02T00:00",
    }, service_ids=[s1, s2])
    window = db.get_maintenance_window(mid)
    assert window["title"] == "Upgrade (rescheduled)"
    assert {s["id"] for s in window["services"]} == {s1, s2}

    # service_ids omitted (the "already applied" path in app.py) must leave services alone.
    db.update_maintenance_window(mid, {
        "title": "Upgrade (rescheduled again)", "starts_at": "2099-02-01T00:00", "ends_at": "2099-02-03T00:00",
    })
    window = db.get_maintenance_window(mid)
    assert window["title"] == "Upgrade (rescheduled again)"
    assert {s["id"] for s in window["services"]} == {s1, s2}


def test_backfill_seeds_join_tables_for_pre_existing_single_service_rows(isolated_db):
    """Regression test for the multi-service migration: a maintenance_windows/incidents
    row written before incident_services/maintenance_window_services existed (or by
    code that still only knows the single legacy service_id column) must still read
    back correctly through the new join-table-based helpers after init_db() runs
    again - simulated here by inserting directly via raw SQL, bypassing the ORM-less
    helper functions entirely, then re-running init_db()."""
    sid = db.list_services()[0]["id"]
    conn = db.get_db()
    conn.execute("""
        INSERT INTO incidents (service_id, title, description, status, started_at)
        VALUES (?, 'Legacy incident', '', 'investigating', ?)
    """, (sid, db.now_iso()))
    conn.execute("""
        INSERT INTO maintenance_windows (service_id, title, starts_at, ends_at, created_at)
        VALUES (?, 'Legacy window', '2099-01-01T00:00', '2099-01-02T00:00', ?)
    """, (sid, db.now_iso()))
    conn.commit()
    conn.close()

    db.init_db()  # re-run: must backfill the join tables without raising or duplicating

    incident = db.list_incidents()[0]
    assert incident["service_names"] == db.get_service(sid)["name"]
    window = db.list_maintenance_windows()[0]
    assert window["service_names"] == db.get_service(sid)["name"]

    db.init_db()  # idempotent - running it again must not duplicate the backfilled rows
    assert len(db.get_incident(incident["id"])["services"]) == 1
    assert len(db.get_maintenance_window(window["id"])["services"]) == 1


def test_uptime_percentage(isolated_db):
    sid = db.list_services()[0]["id"]
    assert db.get_uptime_percentage(sid) is None  # no history yet

    db.record_status_history(sid, "operational", 50)
    db.record_status_history(sid, "operational", 45)
    db.record_status_history(sid, "down", None)
    db.record_status_history(sid, "maintenance", None)  # excluded from the ratio

    assert db.get_uptime_percentage(sid) == 66.7  # 2 up out of 3 non-maintenance checks


def test_settings_get_set(isolated_db):
    assert db.get_setting("site_name", "Server") == "Server"
    db.set_setting("site_name", "HomeLab")
    assert db.get_setting("site_name", "Server") == "HomeLab"


def test_low_disk_alert_state_persists(isolated_db):
    assert db.get_low_disk_alert_state("/") is False
    db.set_low_disk_alert_state("/", True)
    assert db.get_low_disk_alert_state("/") is True
    db.set_low_disk_alert_state("/", False)
    assert db.get_low_disk_alert_state("/") is False


def test_integrations_crud(isolated_db):
    db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr:8989/",
                            "api_key": "abc", "enabled": 1})
    integ = db.list_integrations()[0]
    assert integ["base_url"] == "http://sonarr:8989"  # trailing slash stripped

    db.update_integration(integ["id"], {"name": "Sonarr2", "kind": "arr", "base_url": "http://sonarr:8989",
                                         "api_key": "", "enabled": 1})
    updated = db.get_integration(integ["id"])
    assert updated["name"] == "Sonarr2"
    assert updated["api_key"] == "abc"  # blank api_key on edit keeps the old one

    db.delete_integration(integ["id"])
    assert db.get_integration(integ["id"]) is None


def test_create_service_returns_new_id(isolated_db):
    new_id = db.create_service({"name": "Test", "url": ""})
    assert isinstance(new_id, int)
    assert db.get_service(new_id)["name"] == "Test"


def test_service_run_target_defaults_empty_and_round_trips(isolated_db):
    sid = db.create_service({"name": "Jellyfin", "url": ""})
    assert db.get_service(sid)["run_target"] == ""

    db.update_service(sid, {"name": "Jellyfin", "url": "", "run_target": "vm:VM-Media02"})
    assert db.get_service(sid)["run_target"] == "vm:VM-Media02"

    db.update_service(sid, {"name": "Jellyfin", "url": "", "run_target": "host"})
    assert db.get_service(sid)["run_target"] == "host"


def test_service_dependencies_round_trip_and_replace(isolated_db):
    seerr = db.create_service({"name": "Seerr", "url": ""})
    radarr = db.create_service({"name": "Radarr", "url": ""})
    sonarr = db.create_service({"name": "Sonarr", "url": ""})
    assert db.get_service_dependencies(seerr) == []

    db.set_service_dependencies(seerr, [radarr, sonarr])
    assert sorted(db.get_service_dependencies(seerr)) == sorted([radarr, sonarr])

    # Replaces the full set rather than appending.
    db.set_service_dependencies(seerr, [radarr])
    assert db.get_service_dependencies(seerr) == [radarr]


def test_service_dependencies_filters_out_self_dependency(isolated_db):
    seerr = db.create_service({"name": "Seerr", "url": ""})
    db.set_service_dependencies(seerr, [seerr])
    assert db.get_service_dependencies(seerr) == []


def test_service_dependencies_cascade_delete_either_side(isolated_db):
    seerr = db.create_service({"name": "Seerr", "url": ""})
    radarr = db.create_service({"name": "Radarr", "url": ""})
    db.set_service_dependencies(seerr, [radarr])

    db.delete_service(radarr)
    assert db.get_service_dependencies(seerr) == []

    sonarr = db.create_service({"name": "Sonarr", "url": ""})
    db.set_service_dependencies(seerr, [sonarr])
    db.delete_service(seerr)
    conn = db.get_db()
    remaining = conn.execute("SELECT * FROM service_dependencies").fetchall()
    conn.close()
    assert remaining == []


def test_integration_service_linking(isolated_db):
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr:8989"})

    # Not linked / not opted into public display -> shouldn't show up
    iid = db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr:8989",
                                  "api_key": "x", "enabled": 1, "service_id": sid, "show_on_public": 0})
    assert db.list_integrations_for_service(sid) == []

    db.update_integration(iid, {"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr:8989",
                                 "api_key": "", "enabled": 1, "service_id": sid, "show_on_public": 1})
    linked = db.list_integrations_for_service(sid)
    assert len(linked) == 1
    assert linked[0]["id"] == iid

    # Disabling it should hide it again even though show_on_public is still set
    db.update_integration(iid, {"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr:8989",
                                 "api_key": "", "enabled": 0, "service_id": sid, "show_on_public": 1})
    assert db.list_integrations_for_service(sid) == []


def test_maintenance_window_starts_and_ends(isolated_db):
    sid = db.list_services()[0]["id"]
    db.update_service(sid, {"name": "Jellyfin", "url": "http://server:8096", "status": "operational"})

    mid = db.create_maintenance_window({
        "service_id": sid, "title": "Upgrade", "description": "Disk swap",
        "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    })
    events = db.process_maintenance_windows()
    assert len(events) == 1
    assert events[0]["event"] == "maintenance_started"
    assert db.get_service(sid)["status"] == "maintenance"
    assert db.get_service(sid)["manual_override"] == 0  # a window no longer forces it
    window = db.get_maintenance_window(mid)
    assert window["applied"] == 1

    # Not due to end yet - re-running shouldn't change anything.
    db.process_maintenance_windows()
    assert db.get_service(sid)["status"] == "maintenance"

    # Force it into the past and confirm it restores the pre-maintenance state.
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET ends_at='2000-01-02T00:00' WHERE id=?", (mid,))
    conn.commit()
    conn.close()
    events = db.process_maintenance_windows()
    assert events[0]["event"] == "maintenance_ended"
    assert db.get_service(sid)["status"] == "operational"
    assert db.get_service(sid)["manual_override"] == 0
    assert db.get_maintenance_window(mid)["ended"] == 1


def test_maintenance_window_delete_while_active_restores_service(isolated_db):
    sid = db.list_services()[0]["id"]
    mid = db.create_maintenance_window({
        "service_id": sid, "title": "Upgrade", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    })
    db.process_maintenance_windows()
    assert db.get_service(sid)["status"] == "maintenance"

    db.delete_maintenance_window(mid)
    assert db.get_service(sid)["status"] == "operational"
    assert db.get_service(sid)["manual_override"] == 0


def test_maintenance_window_not_yet_due_is_left_alone(isolated_db):
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Future", "starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00",
    })
    assert db.process_maintenance_windows() == []
    assert db.get_service(sid)["status"] == "operational"


def test_count_open_reports_by_service_excludes_resolved_and_general(isolated_db):
    services = db.list_services()
    sid, other_sid = services[0]["id"], services[1]["id"]
    db.create_problem_report("Open 1", "", sid)
    db.create_problem_report("Open 2", "", sid)
    reviewed = db.create_problem_report("Reviewed but still open", "", sid)
    db.update_problem_report_status(reviewed, "reviewed")
    resolved = db.create_problem_report("Resolved", "", sid)
    db.update_problem_report_status(resolved, "resolved")
    db.create_problem_report("General, no service", "", None)
    db.create_problem_report("For a different service", "", other_sid)

    counts = db.count_open_reports_by_service()
    assert counts[sid] == 3  # "new" + "new" + "reviewed", not the resolved one
    assert counts[other_sid] == 1
    assert len(counts) == 2  # no entry for the general (service_id=None) report


# ---------------------------------------------------------------------------
# Uptime aggregation, indexes and history retention
# ---------------------------------------------------------------------------
def test_grouped_uptime_matches_the_per_service_version(isolated_db):
    """The grouped query replaced N per-service queries on the public page's hot
    path - it has to answer identically, not just faster."""
    a = db.create_service({"name": "A", "url": "", "check_url": "", "description": ""})
    b = db.create_service({"name": "B", "url": "", "check_url": "", "description": ""})
    c = db.create_service({"name": "C", "url": "", "check_url": "", "description": ""})
    for status in ("operational", "operational", "down", "slow"):
        db.record_status_history(a, status, 10)
    for status in ("down", "down"):
        db.record_status_history(b, status, None)
    # c has no history at all.

    grouped = db.get_uptime_percentages()
    assert grouped == {a: 75.0, b: 0.0}
    assert grouped.get(a) == db.get_uptime_percentage(a)
    assert grouped.get(b) == db.get_uptime_percentage(b)
    assert grouped.get(c) is None and db.get_uptime_percentage(c) is None


def test_uptime_excludes_maintenance_checks_in_both_forms(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    db.record_status_history(sid, "operational", 10)
    db.record_status_history(sid, "maintenance", None)
    db.record_status_history(sid, "down", None)
    # 2 counted checks, 1 down -> 50%, with the maintenance row ignored entirely.
    assert db.get_uptime_percentage(sid) == 50.0
    assert db.get_uptime_percentages()[sid] == 50.0


def test_prune_status_history_drops_only_rows_past_the_cutoff(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    conn = db.get_db()
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    conn.executemany(
        "INSERT INTO status_history (service_id, status, response_ms, checked_at) VALUES (?,?,?,?)",
        [(sid, "operational", 5, old), (sid, "operational", 5, recent)])
    conn.commit()
    conn.close()

    assert db.prune_status_history(30) == 1
    conn = db.get_db()
    remaining = conn.execute("SELECT checked_at FROM status_history").fetchall()
    conn.close()
    assert [r["checked_at"] for r in remaining] == [recent]

    # A missing/zero retention must never be read as "delete everything".
    assert db.prune_status_history(0) == 0
    assert db.prune_status_history(None) == 0


def _uptime_from_history(days=30):
    """The per-check query get_uptime_percentages() ran before status_daily existed."""
    conn = db.get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = conn.execute("""
        SELECT service_id, COUNT(*) AS total,
               SUM(CASE WHEN status = 'down' THEN 1 ELSE 0 END) AS down_count
        FROM status_history WHERE checked_at >= ? AND status != 'maintenance'
        GROUP BY service_id
    """, (cutoff,)).fetchall()
    conn.close()
    return {r["service_id"]: round((r["total"] - r["down_count"]) / r["total"] * 100, 1)
            for r in rows if r["total"]}


def test_uptime_from_daily_rows_matches_the_old_per_check_query(isolated_db):
    """Same figures as counting status_history over 30 days, for history spread over
    the window and beyond it. The only possible difference is the partial 31st day
    back, which the old query half-counted - no check is placed there."""
    import random
    rng = random.Random(1234)
    services = [db.create_service({"name": f"S{i}", "url": "", "check_url": "", "description": ""})
                for i in range(5)]
    now = datetime.now(timezone.utc)
    window_start = datetime.combine(now.date() - timedelta(days=29), datetime.min.time(),
                                    tzinfo=timezone.utc)
    span = (now - window_start).total_seconds()
    rows = []
    for i, sid in enumerate(services):
        weights = {"operational": 80, "down": 3 + 7 * i, "slow": 5, "degraded": 3, "maintenance": 4}
        for _ in range(400):
            status = rng.choices(list(weights), list(weights.values()))[0]
            when = window_start + timedelta(seconds=rng.uniform(1, span - 1))
            rows.append((sid, status, rng.choice([None, rng.randint(5, 900)]), when.isoformat()))
        for _ in range(50):  # long before the window: excluded by both
            when = now - timedelta(days=rng.uniform(32, 120))
            rows.append((sid, rng.choice(["operational", "down"]), 10, when.isoformat()))
    # Only maintenance in the window: no data, in both.
    only_maintenance = db.create_service({"name": "M", "url": "", "check_url": "", "description": ""})
    rows.append((only_maintenance, "maintenance", None, now.isoformat()))
    _insert_history(rows)
    _rerun_backfill()

    expected = _uptime_from_history()
    assert len(expected) == 5
    assert db.get_uptime_percentages() == expected
    for sid in services + [only_maintenance]:
        assert db.get_uptime_percentage(sid) == expected.get(sid)


def test_uptime_survives_the_detail_being_pruned(isolated_db):
    """The point of the aggregates: the uptime no longer needs 30 days of status_history."""
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    db.record_status_history(sid, "operational", 10)
    db.record_status_history(sid, "down", None)
    conn = db.get_db()
    conn.execute("DELETE FROM status_history")
    conn.commit()
    conn.close()
    assert db.get_uptime_percentages() == {sid: 50.0}
    assert db.get_uptime_percentage(sid) == 50.0


def test_uptime_window_is_whole_utc_days_ending_today(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    today = datetime.now(timezone.utc).date()
    conn = db.get_db()
    conn.executemany(
        "INSERT INTO status_daily (service_id, day, checks, down_checks) VALUES (?, ?, ?, ?)",
        [(sid, (today - timedelta(days=29)).isoformat(), 4, 1),   # first day in
         (sid, (today - timedelta(days=30)).isoformat(), 4, 4)])  # one day out
    conn.commit()
    conn.close()
    assert db.get_uptime_percentage(sid) == 75.0
    assert db.get_uptime_percentage(sid, days=31) == 37.5


def test_the_open_auto_incident_lookup_uses_its_index(isolated_db):
    """Runs every health-check cycle for every down service, against a table nothing
    ever prunes - it has to stay an index search, not a scan."""
    conn = db.get_db()
    plan = conn.execute("""
        EXPLAIN QUERY PLAN
        SELECT * FROM incidents WHERE service_id=? AND auto_created=1 AND status != 'resolved'
        ORDER BY started_at DESC LIMIT 1
    """, (1,)).fetchall()
    conn.close()
    assert any("USING INDEX idx_incidents_service_auto" in row[3] for row in plan), plan


def test_the_incidents_index_reaches_an_existing_database(isolated_db):
    """Declared in init_db()'s index list, not in CREATE TABLE, so an existing
    portal.db gets it on the next start."""
    conn = db.get_db()
    conn.execute("DROP INDEX idx_incidents_service_auto")
    conn.commit()
    conn.close()
    db.init_db()
    conn = db.get_db()
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
    assert "idx_incidents_service_auto" in names


def test_indexes_are_created_on_a_database_that_predates_them(isolated_db):
    """init_db() must be able to add an index to an existing database - the same
    problem _ensure_column() solves for columns. CREATE INDEX IF NOT EXISTS does
    apply to an existing table, unlike CREATE TABLE IF NOT EXISTS."""
    conn = db.get_db()
    conn.execute("DROP INDEX idx_status_history_checked")
    conn.commit()
    conn.close()

    db.init_db()

    conn = db.get_db()
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    conn.close()
    assert "idx_status_history_checked" in names


def test_a_retired_index_is_dropped_from_an_existing_database(isolated_db, caplog):
    """Audit #P2: idx_status_history_service_checked was the biggest object in the file
    and nothing read it once uptime moved to status_daily. An existing database loses it
    (and is compacted once); a fresh one never gets it."""
    conn = db.get_db()
    conn.execute("CREATE INDEX idx_status_history_service_checked "
                 "ON status_history (service_id, checked_at, status)")
    conn.commit()
    conn.close()

    with caplog.at_level("INFO"):
        db.init_db()
    conn = db.get_db()
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    conn.close()
    assert "idx_status_history_service_checked" not in names
    assert "compacted" in caplog.text

    caplog.clear()
    with caplog.at_level("INFO"):
        db.init_db()  # nothing left to drop: no second VACUUM
    assert "compacted" not in caplog.text


def test_the_start_up_status_daily_top_up_reads_by_date_not_the_whole_table(isolated_db):
    """With the per-service index gone, the substr() test alone would scan every row on
    every start; the extra checked_at bound lets it use idx_status_history_checked."""
    conn = db.get_db()
    plan = " ".join(str(r[3]) for r in conn.execute(
        "EXPLAIN QUERY PLAN " + db._STATUS_DAILY_FROM_HISTORY_SQL,
        ("2026-11-27", "2026-11-28")).fetchall())
    conn.close()
    assert "idx_status_history_checked" in plan


def test_the_top_up_still_fills_the_days_after_the_newest_daily_row(isolated_db):
    """The day-after bound must not lose the first missing day."""
    sid = db.create_service({"name": "S", "url": ""})
    conn = db.get_db()
    conn.execute("INSERT INTO status_daily (service_id, day, checks, down_checks, "
                 "maintenance_checks, avg_response_ms, response_samples) "
                 "VALUES (?, '2026-11-20', 5, 0, 0, NULL, 0)", (sid,))
    for ts in ("2026-11-20T23:59:59+00:00", "2026-11-21T00:00:00+00:00",
               "2026-11-21T12:00:00+00:00", "2026-11-22T08:00:00+00:00"):
        conn.execute("INSERT INTO status_history (service_id, status, response_ms, checked_at) "
                     "VALUES (?, 'operational', 10, ?)", (sid, ts))
    conn.commit()
    db._backfill_status_daily(conn)
    rows = dict(conn.execute("SELECT day, checks FROM status_daily WHERE service_id=?",
                             (sid,)).fetchall())
    conn.close()
    assert rows == {"2026-11-20": 5, "2026-11-21": 2, "2026-11-22": 1}


def test_public_integrations_by_service_matches_the_per_service_filter(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    other = db.create_service({"name": "O", "url": "", "check_url": "", "description": ""})
    shown = db.create_integration({"name": "shown", "kind": "jellyfin", "base_url": "http://x",
                                    "api_key": "k", "enabled": 1, "service_id": sid,
                                    "show_on_public": 1, "auto_incident": 0})
    db.create_integration({"name": "hidden", "kind": "jellyfin", "base_url": "http://x",
                            "api_key": "k", "enabled": 1, "service_id": sid,
                            "show_on_public": 0, "auto_incident": 0})
    db.create_integration({"name": "disabled", "kind": "jellyfin", "base_url": "http://x",
                            "api_key": "k", "enabled": 0, "service_id": other,
                            "show_on_public": 1, "auto_incident": 0})

    grouped = db.list_public_integrations_by_service()
    assert [i["id"] for i in grouped[sid]] == [shown]
    assert other not in grouped
    assert grouped[sid] == db.list_integrations_for_service(sid)


# ---------------------------------------------------------------------------
# Scheduled task rows
# ---------------------------------------------------------------------------
def test_ensure_task_row_is_idempotent_and_never_overwrites(isolated_db):
    db.ensure_task_row("t", {"enabled": 1, "schedule_kind": "interval",
                              "interval_minutes": 60, "daily_at": "03:00"})
    db.update_task_schedule("t", False, "daily", 15, "07:45")
    # A restart re-registers the task, calling ensure_task_row again with the
    # registry defaults - the admin's saved settings must survive that.
    db.ensure_task_row("t", {"enabled": 1, "schedule_kind": "interval",
                              "interval_minutes": 60, "daily_at": "03:00"})
    row = db.get_task_row("t")
    assert (row["enabled"], row["schedule_kind"], row["interval_minutes"], row["daily_at"]) \
        == (0, "daily", 15, "07:45")


def test_update_task_schedule_rejects_an_unknown_kind(isolated_db):
    db.ensure_task_row("t", {})
    db.update_task_schedule("t", True, "cron", 60, "03:00")
    assert db.get_task_row("t")["schedule_kind"] == "interval"


def test_update_task_schedule_clamps_the_interval_to_at_least_one_minute(isolated_db):
    db.ensure_task_row("t", {})
    db.update_task_schedule("t", True, "interval", 0, "03:00")
    assert db.get_task_row("t")["interval_minutes"] == 1


def test_record_task_run_leaves_the_schedule_alone(isolated_db):
    db.ensure_task_row("t", {})
    db.update_task_schedule("t", True, "daily", 30, "05:00")
    db.record_task_run("t", "failed", "went wrong", 12, "manual")
    row = db.get_task_row("t")
    assert (row["last_status"], row["last_message"], row["last_duration_ms"], row["last_trigger"]) \
        == ("failed", "went wrong", 12, "manual")
    assert (row["schedule_kind"], row["interval_minutes"], row["daily_at"]) == ("daily", 30, "05:00")


# ---------------------------------------------------------------------------
# The cached Jellyfin user list
# ---------------------------------------------------------------------------
def _jf_user(uid, name, admin=False, disabled=False):
    return {"id": uid, "name": name, "is_administrator": admin, "is_disabled": disabled}


def test_replace_jellyfin_users_stores_and_looks_up_case_insensitively(isolated_db):
    db.replace_jellyfin_users([_jf_user("abc", "Adam"), _jf_user("def", "Someone", admin=True)])
    assert db.count_jellyfin_users() == 2
    assert db.get_jellyfin_user_by_name("adam")["id"] == "abc"
    assert db.get_jellyfin_user_by_name("  ADAM  ")["id"] == "abc"
    assert db.get_jellyfin_user("def")["is_administrator"] == 1


def test_replace_jellyfin_users_is_a_full_replace(isolated_db):
    db.replace_jellyfin_users([_jf_user("a", "A"), _jf_user("b", "B")])
    db.replace_jellyfin_users([_jf_user("a", "A")])
    assert [u["id"] for u in db.list_jellyfin_users()] == ["a"]
    assert db.get_jellyfin_user_by_name("B") is None


def test_first_seen_at_is_preserved_across_syncs(isolated_db):
    """It has to keep meaning "when this portal first saw this account" rather than
    quietly becoming "when the last sync ran"."""
    db.replace_jellyfin_users([_jf_user("a", "A")])
    first_seen = db.get_jellyfin_user("a")["first_seen_at"]
    db.replace_jellyfin_users([_jf_user("a", "A renamed")])
    row = db.get_jellyfin_user("a")
    assert row["first_seen_at"] == first_seen
    assert row["name"] == "A renamed"
    assert row["last_synced_at"] >= first_seen


def test_a_rename_is_tracked_by_id_not_by_name(isolated_db):
    """Jellyfin's user GUID is stable across a rename; the username is not - which
    is exactly why the cache is keyed by id."""
    db.replace_jellyfin_users([_jf_user("a", "OldName")])
    db.replace_jellyfin_users([_jf_user("a", "NewName")])
    assert db.count_jellyfin_users() == 1
    assert db.get_jellyfin_user_by_name("oldname") is None
    assert db.get_jellyfin_user_by_name("newname")["id"] == "a"


def test_synced_at_distinguishes_never_synced_from_synced_and_empty(isolated_db):
    """An empty cache must never be readable as "this user does not exist"."""
    assert db.jellyfin_users_synced_at() is None
    db.replace_jellyfin_users([_jf_user("a", "A")])
    assert db.jellyfin_users_synced_at() is not None


def test_problem_reports_record_their_reporter(isolated_db):
    rid = db.create_problem_report("broken", "", None, reporter_user="adam")
    assert db.get_problem_report(rid)["reporter_user"] == "adam"
    anon = db.create_problem_report("also broken")
    assert db.get_problem_report(anon)["reporter_user"] == ""


# ---------------------------------------------------------------------------
# Report replies and per-user report history
# ---------------------------------------------------------------------------
def test_reports_are_scoped_to_their_own_reporter(isolated_db):
    """The one that must never regress: a signed-in user sees their reports and
    nobody else's."""
    db.create_problem_report("mine", "", None, reporter_user="adam", reporter_user_id="u1")
    db.create_problem_report("theirs", "", None, reporter_user="sam", reporter_user_id="u2")
    mine = db.list_reports_for_user("u1")
    assert [r["message"] for r in mine] == ["mine"]


def test_a_blank_user_id_matches_nothing(isolated_db):
    """Every anonymous report has reporter_user_id = '', so a caller passing an empty
    id must get nothing rather than the whole anonymous pile."""
    db.create_problem_report("anonymous one")
    db.create_problem_report("anonymous two")
    assert db.list_reports_for_user("") == []
    assert db.list_reports_for_user(None) == []
    assert db.count_unseen_replies("") == 0
    assert db.mark_replies_seen("") == 0


def test_a_message_is_stored_trimmed_and_starts_unseen(isolated_db):
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    db.add_report_message(rid, "admin", "  Looking into it now.  ")
    messages = db.list_report_messages(rid)
    assert [(m["author"], m["body"], m["seen"]) for m in messages] \
        == [("admin", "Looking into it now.", 0)]
    assert db.count_unseen_replies("u1") == 1


def test_an_empty_message_is_ignored(isolated_db):
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    assert db.add_report_message(rid, "admin", "   ") is None
    assert db.add_report_message(rid, "admin", "") is None
    assert db.list_report_messages(rid) == []


def test_an_unknown_author_is_refused(isolated_db):
    """`author` decides who a message is addressed to and who it counts as unread
    for - a third value would be counted by nobody and shown to nobody."""
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    assert db.add_report_message(rid, "somebody-else", "hello") is None
    assert db.list_report_messages(rid) == []


def test_a_thread_keeps_both_sides_in_order(isolated_db):
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    db.add_report_message(rid, "admin", "Can you still reproduce it?")
    db.add_report_message(rid, "user", "Yes, just now.")
    db.add_report_message(rid, "admin", "Thanks, looking again.")
    assert [m["author"] for m in db.list_report_messages(rid)] == ["admin", "user", "admin"]


def test_marking_the_admins_messages_seen_clears_the_users_count(isolated_db):
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    db.add_report_message(rid, "admin", "Fixed.")
    assert db.mark_replies_seen("u1") == 1
    assert db.count_unseen_replies("u1") == 0
    # Nothing left to mark, so a second visit writes nothing at all.
    assert db.mark_replies_seen("u1") == 0


def test_a_users_own_messages_never_count_as_unread_for_themselves(isolated_db):
    """Every message has exactly one intended reader - your own reply is not news
    to you."""
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    db.add_report_message(rid, "user", "Still broken.")
    assert db.count_unseen_replies("u1") == 0
    assert db.count_unseen_user_messages() == 1


def test_the_admin_count_covers_every_reporter(isolated_db):
    """It backs the admin nav badge, which isn't scoped to any one user."""
    a = db.create_problem_report("a", "", None, reporter_user="adam", reporter_user_id="u1")
    b = db.create_problem_report("b", "", None, reporter_user="sam", reporter_user_id="u2")
    db.add_report_message(a, "user", "one")
    db.add_report_message(b, "user", "two")
    db.add_report_message(a, "admin", "not counted here")
    assert db.count_unseen_user_messages() == 2
    db.mark_report_messages_seen([a, b], "user")
    assert db.count_unseen_user_messages() == 0


def test_marking_seen_only_touches_the_named_author(isolated_db):
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    db.add_report_message(rid, "admin", "from the admin")
    db.add_report_message(rid, "user", "from the user")
    db.mark_report_messages_seen([rid], "user")
    seen = {m["author"]: m["seen"] for m in db.list_report_messages(rid)}
    assert seen == {"admin": 0, "user": 1}


def test_attach_report_messages_groups_by_report(isolated_db):
    a = db.create_problem_report("a", "", None, reporter_user="adam", reporter_user_id="u1")
    b = db.create_problem_report("b", "", None, reporter_user="adam", reporter_user_id="u1")
    db.add_report_message(a, "admin", "about a")
    reports = db.attach_report_messages(db.list_reports_for_user("u1"))
    by_id = {r["id"]: r for r in reports}
    assert [m["body"] for m in by_id[a]["messages"]] == ["about a"]
    assert by_id[b]["messages"] == []


def test_attach_report_messages_handles_an_empty_list(isolated_db):
    """An IN () with no placeholders is a syntax error, so the empty case has to
    short-circuit rather than build a query."""
    assert db.attach_report_messages([]) == []


def test_deleting_a_report_removes_its_messages(isolated_db):
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    db.add_report_message(rid, "admin", "hello")
    db.delete_problem_report(rid)
    assert db.list_report_messages(rid) == []


def test_replies_written_before_threads_existed_are_backfilled(isolated_db):
    """A 1.7.0-rc.2/rc.3 install has its replies in the old single admin_reply column;
    updating must not make somebody's existing conversation vanish."""
    rid = db.create_problem_report("broken", "", None, reporter_user="adam", reporter_user_id="u1")
    conn = db.get_db()
    conn.execute("UPDATE problem_reports SET admin_reply=?, replied_at=?, reply_seen=1 WHERE id=?",
                  ("A reply from before the update", "2026-08-20T10:00:00+00:00", rid))
    conn.commit()
    conn.close()
    conn = db.get_db()
    conn.execute("DELETE FROM report_messages")
    conn.commit()
    conn.close()

    db.init_db()
    messages = db.list_report_messages(rid)
    assert [(m["author"], m["body"], m["seen"]) for m in messages] \
        == [("admin", "A reply from before the update", 1)]

    # Idempotent: running init_db() again must not duplicate it.
    db.init_db()
    assert len(db.list_report_messages(rid)) == 1


def test_a_linked_incident_is_reported_with_its_current_status(isolated_db):
    rid = db.create_problem_report("down", "", None, reporter_user="adam", reporter_user_id="u1")
    iid = db.create_incident({"title": "Jellyfin unreachable", "description": "",
                               "status": "investigating"})
    db.set_problem_report_incident(rid, iid)
    report = db.list_reports_for_user("u1")[0]
    assert report["incident_title"] == "Jellyfin unreachable"
    assert report["incident_status"] == "investigating"

    db.update_incident(iid, {"title": "Jellyfin unreachable", "description": "",
                              "status": "resolved", "service_id": None})
    assert db.list_reports_for_user("u1")[0]["incident_status"] == "resolved"


def test_a_deleted_incident_leaves_the_report_listable(isolated_db):
    """There's no FK to null the column out, so the LEFT JOIN has to cope."""
    rid = db.create_problem_report("down", "", None, reporter_user="adam", reporter_user_id="u1")
    iid = db.create_incident({"title": "Gone", "description": "", "status": "investigating"})
    db.set_problem_report_incident(rid, iid)
    db.delete_incident(iid)
    report = db.list_reports_for_user("u1")[0]
    assert report["incident_id"] == iid
    assert report["incident_title"] is None


def test_reports_follow_a_rename_because_they_key_off_the_user_id(isolated_db):
    """reporter_user is for display and freezes at submission time; reporter_user_id
    is what "my reports" looks up by."""
    db.create_problem_report("old", "", None, reporter_user="adam", reporter_user_id="u1")
    db.create_problem_report("new", "", None, reporter_user="adam-renamed", reporter_user_id="u1")
    assert len(db.list_reports_for_user("u1")) == 2


# ---------------------------------------------------------------------------
# User preferences
# ---------------------------------------------------------------------------
def test_preferences_default_without_a_stored_row(isolated_db):
    """Compared against DEFAULT_USER_PREFERENCES rather than a literal, so adding a
    preference doesn't fail this for the wrong reason - what's asserted is "a user who
    has never saved anything gets the declared defaults"."""
    assert db.get_user_preferences("u1") == db.DEFAULT_USER_PREFERENCES
    assert db.get_user_preferences("") == db.DEFAULT_USER_PREFERENCES


def test_every_writable_preference_has_a_declared_default(isolated_db):
    """A field set_user_preferences() can write but DEFAULT_USER_PREFERENCES doesn't
    list comes back as None from get_user_preferences(), is then coerced to 0/"" when
    some *other* field is saved, and silently switches an on-by-default preference off.
    That happened while this feature was being written."""
    missing = set(db._USER_PREFERENCE_FIELDS) - set(db.DEFAULT_USER_PREFERENCES)
    assert not missing, f"Missing from DEFAULT_USER_PREFERENCES: {sorted(missing)}"


# ---------------------------------------------------------------------------
# Admin-configured notification defaults and overrides
# ---------------------------------------------------------------------------
def test_notification_defaults_fall_back_to_the_hardcoded_ones(isolated_db):
    """No admin defaults set anywhere - notification_defaults() must be a pure
    pass-through to DEFAULT_USER_PREFERENCES, or upgrading to this feature would
    silently change behaviour for every install that never visits the new panel."""
    assert db.notification_defaults() == {f: db.DEFAULT_USER_PREFERENCES[f]
                                           for f in db.NOTIFICATION_TOGGLE_FIELDS}


def test_an_admin_default_seeds_an_unconfigured_user(isolated_db):
    db.set_setting(f"{db.NOTIFY_DEFAULT_SETTING_PREFIX}notify_email_maintenance", "1")
    prefs = db.get_user_preferences("brand-new-user")
    assert prefs["notify_email_maintenance"] is True
    # Untouched toggles still fall back to the hardcoded default.
    assert prefs["notify_discord_maintenance"] is False


def test_admin_defaults_never_touch_a_user_who_already_saved_something(isolated_db):
    """The whole point of the default/override split: changing the default after
    someone has already made their own choice must not silently change it."""
    db.set_user_preferences("u1", notify_email_maintenance=False)
    db.set_setting(f"{db.NOTIFY_DEFAULT_SETTING_PREFIX}notify_email_maintenance", "1")
    assert db.get_user_preferences("u1")["notify_email_maintenance"] is False


def test_override_forces_the_value_on_every_existing_user(isolated_db):
    db.set_user_preferences("a", notify_email_maintenance=False)
    db.set_user_preferences("b", notify_email_maintenance=False)
    db.override_user_preference("notify_email_maintenance", True)
    assert db.get_user_preferences("a")["notify_email_maintenance"] is True
    assert db.get_user_preferences("b")["notify_email_maintenance"] is True


def test_override_does_not_create_rows_for_users_with_none(isolated_db):
    """Override only ever reaches people who already have a row - someone with none
    yet gets the (possibly just-changed) default instead, the next time they're read."""
    db.set_user_preferences("a", notify_email_maintenance=False)
    db.override_user_preference("notify_email_maintenance", True)
    conn = db.get_db()
    count = conn.execute("SELECT COUNT(*) AS n FROM user_preferences").fetchone()["n"]
    conn.close()
    assert count == 1


def test_override_rejects_an_unknown_field(isolated_db):
    """Whitelisted against NOTIFICATION_TOGGLE_FIELDS, not interpolated from raw
    input - a contact/bookkeeping column (or a made-up name) must be refused, not
    silently written into a dynamic SQL UPDATE."""
    with pytest.raises(ValueError):
        db.override_user_preference("notify_email", "somebody@example.invalid")
    with pytest.raises(ValueError):
        db.override_user_preference("seerr_user_id; DROP TABLE user_preferences;--", "1")


def test_saving_one_preference_leaves_the_on_by_default_ones_on(isolated_db):
    """The concrete version of the check above."""
    db.set_user_preferences("u1", notify_email="a@example.invalid")
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email_reports"] is True
    assert prefs["notify_discord_reports"] is True
    assert prefs["notify_discord_seerr_events"] is True
    assert prefs["notify_email_maintenance"] is False
    assert prefs["notify_discord_maintenance"] is False


def test_preferences_round_trip(isolated_db):
    db.set_user_preferences("u1", theme="light", contact="adam@example.invalid")
    prefs = db.get_user_preferences("u1")
    assert prefs["theme"] == "light"
    assert prefs["contact"] == "adam@example.invalid"


def test_notification_preferences_round_trip(isolated_db):
    db.set_user_preferences("u1", notify_email="me@example.invalid",
                             notify_discord_id="123", notify_email_maintenance=True,
                             notify_email_reports=False, seerr_user_id="7")
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == "me@example.invalid"
    assert prefs["notify_discord_id"] == "123"
    assert prefs["notify_email_maintenance"] is True
    assert prefs["notify_email_reports"] is False
    assert prefs["seerr_user_id"] == "7"


def test_the_per_channel_split_backfills_existing_choices(tmp_path, monkeypatch):
    """A database that predates the email/Discord split (three shared booleans instead
    of one per channel) must not have those choices silently reset when the new columns
    appear - each legacy value is carried into both of its new per-channel columns."""
    old_db_path = tmp_path / "pre_split.db"
    conn = sqlite3.connect(old_db_path)
    conn.execute("""
        CREATE TABLE user_preferences (
            user_id TEXT PRIMARY KEY, theme TEXT NOT NULL DEFAULT 'auto',
            contact TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
            notify_email TEXT NOT NULL DEFAULT '', notify_discord_id TEXT NOT NULL DEFAULT '',
            notify_own_reports INTEGER NOT NULL DEFAULT 1,
            notify_service_events INTEGER NOT NULL DEFAULT 0,
            notify_requests INTEGER NOT NULL DEFAULT 1
        )
    """)
    conn.execute("""INSERT INTO user_preferences
        (user_id, updated_at, notify_email, notify_own_reports, notify_service_events, notify_requests)
        VALUES ('u1', '2026-01-01T00:00:00', 'a@example.invalid', 0, 1, 0)""")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(old_db_path))
    db.init_db()
    prefs = db.get_user_preferences("u1")
    # This user had turned "own reports" off and "service events" (maintenance) on -
    # both choices must survive into both channels, not silently reset to the new
    # columns' own defaults.
    assert prefs["notify_email_reports"] is False
    assert prefs["notify_discord_reports"] is False
    assert prefs["notify_email_maintenance"] is True
    assert prefs["notify_discord_maintenance"] is True
    assert prefs["notify_email_requests"] is False
    assert prefs["notify_discord_requests"] is False
    # No predecessor for this one - stays at its own default for everyone.
    assert prefs["notify_discord_seerr_events"] is True

    # A restart after the migration (columns now exist) must not re-run the backfill and
    # stomp a later, deliberate change back to the legacy columns' old values.
    db.set_user_preferences("u1", notify_email_reports=True)
    db.init_db()
    assert db.get_user_preferences("u1")["notify_email_reports"] is True


def test_users_opted_into_ors_several_columns(isolated_db):
    db.set_user_preferences("a", notify_email_maintenance=True, notify_discord_maintenance=False)
    db.set_user_preferences("b", notify_email_maintenance=False, notify_discord_maintenance=True)
    db.set_user_preferences("c", notify_email_maintenance=False, notify_discord_maintenance=False)
    assert set(db.users_opted_into("notify_email_maintenance", "notify_discord_maintenance")) == {"a", "b"}


def test_users_opted_into_refuses_an_unknown_field(isolated_db):
    with pytest.raises(ValueError):
        db.users_opted_into("not_a_real_field")


def test_an_unknown_preference_is_refused_rather_than_ignored(isolated_db):
    """A typo'd field name silently doing nothing is how a preference ends up appearing
    to save and never taking effect."""
    with pytest.raises(ValueError):
        db.set_user_preferences("u1", notify_emial="typo@example.invalid")


def test_setting_only_the_theme_leaves_the_contact_alone(isolated_db):
    """The toggle button's endpoint only knows about the theme and must not be able
    to blank out anything else."""
    db.set_user_preferences("u1", theme="dark", contact="keep me",
                             notify_email="keep@example.invalid")
    db.set_user_preferences("u1", theme="light")
    prefs = db.get_user_preferences("u1")
    assert prefs["theme"] == "light"
    assert prefs["contact"] == "keep me"
    assert prefs["notify_email"] == "keep@example.invalid"


def test_an_unknown_theme_is_ignored_rather_than_stored(isolated_db):
    db.set_user_preferences("u1", theme="rainbow")
    assert db.get_user_preferences("u1")["theme"] == "auto"
    db.set_user_preferences("u1", theme="dark")
    db.set_user_preferences("u1", theme="nonsense")
    assert db.get_user_preferences("u1")["theme"] == "dark"


def test_preferences_are_untouched_by_a_user_sync(isolated_db):
    """The reason preferences live in their own table: replace_jellyfin_users() is a
    full delete-and-reinsert, and anything stored there has to be explicitly carried
    across or it's silently wiped."""
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", theme="light", contact="me@example.invalid")
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}, {"id": "u2", "name": "sam"}])
    prefs = db.get_user_preferences("u1")
    assert prefs["theme"] == "light"
    assert prefs["contact"] == "me@example.invalid"


# ---------------------------------------------------------------------------
# A username is not an email address (reported 2026-09-05)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [
    ("zellowz_", False),              # a bare Jellyfin username, exactly as reported
    ("saint boboniolo", False),       # ...and one with a space, which SMTP truncated
    ("", False),
    (None, False),
    ("@nodomain", False),
    ("nolocal@", False),
    ("a b@example.com", False),
    ("real@example.com", True),
    # Permissive on purpose: this check decides whether a *stored* value gets blanked,
    # and these are deliverable on the kind of LAN this portal runs on.
    ("admin@nas", True),
    ("root@localhost", True),
])
def test_looks_like_email(value, expected):
    assert db.looks_like_email(value) is expected


def test_a_stored_username_is_cleared_on_the_next_restart(isolated_db):
    """The self-healing half of the fix. Seerr reports a Jellyfin-imported user's
    username in its email field when the account has no email, so installs running
    before this have real usernames sitting in contact fields, each producing an SMTP
    553 on every notification. Restarting is the whole cleanup - nobody has to go and
    find the bad rows by hand."""
    conn = sqlite3.connect(db.DB_PATH)
    conn.execute("INSERT INTO user_preferences (user_id,theme,contact,updated_at,notify_email,"
                 "notify_discord_id) VALUES ('u1','auto','','','zellowz_','')")
    conn.execute("INSERT INTO user_preferences (user_id,theme,contact,updated_at,notify_email,"
                 "notify_discord_id) VALUES ('u2','auto','','','real@example.com','')")
    conn.execute("INSERT INTO seerr_contacts (jellyfin_user_id,seerr_user_id,display_name,"
                 "email,discord_id,synced_at) VALUES ('u1','7','Zellowz','zellowz_','','')")
    conn.commit()
    conn.close()

    db.init_db()                       # i.e. the portal starting up again

    assert db.get_user_preferences("u1")["notify_email"] == ""
    assert db.get_user_preferences("u2")["notify_email"] == "real@example.com"
    assert db.get_seerr_contact("u1")["email"] == ""

    # And a second restart changes nothing further - it must stay a no-op, not keep
    # rewriting rows forever.
    db.init_db()
    assert db.get_user_preferences("u2")["notify_email"] == "real@example.com"


# ---------------------------------------------------------------------------
# parse_int(): the one parser for numeric settings and query parameters
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw", ["²", "١٢", "-5", "+5", "1.5", "1e3", "12a", "", "   ", None])
def test_parse_int_refuses_anything_but_ascii_digits(raw):
    """str.isdigit() accepts "²" and Arabic-Indic digits, which int() then rejects -
    that was a real 500 on the public page once such a value was stored."""
    assert db.parse_int(raw, default="fallback") == "fallback"


def test_parse_int_parses_and_clamps():
    assert db.parse_int(" 42 ") == 42
    assert db.parse_int("007") == 7
    assert db.parse_int("5", minimum=10) == 10
    assert db.parse_int("500", maximum=90) == 90
    assert db.parse_int(7) == 7


def test_parse_int_never_overflows_sqlite_or_int():
    """A 23-digit offset overflowed SQLite's INTEGER; past 4300 digits int() itself
    raises. Both clamp to the maximum instead."""
    assert db.parse_int("9" * 23) == db.MAX_SQLITE_INT
    assert db.parse_int("9" * 5000) == db.MAX_SQLITE_INT
    assert db.parse_int("0" * 30 + "12") == 12
    conn = db.get_db()
    conn.execute("SELECT ? + 0", (db.parse_int("9" * 23),)).fetchone()
    conn.close()


def _group_of(service_id):
    return db.get_service(service_id)["group_name"]


def test_service_groups_are_listed_once_each_alphabetically_ignoring_case(isolated_db):
    # Written straight to the table: through create_service() "Media" would now join "media".
    conn = db.get_db()
    for name, group in [("a", "Network"), ("b", "media"), ("c", "Media"), ("d", "Network"),
                        ("e", ""), ("f", "  ")]:
        conn.execute("INSERT INTO services (name, url, group_name) VALUES (?, '', ?)", (name, group))
    conn.commit()
    conn.close()
    # "media" and "Media" are two different groups on disk (legacy data), both offered;
    # blanks are not groups; a group shows once however many services are in it.
    assert db.list_service_groups() == ["Media", "media", "Network"]


def test_a_group_typed_with_other_capitals_joins_the_existing_group(isolated_db):
    db.create_service({"name": "first", "url": "", "group_name": "Media"})
    second = db.create_service({"name": "second", "url": "", "group_name": "  media "})
    third = db.create_service({"name": "third", "url": "", "group_name": "MEDIA"})
    assert [_group_of(i) for i in (second, third)] == ["Media", "Media"]
    assert db.list_service_groups() == ["Media"]


def test_whitespace_inside_a_group_name_is_collapsed(isolated_db):
    first = db.create_service({"name": "first", "url": "", "group_name": "Home   Lab"})
    second = db.create_service({"name": "second", "url": "", "group_name": "home lab"})
    assert _group_of(first) == _group_of(second) == "Home Lab"


def test_the_most_used_spelling_wins_when_legacy_data_has_several(isolated_db):
    conn = db.get_db()
    for name, group in [("a", "media"), ("b", "Media"), ("c", "Media")]:
        conn.execute("INSERT INTO services (name, url, group_name) VALUES (?, '', ?)", (name, group))
    conn.commit()
    conn.close()
    new = db.create_service({"name": "d", "url": "", "group_name": "MEDIA"})
    assert _group_of(new) == "Media"


def test_a_groups_capitals_can_be_corrected_when_it_has_only_that_one_member(isolated_db):
    only = db.create_service({"name": "only", "url": "", "group_name": "media"})
    db.update_service(only, {"name": "only", "url": "", "group_name": "Media"})
    # Without leaving the edited service out of the lookup it would match itself, and the
    # correction would silently be undone.
    assert _group_of(only) == "Media"


def test_editing_a_service_into_another_group_uses_that_groups_spelling(isolated_db):
    db.create_service({"name": "anchor", "url": "", "group_name": "Network"})
    moved = db.create_service({"name": "moved", "url": "", "group_name": "Media"})
    db.update_service(moved, {"name": "moved", "url": "", "group_name": "network"})
    assert _group_of(moved) == "Network"


def test_clearing_a_group_stores_no_group(isolated_db):
    sid = db.create_service({"name": "x", "url": "", "group_name": "Media"})
    db.update_service(sid, {"name": "x", "url": "", "group_name": ""})
    assert _group_of(sid) == ""
    assert db.list_service_groups() == []


def test_connections_use_synchronous_normal(isolated_db):
    # 1 == NORMAL; SQLite's default under WAL is 2 (FULL), an fsync per commit.
    conn = db.get_db()
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    conn.close()
    db.begin_request_scope()
    try:
        assert db.get_db().execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        db.end_request_scope()


def test_record_check_result_writes_state_and_history_atomically(isolated_db):
    sid = db.list_services()[0]["id"]
    db.record_check_result(sid, "down", None)
    assert db.get_service(sid)["status"] == "down"
    conn = db.get_db()
    assert conn.execute("SELECT COUNT(*) FROM status_history WHERE service_id=?", (sid,)).fetchone()[0] == 1
    # If the history insert fails, the state update must roll back with it.
    conn.execute("DROP TABLE status_history")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError):
        db.record_check_result(sid, "operational", 10)
    assert db.get_service(sid)["status"] == "down"


# ---------------------------------------------------------------------------
# Daily aggregates (status_daily)
# ---------------------------------------------------------------------------
def _daily_rows(sid=None):
    conn = db.get_db()
    sql = ("SELECT service_id, day, checks, down_checks, maintenance_checks, avg_response_ms, "
           "response_samples FROM status_daily")
    rows = conn.execute(sql + (" WHERE service_id=?" if sid else "") + " ORDER BY service_id, day",
                        (sid,) if sid else ()).fetchall()
    conn.close()
    return [tuple(r) for r in rows]


def _insert_history(rows):
    conn = db.get_db()
    conn.executemany(
        "INSERT INTO status_history (service_id, status, response_ms, checked_at) VALUES (?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _rerun_backfill():
    """What the first start of an upgraded install does: no marker yet."""
    conn = db.get_db()
    conn.execute("DELETE FROM settings WHERE key=?", (db.STATUS_DAILY_BACKFILLED_SETTING,))
    conn.commit()
    conn.close()
    db.init_db()


def test_every_check_is_counted_into_its_day(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    db.record_check_result(sid, "operational", 10)
    db.record_check_result(sid, "operational", 30)
    db.record_status_history(sid, "down", None)
    db.record_status_history(sid, "maintenance", None)
    today = db.now_iso()[:10]
    assert _daily_rows(sid) == [(sid, today, 4, 1, 1, 20.0, 2)]


def test_the_daily_row_is_written_with_the_history_row_or_not_at_all(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    conn = db.get_db()
    conn.execute("DROP TABLE status_history")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.OperationalError):
        db.record_status_history(sid, "down", None)
    assert _daily_rows(sid) == []


def test_days_written_by_a_rolled_back_version_are_filled_on_the_next_start(isolated_db):
    """An update rolled back for a few days and applied again: the old version wrote
    history but no daily rows. Those days are summed at the next start; days up to the
    newest daily row are left alone (their history may be pruned or partial)."""
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    conn = db.get_db()
    conn.execute("INSERT INTO status_daily (service_id, day, checks, down_checks, maintenance_checks, "
                 "avg_response_ms, response_samples) VALUES (?, '2026-01-02', 50, 0, 0, 10.0, 50)", (sid,))
    conn.commit()
    conn.close()
    _insert_history([(sid, "operational", 7, "2026-01-01T12:00:00+00:00"),   # before: not recounted
                     (sid, "down", None, "2026-01-02T12:00:00+00:00"),       # newest day: kept as is
                     (sid, "down", None, "2026-01-03T10:00:00+00:00"),       # the gap
                     (sid, "operational", 9, "2026-01-03T11:00:00+00:00"),
                     (sid, "operational", 5, "2026-01-04T00:00:00+00:00")])

    db.init_db()
    db.init_db()  # and a second start changes nothing

    assert _daily_rows(sid) == [(sid, "2026-01-02", 50, 0, 0, 10.0, 50),
                                (sid, "2026-01-03", 2, 1, 0, 9.0, 1),
                                (sid, "2026-01-04", 1, 0, 0, 5.0, 1)]


def test_backfill_builds_the_same_rows_as_live_checks(isolated_db):
    """An upgraded install's existing history is summed per UTC day once, at start,
    to exactly what counting each check as it happened would have given."""
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    for status, ms in (("operational", 10), ("operational", 20), ("down", None), ("maintenance", 5)):
        db.record_status_history(sid, status, ms)
    live = _daily_rows(sid)
    _insert_history([(sid, "down", None, "2026-01-02T23:59:59+00:00"),
                     (sid, "operational", 7, "2026-01-02T00:00:00+00:00"),
                     (sid, "operational", 9, "2026-01-03T00:00:00+00:00")])
    conn = db.get_db()
    conn.execute("DELETE FROM status_daily")
    conn.commit()
    conn.close()

    _rerun_backfill()

    assert _daily_rows(sid) == [(sid, "2026-01-02", 2, 1, 0, 7.0, 1),
                                (sid, "2026-01-03", 1, 0, 0, 9.0, 1)] + live


def test_backfill_runs_once_and_never_counts_a_check_twice(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    _insert_history([(sid, "operational", 10, "2026-01-02T12:00:00+00:00")])
    _rerun_backfill()
    db.record_status_history(sid, "down", None)
    before = _daily_rows(sid)
    assert before[0] == (sid, "2026-01-02", 1, 0, 0, 10.0, 1)

    db.init_db()  # a normal restart: marker present, nothing recounted
    assert _daily_rows(sid) == before
    _rerun_backfill()  # even without the marker, existing days are left alone
    assert _daily_rows(sid) == before


def test_daily_aggregates_are_kept_for_a_year(isolated_db):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    today = datetime.now(timezone.utc).date()
    kept = (today - timedelta(days=365)).isoformat()
    conn = db.get_db()
    conn.executemany("INSERT INTO status_daily (service_id, day, checks) VALUES (?, ?, 1)",
                     [(sid, (today - timedelta(days=366)).isoformat()), (sid, kept)])
    conn.commit()
    conn.close()
    assert db.prune_status_daily() == 1
    assert [r[1] for r in _daily_rows(sid)] == [kept]
    assert db.prune_status_daily(0) == 0


def test_a_new_install_starts_on_the_default_history_retention(isolated_db):
    assert db.get_setting(db.HISTORY_RETENTION_SETTING) is None


def test_an_upgraded_install_keeps_its_history_retention(isolated_db):
    """An install that never saved the setting had 90 days; upgrading must not shorten
    that behind the admin's back. One that saved a value keeps it."""
    _rerun_backfill()  # first start of the new version on an existing database
    assert db.get_setting(db.HISTORY_RETENTION_SETTING) == str(db.LEGACY_HISTORY_RETENTION_DAYS)

    db.set_setting(db.HISTORY_RETENTION_SETTING, "45")
    _rerun_backfill()
    assert db.get_setting(db.HISTORY_RETENTION_SETTING) == "45"


def test_a_new_install_is_not_pinned_on_its_second_start(isolated_db):
    db.init_db()
    assert db.get_setting(db.HISTORY_RETENTION_SETTING) is None
