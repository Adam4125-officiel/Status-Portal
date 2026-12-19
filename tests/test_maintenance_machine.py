"""A maintenance window can target a machine ('host' / 'vm:<name>', the vocabulary of
services.run_target) on top of, or instead of, explicit services.

Which services that covers is resolved at read time, so a service mapped onto the VM
after the window was created is covered while it is in progress. Rules under test (see
docs/claude/conventions.md -> "Maintenance is derived"):

- coverage = the services named in the join table, plus those whose run_target matches
  the window's target; a service with run_target '' is never covered by a machine;
- maintenance_windows.service_id stays a real service, and the multi-service backfill
  never turns it into an explicit pick of a machine window;
- a machine window is never auto-ended for covering nothing at its start."""

import json
import platform
import re
from datetime import datetime, timedelta, timezone

import pytest

import db
import health as health_module
import notifications
import user_notify

LOGIN = {"password": "testpass1234", "confirm": "testpass1234"}
FUTURE = {"starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00"}


def _svc(name, run_target="", sort_order=0):
    return db.create_service({"name": name, "url": "", "description": "",
                              "run_target": run_target, "sort_order": sort_order})


def _window(target=None, service_ids=(), title="Work", include_vms=True, **times):
    data = {"title": title, **(times or FUTURE), "include_vms": "1" if include_vms else "0"}
    if target is not None:
        data["target"] = target
    return db.create_maintenance_window(data, list(service_ids))


def _in_progress(**kwargs):
    now = datetime.now(timezone.utc)
    return _window(starts_at=(now - timedelta(minutes=5)).isoformat(),
                   ends_at=(now + timedelta(hours=1)).isoformat(), **kwargs)


def _covered(mid):
    return [s["name"] for s in db.get_maintenance_window(mid)["services"]]


@pytest.fixture
def machines(isolated_db):
    """Isolated services: two on VM Media, one on VM Other, one on the host, one unmapped."""
    conn = db.get_db()
    conn.execute("DELETE FROM services")
    conn.commit()
    conn.close()
    return {
        "sonarr": _svc("Sonarr", "vm:Media", 1),
        "radarr": _svc("Radarr", "vm:Media", 2),
        "other": _svc("Other", "vm:Other", 3),
        "smb": _svc("SMB", "host", 4),
        "loose": _svc("Loose", "", 5),
    }


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------
def test_a_vm_window_covers_exactly_the_services_on_that_vm(machines):
    mid = _window("vm:Media")
    assert _covered(mid) == ["Sonarr", "Radarr"]  # sort_order, no duplicates
    window = db.get_maintenance_window(mid)
    assert window["explicit_service_ids"] == []
    assert window["target"] == "vm:Media" and window["target_label"] == "VM: Media"


def test_a_vm_window_does_not_cover_another_vm_or_unmapped_services(machines):
    covered = _covered(_window("vm:Media"))
    assert "Other" not in covered and "Loose" not in covered and "SMB" not in covered


def test_a_host_window_covers_the_host_and_its_vms_by_default(machines):
    mid = _window("host")
    assert _covered(mid) == ["Sonarr", "Radarr", "Other", "SMB"]
    assert db.get_maintenance_window(mid)["target_label"] == "Host and its VMs"


def test_a_host_window_without_its_vms_covers_only_the_host(machines):
    mid = _window("host", include_vms=False)
    assert _covered(mid) == ["SMB"]
    assert db.get_maintenance_window(mid)["target_label"] == "Host"


def test_a_window_without_a_machine_never_covers_unmapped_services(machines):
    """target NULL must not match run_target '' (the two "empty" values)."""
    mid = _window(None, [machines["sonarr"]])
    window = db.get_maintenance_window(mid)
    assert window["target"] is None and window["target_label"] is None
    assert _covered(mid) == ["Sonarr"]
    assert "Loose" not in _covered(mid)


def test_an_empty_target_is_stored_as_null_never_as_an_empty_string(machines):
    mid = _window("", [machines["loose"]])
    conn = db.get_db()
    assert conn.execute("SELECT target FROM maintenance_windows WHERE id=?", (mid,)).fetchone()[0] is None
    conn.close()
    assert _covered(mid) == ["Loose"]


def test_the_empty_run_target_guard_holds_even_for_a_target_of_empty_string(machines):
    """Not reachable through the API (target is never stored as ''), but the SQL must
    not depend on that."""
    mid = _window(None, [machines["sonarr"]])
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET target='' WHERE id=?", (mid,))
    conn.commit()
    conn.close()
    assert _covered(mid) == ["Sonarr"]


def test_named_and_machine_services_are_merged_without_duplicates(machines):
    mid = _window("vm:Media", [machines["radarr"], machines["loose"]])
    window = db.get_maintenance_window(mid)
    assert [s["name"] for s in window["services"]] == ["Sonarr", "Radarr", "Loose"]
    assert window["explicit_service_ids"] == [machines["radarr"], machines["loose"]]
    assert window["service_names"] == "Sonarr, Radarr, Loose"


def test_every_listing_resolves_the_machine(machines):
    mid = _window("vm:Media")
    for listing in (db.list_maintenance_windows(), db.list_public_maintenance_windows()):
        assert [w["service_names"] for w in listing if w["id"] == mid] == ["Sonarr, Radarr"]


def test_a_service_mapped_after_the_window_was_created_is_covered_while_in_progress(machines):
    mid = _in_progress(target="vm:Media")
    db.process_maintenance_windows()
    late = _svc("Bazarr", "")
    assert db.get_service(late)["in_maintenance"] is False

    service = db.get_service(late)
    db.update_service(late, {**service, "run_target": "vm:Media"})

    after = db.get_service(late)
    assert after["status"] == "maintenance" and after["in_maintenance"] is True
    assert after["checked_status"] != "maintenance"
    assert health_module._holds_back_incidents(after)
    assert "Bazarr" in _covered(mid)
    assert late in db.services_in_maintenance()
    assert db.get_service(machines["loose"])["in_maintenance"] is False


def test_a_service_unmapped_from_the_machine_stops_being_covered(machines):
    _in_progress(target="vm:Media")
    db.process_maintenance_windows()
    service = db.get_service(machines["radarr"])
    assert service["in_maintenance"]
    db.update_service(service["id"], {**service, "run_target": ""})
    assert not db.get_service(machines["radarr"])["in_maintenance"]


def test_a_window_not_yet_started_covers_nothing_yet(machines):
    _window("vm:Media")
    assert not db.get_service(machines["sonarr"])["in_maintenance"]


def test_the_machine_lookup_has_an_index(isolated_db):
    conn = db.get_db()
    names = {r[1] for r in conn.execute("PRAGMA index_list(services)").fetchall()}
    conn.close()
    assert "idx_services_run_target" in names


# ---------------------------------------------------------------------------
# The legacy service_id column stays real
# ---------------------------------------------------------------------------
def _legacy(mid):
    conn = db.get_db()
    value = conn.execute("SELECT service_id FROM maintenance_windows WHERE id=?", (mid,)).fetchone()[0]
    conn.close()
    return value


def test_a_machine_only_window_stores_the_first_resolved_service_as_its_legacy_id(machines):
    assert _legacy(_window("vm:Media")) == machines["sonarr"]
    assert _legacy(_window("host")) == machines["sonarr"]
    assert _legacy(_window("vm:Other")) == machines["other"]


def test_the_first_named_service_wins_over_the_machine(machines):
    assert _legacy(_window("vm:Media", [machines["loose"], machines["smb"]])) == machines["loose"]


def test_a_window_that_would_cover_nothing_is_refused(machines):
    with pytest.raises(ValueError, match="Nothing runs on VM: Empty yet"):
        _window("vm:Empty")
    with pytest.raises(ValueError):
        _window(None, [])


def test_nothing_is_stored_for_a_refused_window(machines):
    with pytest.raises(ValueError):
        _window("vm:Empty")
    assert db.list_maintenance_windows() == []


def test_an_invalid_target_is_refused(machines):
    for bad in ("vm:", "vm:   ", "hyperv", "Host", "VM:Media", "all"):
        with pytest.raises(ValueError):
            _window(bad, [machines["loose"]])
    assert db.list_maintenance_windows() == []


def test_the_legacy_id_is_recomputed_on_update(machines):
    mid = _window("vm:Media")
    assert _legacy(mid) == machines["sonarr"]
    data = {"title": "Work", **FUTURE}

    db.update_maintenance_window(mid, {**data, "target": "vm:Other"}, [])
    assert _legacy(mid) == machines["other"]
    assert db.get_maintenance_window(mid)["explicit_service_ids"] == []

    db.update_maintenance_window(mid, {**data, "target": "vm:Other"}, [machines["loose"]])
    assert _legacy(mid) == machines["loose"]

    db.update_maintenance_window(mid, {**data, "target": ""}, [machines["smb"]])
    window = db.get_maintenance_window(mid)
    assert _legacy(mid) == machines["smb"]
    assert window["target"] is None and window["service_names"] == "SMB"


def test_an_update_that_would_cover_nothing_changes_nothing(machines):
    mid = _window("vm:Media")
    with pytest.raises(ValueError):
        db.update_maintenance_window(mid, {"title": "Changed", **FUTURE, "target": "vm:Empty"}, [])
    window = db.get_maintenance_window(mid)
    assert window["title"] == "Work" and window["target"] == "vm:Media"


def test_the_text_and_times_stay_editable_when_nothing_is_mapped_any_more(machines):
    """A machine window in progress whose services were all unmapped must still be
    renameable: nothing about what it covers changes, so there is nothing to refuse."""
    mid = _in_progress(target="vm:Other")
    db.process_maintenance_windows()
    other = db.get_service(machines["other"])
    db.update_service(other["id"], {**other, "run_target": ""})
    assert _covered(mid) == []
    db.update_maintenance_window(mid, {"title": "Renamed", "starts_at": "2000-01-01T00:00",
                                      "ends_at": "2099-01-01T00:00"})
    assert db.get_maintenance_window(mid)["title"] == "Renamed"


def test_deleting_the_legacy_service_does_not_take_a_machine_window_with_it(machines):
    mid = _window("vm:Media")
    db.delete_service(machines["sonarr"])
    window = db.get_maintenance_window(mid)
    assert window is not None and window["service_names"] == "Radarr"
    assert _legacy(mid) != machines["sonarr"]


def test_the_multi_service_backfill_skips_machine_windows(machines):
    machine_only = _window("vm:Media")
    named = _window(None, [machines["loose"]])
    for _ in range(2):  # every start runs it again
        db.init_db()
    assert db.get_maintenance_window(machine_only)["explicit_service_ids"] == []
    assert db.get_maintenance_window(named)["explicit_service_ids"] == [machines["loose"]]


def test_the_backfill_still_seeds_a_window_from_before_multi_service_support(machines):
    mid = _window(None, [machines["loose"]])
    conn = db.get_db()
    conn.execute("DELETE FROM maintenance_window_services WHERE window_id=?", (mid,))
    conn.commit()
    conn.close()
    db.init_db()
    assert db.get_maintenance_window(mid)["explicit_service_ids"] == [machines["loose"]]


def test_an_older_database_gets_the_new_columns(machines):
    conn = db.get_db()
    conn.execute("DROP INDEX IF EXISTS idx_services_run_target")
    conn.execute("ALTER TABLE maintenance_windows DROP COLUMN target")
    conn.execute("ALTER TABLE maintenance_windows DROP COLUMN include_vms")
    conn.commit()
    conn.close()
    db.init_db()
    mid = _window("vm:Media")
    assert db.get_maintenance_window(mid)["include_vms"] == 1


# ---------------------------------------------------------------------------
# process_maintenance_windows()
# ---------------------------------------------------------------------------
def test_events_are_per_covered_service_resolved_when_they_are_made(machines):
    _in_progress(target="vm:Media")
    started = db.process_maintenance_windows()
    assert [(e["event"], e["service"]["name"]) for e in started] == [
        ("maintenance_started", "Sonarr"), ("maintenance_started", "Radarr")]


def test_a_machine_window_covering_nothing_at_its_start_stays_applied_and_not_ended(machines):
    mid = _window("vm:Other")
    other = db.get_service(machines["other"])
    db.update_service(other["id"], {**other, "run_target": ""})
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET starts_at='2000-01-01T00:00' WHERE id=?", (mid,))
    conn.commit()
    conn.close()

    events = db.process_maintenance_windows()

    window = db.get_maintenance_window(mid)
    assert window["applied"] == 1 and window["ended"] == 0
    assert [(e["event"], e["service"]) for e in events] == [("maintenance_started", None)]
    # A service mapped onto the VM later is covered for the rest of the span.
    late = _svc("Late", "vm:Other")
    assert db.get_service(late)["in_maintenance"] is True


def test_a_machine_window_covering_nothing_at_its_end_still_announces_it(machines):
    mid = _in_progress(target="vm:Other")
    db.process_maintenance_windows()
    other = db.get_service(machines["other"])
    db.update_service(other["id"], {**other, "run_target": ""})
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET ends_at='2000-01-02T00:00' WHERE id=?", (mid,))
    conn.commit()
    conn.close()
    events = db.process_maintenance_windows()
    assert [(e["event"], e["service"]) for e in events] == [("maintenance_ended", None)]


def test_a_window_without_a_machine_and_without_services_is_still_ended_on_the_spot(machines):
    mid = _window(None, [machines["loose"]], starts_at="2000-01-01T00:00", ends_at="2099-01-01T00:00")
    conn = db.get_db()
    conn.execute("DELETE FROM maintenance_window_services WHERE window_id=?", (mid,))
    conn.commit()
    conn.close()
    assert db.process_maintenance_windows() == []
    window = db.get_maintenance_window(mid)
    assert window["applied"] == 1 and window["ended"] == 1


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
@pytest.fixture
def sent(monkeypatch):
    calls = {"admin": [], "users": []}
    monkeypatch.setattr(notifications, "notify_async",
                        lambda title, msg, **kw: calls["admin"].append((title, msg)))
    monkeypatch.setattr(user_notify, "notify_service_subscribers",
                        lambda event, subject, body, **kw: calls["users"].append((event, subject, body)))
    return calls


def test_a_machine_window_names_the_machine_in_its_notifications(machines, sent):
    _window("vm:Media", starts_at="2000-01-01T00:00", ends_at="2000-01-02T00:00")
    health_module._process_maintenance_and_notify()

    assert [c[0] for c in sent["admin"]] == [
        "Maintenance started on VM: Media (Sonarr, Radarr)",
        "Maintenance ended on VM: Media (Sonarr, Radarr)"]
    assert sent["admin"][0][1] == "VM: Media (Sonarr, Radarr): Work"
    assert [c[1] for c in sent["users"]] == [c[0] for c in sent["admin"]]
    assert sent["users"][0][2] == "Maintenance on VM: Media (Sonarr, Radarr) has started (Work)."
    assert sent["users"][1][2] == "Maintenance on VM: Media (Sonarr, Radarr) has finished (Work)."


def test_a_machine_window_covering_nothing_still_notifies_without_a_name(machines, sent):
    mid = _window("vm:Other")
    other = db.get_service(machines["other"])
    db.update_service(other["id"], {**other, "run_target": ""})
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET starts_at='2000-01-01T00:00' WHERE id=?", (mid,))
    conn.commit()
    conn.close()

    health_module._process_maintenance_and_notify()

    assert [c[0] for c in sent["admin"]] == ["Maintenance started on VM: Other"]
    assert sent["users"][0][2] == "Maintenance on VM: Other has started (Work)."


def test_a_window_without_a_machine_keeps_its_wording(machines, sent):
    _window(None, [machines["sonarr"], machines["radarr"]], starts_at="2000-01-01T00:00",
            ends_at="2000-01-02T00:00")
    health_module._process_maintenance_and_notify()
    assert [c[0] for c in sent["admin"]] == ["Maintenance started: Sonarr, Radarr",
                                             "Maintenance ended: Sonarr, Radarr"]
    assert sent["users"][0][2] == "Sonarr and Radarr are now under maintenance (Work)."
    assert sent["users"][1][2] == "Maintenance on Sonarr and Radarr has finished (Work)."


def test_a_machine_window_is_one_notification_per_transition(machines, sent):
    _window("host", starts_at="2000-01-01T00:00", ends_at="2000-01-02T00:00")
    health_module._process_maintenance_and_notify()
    assert len(sent["admin"]) == 2 and len(sent["users"]) == 2
    assert sent["admin"][0][0].startswith("Maintenance started on Host and its VMs (")


# ---------------------------------------------------------------------------
# Public output
# ---------------------------------------------------------------------------
def test_the_public_page_shows_the_machine_and_the_resolved_services(client, machines):
    _in_progress(target="vm:Media", title="Disk swap")
    db.process_maintenance_windows()
    html = client.get("/").data.decode()
    assert "Maintenance on VM: Media" in html
    assert "Sonarr, Radarr — Disk swap" in html


def test_the_public_page_never_names_the_host_machine(client, machines):
    _in_progress(target="host", title="Reboot")
    db.process_maintenance_windows()
    html = client.get("/").data.decode()
    assert "Maintenance on Host and its VMs" in html
    assert platform.node() not in html


def test_a_window_without_a_machine_looks_as_before(client, machines):
    _in_progress(service_ids=[machines["loose"]], title="Disk swap")
    db.process_maintenance_windows()
    html = client.get("/").data.decode()
    assert "Loose — Disk swap" in html
    assert "Maintenance on " not in html


def test_api_status_publishes_the_machine_keys(client, machines):
    """The public page shows the machine anyway, so /api/status publishes the window's
    keys as they are - a deliberate decision, pinned here so it is not a surprise."""
    _in_progress(target="vm:Media", service_ids=[machines["loose"]])
    db.process_maintenance_windows()
    window = json.loads(client.get("/api/status").data)["maintenance_windows"][0]
    assert window["target"] == "vm:Media"
    assert window["include_vms"] == 1
    assert window["target_label"] == "VM: Media"
    assert window["explicit_service_ids"] == [machines["loose"]]
    assert sorted(s["name"] for s in window["services"]) == ["Loose", "Radarr", "Sonarr"]
    assert window["service_names"] == "Sonarr, Radarr, Loose"


def test_the_device_api_reads_the_resolved_services(client, machines):
    from test_device_api import HEADERS
    from test_device_api import URL as DEVICE_URL
    from test_device_api import _enable as _enable_device_api
    _enable_device_api()
    _in_progress(target="vm:Media", title="Disk swap")
    db.process_maintenance_windows()
    body = json.loads(client.get(DEVICE_URL, headers=HEADERS).data)
    item = body["maintenance"]["items"][0]
    assert item["services"] == "Sonarr, Radarr"
    assert "target" not in item and "target_label" not in item  # shape unchanged


# ---------------------------------------------------------------------------
# The admin form and routes
# ---------------------------------------------------------------------------
@pytest.fixture
def admin(client, machines):
    client.post("/admin/login", data=LOGIN)
    return client


def _post_new(client, **fields):
    data = {"title": "Work", **FUTURE, **fields}
    return client.post("/admin/maintenance/new", data=data)


def test_the_form_offers_a_target_select_with_the_host_and_each_mapped_vm(admin):
    html = admin.get("/admin/maintenance/new").data.decode()
    options = dict((v, label.strip()) for v, label in re.findall(
        r'<option value="([^"]*)"[^>]*>([^<]*)</option>', html))
    assert options[""] == "— none —"
    assert options["host"] == f"Host ({platform.node()})"
    assert options["vm:Media"] == "VM: Media" and options["vm:Other"] == "VM: Other"
    assert 'name="include_vms"' in html and "checked" in html.split('name="include_vms"')[1].split(">")[0]
    assert "device-pick" not in html and "Whole machine" not in html


def test_a_machine_only_window_can_be_created_from_the_form(admin, machines):
    resp = _post_new(admin, target="vm:Media", include_vms="1")
    assert resp.status_code == 302
    window = db.list_maintenance_windows()[0]
    assert window["target"] == "vm:Media" and window["explicit_service_ids"] == []
    assert window["service_names"] == "Sonarr, Radarr"


def test_the_form_without_include_vms_means_the_host_only(admin):
    _post_new(admin, target="host")  # an unticked checkbox submits nothing
    window = db.list_maintenance_windows()[0]
    assert window["include_vms"] == 0 and window["service_names"] == "SMB"


def test_include_vms_is_ignored_unless_the_target_is_the_host(admin):
    _post_new(admin, target="vm:Media")  # no include_vms submitted
    assert db.list_maintenance_windows()[0]["include_vms"] == 1


def test_the_form_refuses_a_window_with_no_service_and_no_machine(admin):
    resp = _post_new(admin)
    assert resp.status_code == 200
    assert b"at least one service" in resp.data
    assert db.list_maintenance_windows() == []


def test_the_form_refuses_a_machine_with_nothing_on_it(admin):
    resp = _post_new(admin, target="vm:Empty")
    assert resp.status_code == 200
    assert b"Nothing runs on VM: Empty yet" in resp.data
    assert b"check at least one service or pick another machine" in resp.data
    assert db.list_maintenance_windows() == []


def test_the_form_accepts_a_machine_with_nothing_on_it_when_a_service_is_ticked(admin, machines):
    resp = _post_new(admin, target="vm:Empty", service_id=str(machines["loose"]))
    assert resp.status_code == 302
    window = db.list_maintenance_windows()[0]
    assert window["service_names"] == "Loose" and window["target"] == "vm:Empty"


def test_the_form_refuses_an_invalid_target(admin, machines):
    for bad in ("vm:", "bogus", "Host"):
        resp = _post_new(admin, target=bad, service_id=str(machines["loose"]))
        assert resp.status_code == 200, bad
        assert b"isn&#39;t a machine" in resp.data or b"isn't a machine" in resp.data
    assert db.list_maintenance_windows() == []


def test_the_edit_form_selects_the_target_and_ticks_only_the_named_services(admin, machines):
    mid = _window("vm:Media", [machines["loose"]])
    html = admin.get(f"/admin/maintenance/{mid}/edit").data.decode()
    assert '<option value="vm:Media" selected>' in html
    ticked = {int(m.group(1)) for m in re.finditer(
        r'<input type="checkbox" name="service_id" value="(\d+)"([^>]*)>', html)
        if re.search(r'(?<![\w-])checked(?![\w-])', m.group(2))}
    assert ticked == {machines["loose"]}
    assert "Covered through the machine right now: Sonarr, Radarr." in html


def test_the_edit_form_keeps_a_vm_nothing_is_mapped_to_any_more(admin, machines):
    mid = _window("vm:Other")
    other = db.get_service(machines["other"])
    db.update_service(other["id"], {**other, "run_target": ""})
    html = admin.get(f"/admin/maintenance/{mid}/edit").data.decode()
    assert '<option value="vm:Other" selected>' in html


def test_editing_can_change_the_machine_before_the_window_starts(admin, machines):
    mid = _window("vm:Media")
    resp = admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Work", **FUTURE, "target": "host", "include_vms": "1"})
    assert resp.status_code == 302
    window = db.get_maintenance_window(mid)
    assert window["target"] == "host" and window["service_names"] == "Sonarr, Radarr, Other, SMB"


def test_editing_to_nothing_flashes_and_changes_nothing(admin, machines):
    mid = _window("vm:Media")
    resp = admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Changed", **FUTURE, "target": "vm:Empty"})
    assert resp.status_code == 200 and b"Nothing runs on VM: Empty yet" in resp.data
    assert db.get_maintenance_window(mid)["title"] == "Work"


def test_a_running_window_can_change_its_machine_and_services(admin, machines):
    mid = _in_progress(target="vm:Media")
    db.process_maintenance_windows()
    html = admin.get(f"/admin/maintenance/{mid}/edit").data.decode()
    assert '<select id="target" name="target" >' in html or '<select id="target" name="target">' in html
    assert "disabled" not in html.split('name="target"')[1].split(">")[0]

    resp = admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Renamed", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
        "target": "vm:Other", "service_id": str(machines["loose"])})
    assert resp.status_code == 302
    window = db.get_maintenance_window(mid)
    assert window["title"] == "Renamed" and window["target"] == "vm:Other"
    assert window["service_names"] == "Other, Loose"
    assert db.get_service(machines["loose"])["in_maintenance"]
    assert not db.get_service(machines["sonarr"])["in_maintenance"]


def test_editing_a_running_window_sends_no_notification(admin, machines, sent):
    mid = _in_progress(target="vm:Media")
    db.process_maintenance_windows()
    sent["admin"].clear(), sent["users"].clear()
    admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Renamed", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
        "target": "vm:Other"})
    assert sent == {"admin": [], "users": []}


def test_a_running_window_cannot_be_edited_to_cover_nothing(admin, machines):
    mid = _in_progress(target="vm:Media")
    db.process_maintenance_windows()
    resp = admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Renamed", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
        "target": "vm:Empty"})
    assert resp.status_code == 200 and b"Nothing runs on VM: Empty yet" in resp.data
    assert db.get_maintenance_window(mid)["target"] == "vm:Media"


def test_an_ended_window_keeps_its_machine_and_services(admin, machines):
    mid = _window("vm:Media", starts_at="2000-01-01T00:00", ends_at="2000-01-02T00:00")
    db.process_maintenance_windows()
    html = admin.get(f"/admin/maintenance/{mid}/edit").data.decode()
    assert '<select id="target" name="target" disabled>' in html

    # A disabled select submits nothing, and even a forged one is ignored.
    resp = admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Renamed", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
        "target": "host"})
    assert resp.status_code == 302
    window = db.get_maintenance_window(mid)
    assert window["title"] == "Renamed" and window["target"] == "vm:Media"
    assert window["service_names"] == "Sonarr, Radarr"


def test_a_window_created_in_the_past_through_the_form_applies_at_once(admin, machines):
    _post_new(admin, target="vm:Media", starts_at="2000-01-01T00:00", ends_at="2099-01-01T00:00")
    assert db.get_service(machines["sonarr"])["status"] == "maintenance"
    assert db.get_service(machines["loose"])["status"] != "maintenance"


def test_the_admin_list_shows_the_machine(admin, machines):
    _window("vm:Media")
    assert b"on VM: Media" in admin.get("/admin/maintenance").data


def test_vm_names_that_differ_only_in_case_are_separate_machines(admin, machines):
    """Coverage matches run_target exactly, so the select must offer each spelling."""
    _svc("Lower", "vm:media", 9)
    html = admin.get("/admin/maintenance/new").data.decode()
    assert '<option value="vm:Media"' in html and '<option value="vm:media"' in html
    assert _covered(_window("vm:media")) == ["Lower"]
