"""Progress updates (#7) and extending a running window (#10) on maintenance windows.

The fixtures (machines, admin, sent) and helpers live in test_maintenance_machine.py."""

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from test_maintenance_machine import (  # noqa: F401  (fixtures)
    FUTURE,
    _in_progress,
    _svc,
    _window,
    admin,
    machines,
    sent,
)

import db
import health as health_module


def _running(machines, **kwargs):
    mid = _in_progress(**kwargs)
    db.process_maintenance_windows()
    return mid


# ---------------------------------------------------------------------------
# Progress updates
# ---------------------------------------------------------------------------
def test_updates_are_attached_newest_first_in_one_grouped_query(machines):
    a, b = _window("vm:Media"), _window("vm:Other", title="Second")
    db.create_maintenance_update(a, "first")
    db.create_maintenance_update(a, "second")
    db.create_maintenance_update(b, "other window")
    windows = {w["id"]: w for w in db.list_maintenance_windows()}
    assert [u["message"] for u in windows[a]["updates"]] == ["second", "first"]
    assert [u["message"] for u in windows[b]["updates"]] == ["other window"]
    assert db.get_maintenance_window(a)["updates"][0]["message"] == "second"


def test_updates_go_when_the_window_does(machines):
    mid = _window("vm:Media")
    db.create_maintenance_update(mid, "x")
    db.delete_maintenance_window(mid)
    conn = db.get_db()
    assert conn.execute("SELECT COUNT(*) FROM maintenance_updates").fetchone()[0] == 0
    conn.close()


def test_posting_an_update_notifies_once_with_the_machine_wording(admin, machines, sent):
    mid = _running(machines, target="vm:Media", title="Disk swap")
    resp = admin.post(f"/admin/maintenance/{mid}/updates", data={"message": "**Halfway** there", "notify": "1"})
    assert resp.status_code == 302
    assert [u["message"] for u in db.get_maintenance_window(mid)["updates"]] == ["**Halfway** there"]
    assert sent["admin"] == [("Maintenance update on VM: Media (Sonarr, Radarr)",
                              "Disk swap: **Halfway** there")]
    assert sent["users"] == [("maintenance", "Maintenance update on VM: Media (Sonarr, Radarr)",
                              "Disk swap: **Halfway** there")]


def test_an_update_on_a_window_without_a_machine_names_the_services(admin, machines, sent):
    mid = _running(machines, service_ids=[machines["loose"]], title="Swap")
    admin.post(f"/admin/maintenance/{mid}/updates", data={"message": "Done soon", "notify": "1"})
    assert sent["admin"] == [("Maintenance update: Loose", "Swap: Done soon")]


def test_an_update_with_notify_off_is_only_shown(admin, machines, sent):
    mid = _running(machines, target="vm:Media")
    admin.post(f"/admin/maintenance/{mid}/updates", data={"message": "quiet"})
    assert len(db.get_maintenance_window(mid)["updates"]) == 1
    assert sent == {"admin": [], "users": []}


def test_an_empty_update_and_an_update_on_an_ended_window_are_refused(admin, machines, sent):
    mid = _running(machines, target="vm:Media")
    admin.post(f"/admin/maintenance/{mid}/updates", data={"message": "   ", "notify": "1"})
    ended = _window("vm:Other", starts_at="2000-01-01T00:00", ends_at="2000-01-02T00:00")
    db.process_maintenance_windows()
    admin.post(f"/admin/maintenance/{ended}/updates", data={"message": "late", "notify": "1"})
    assert db.get_maintenance_window(mid)["updates"] == []
    assert db.get_maintenance_window(ended)["updates"] == []
    assert sent["admin"] == [] or all("Maintenance update" not in t for t, _ in sent["admin"])


def test_the_update_route_needs_a_login(client, machines):
    mid = _window("vm:Media")
    assert client.post(f"/admin/maintenance/{mid}/updates", data={"message": "x"}).status_code in (302, 401)
    assert db.get_maintenance_window(mid)["updates"] == []


def test_the_edit_page_has_a_separate_update_form_and_the_timeline(admin, machines):
    mid = _running(machines, target="vm:Media")
    db.create_maintenance_update(mid, "Parts arrived")
    html = admin.get(f"/admin/maintenance/{mid}/edit").data.decode()
    assert f'action="/admin/maintenance/{mid}/updates"' in html
    assert "Parts arrived" in html
    # forms never nest: every <form> is closed before the next one opens
    depth = 0
    for tag in re.findall(r"</?form\b", html):
        depth += -1 if tag.startswith("</") else 1
        assert depth in (0, 1)
    assert depth == 0
    assert len(re.findall(r"<div\b", html)) == len(re.findall(r"</div\s*>", html))


def test_an_ended_window_offers_no_update_form(admin, machines):
    mid = _window("vm:Media", starts_at="2000-01-01T00:00", ends_at="2000-01-02T00:00")
    db.process_maintenance_windows()
    html = admin.get(f"/admin/maintenance/{mid}/edit").data.decode()
    assert "/updates" not in html


def test_the_public_page_shows_updates_as_markdown_with_a_local_time(client, machines):
    mid = _running(machines, target="vm:Media")
    db.create_maintenance_update(mid, "Parts **arrived** <script>x</script>")
    html = client.get("/").data.decode()
    assert "<strong>arrived</strong>" in html
    assert "<script>x" not in html
    assert 'class="incident-updates__time local-time"' in html


def test_api_status_publishes_the_updates(client, machines):
    mid = _running(machines, target="vm:Media")
    db.create_maintenance_update(mid, "Parts arrived")
    window = json.loads(client.get("/api/status").data)["maintenance_windows"][0]
    assert [u["message"] for u in window["updates"]] == ["Parts arrived"]
    assert set(window["updates"][0]) == {"id", "window_id", "message", "created_at"}


def test_the_public_page_query_count_does_not_grow_with_the_updates(client, machines, monkeypatch):
    from test_app import _statements_for
    for i in range(3):
        db.create_maintenance_update(_window("vm:Media", title=f"W{i}"), "x")
    _statements_for(client, "/", monkeypatch)
    few = _statements_for(client, "/", monkeypatch)
    for i in range(10):
        db.create_maintenance_update(_window("vm:Other", title=f"V{i}"), "y")
    assert _statements_for(client, "/", monkeypatch) == few

# ---------------------------------------------------------------------------
# Extending a window in progress (#10)
# ---------------------------------------------------------------------------
def _ends(mid):
    return db.get_maintenance_window(mid)["ends_at"]


def test_extending_keeps_the_stored_format_and_remembers_the_original_end(machines):
    mid = _running(machines, target="vm:Media")
    first = _ends(mid)
    window = db.extend_maintenance_window(mid, 30)
    assert datetime.fromisoformat(window["ends_at"]) == datetime.fromisoformat(first) + timedelta(minutes=30)
    assert window["original_ends_at"] == first and window["extended"] is True
    again = db.extend_maintenance_window(mid, 60)
    assert again["original_ends_at"] == first  # never overwritten
    assert datetime.fromisoformat(again["ends_at"]) == datetime.fromisoformat(first) + timedelta(minutes=90)


def test_a_form_style_end_stays_a_form_style_end(machines):
    mid = _window("vm:Media", starts_at="2000-01-01T00:00", ends_at="2099-01-01T00:00")
    db.process_maintenance_windows()
    assert db.extend_maintenance_window(mid, 90)["ends_at"] == "2099-01-01T01:30"


def test_extension_minutes_are_clamped(machines):
    assert db.clean_extend_minutes("0") == 1
    assert db.clean_extend_minutes("-5") == 1
    assert db.clean_extend_minutes("99999999") == 10080
    assert db.clean_extend_minutes("abc") == 60
    assert db.clean_extend_minutes("45") == 45


def test_only_a_window_in_progress_can_be_extended(machines):
    scheduled = _window("vm:Media")
    ended = _window("vm:Other", starts_at="2000-01-01T00:00", ends_at="2000-01-02T00:00")
    db.process_maintenance_windows()
    for mid in (scheduled, ended, 99999):
        with pytest.raises(ValueError):
            db.extend_maintenance_window(mid, 30)
    assert db.get_maintenance_window(scheduled)["original_ends_at"] is None


def test_a_window_that_was_never_extended_is_not_extended(machines):
    mid = _running(machines, target="vm:Media")
    window = db.get_maintenance_window(mid)
    assert window["original_ends_at"] is None and window["extended"] is False


def test_moving_the_end_later_in_the_edit_form_counts_as_an_extension(admin, machines):
    mid = _running(machines, target="vm:Media")
    first = _ends(mid)
    admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Work", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
        "target": "vm:Media"})
    window = db.get_maintenance_window(mid)
    assert window["original_ends_at"] == first and window["extended"]

    # Moving it earlier again, or editing only the title, doesn't undo or redo it.
    admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Work", "starts_at": "2000-01-01T00:00", "ends_at": "2098-01-01T00:00",
        "target": "vm:Media"})
    window = db.get_maintenance_window(mid)
    assert window["original_ends_at"] == first and window["extended"]


def test_editing_a_scheduled_window_never_marks_it_extended(admin, machines):
    mid = _window("vm:Media")
    admin.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Work", "starts_at": "2099-01-01T00:00", "ends_at": "2099-06-01T00:00",
        "target": "vm:Media"})
    window = db.get_maintenance_window(mid)
    assert window["original_ends_at"] is None and not window["extended"]


def test_the_extend_route_extends_and_notifies_once(admin, machines, sent):
    mid = _running(machines, target="vm:Media", title="Disk swap")
    resp = admin.post(f"/admin/maintenance/{mid}/extend", data={"minutes": "30"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/admin/maintenance")
    ends = db.get_maintenance_window(mid)["ends_at"][:16].replace("T", " ")
    assert sent["admin"] == [("Maintenance extended on VM: Media (Sonarr, Radarr)",
                              f"Disk swap: now expected to end at {ends} UTC.")]
    assert len(sent["users"]) == 1 and sent["users"][0][0] == "maintenance"


def test_the_extend_route_takes_a_custom_number_and_clamps_it(admin, machines, sent):
    mid = _running(machines, service_ids=[machines["loose"]])
    first = datetime.fromisoformat(_ends(mid))
    admin.post(f"/admin/maintenance/{mid}/extend", data={"custom_minutes": "99999999"})
    assert datetime.fromisoformat(_ends(mid)) == first + timedelta(minutes=10080)
    assert sent["admin"][0][0] == "Maintenance extended: Loose"


def test_the_extend_route_refuses_a_window_not_in_progress(admin, machines, sent):
    mid = _window("vm:Media")
    resp = admin.post(f"/admin/maintenance/{mid}/extend", data={"minutes": "30"})
    assert resp.status_code == 302
    assert db.get_maintenance_window(mid)["original_ends_at"] is None
    assert sent == {"admin": [], "users": []}


def test_the_extend_route_only_redirects_to_a_local_path(admin, machines):
    mid = _running(machines, target="vm:Media")
    resp = admin.post(f"/admin/maintenance/{mid}/extend", data={"minutes": "30", "next": "//evil.example/"})
    assert resp.headers["Location"].endswith("/admin/maintenance")
    resp = admin.post(f"/admin/maintenance/{mid}/extend",
                      data={"minutes": "30", "next": f"/admin/maintenance/{mid}/edit"})
    assert resp.headers["Location"].endswith(f"/admin/maintenance/{mid}/edit")


def test_the_extend_route_needs_a_login(client, machines):
    mid = _running(machines, target="vm:Media")
    first = _ends(mid)
    client.post(f"/admin/maintenance/{mid}/extend", data={"minutes": "30"})
    assert _ends(mid) == first


def test_extend_buttons_show_only_on_windows_in_progress(admin, machines):
    running = _running(machines, target="vm:Media")
    scheduled = _window("vm:Other")
    page = admin.get("/admin/maintenance").data.decode()
    assert page.count('class="extend-controls"') == 1
    assert f"/admin/maintenance/{running}/extend" in page and f"/admin/maintenance/{scheduled}/extend" not in page
    assert "extend-controls" in admin.get(f"/admin/maintenance/{running}/edit").data.decode()
    assert "extend-controls" not in admin.get(f"/admin/maintenance/{scheduled}/edit").data.decode()


def test_the_public_page_flags_an_extended_window(client, machines):
    mid = _running(machines, target="vm:Media")
    html = client.get("/").data.decode()
    assert "Extended" not in html and "originally until" not in html
    db.extend_maintenance_window(mid, 30)
    html = client.get("/").data.decode()
    assert '<span class="badge monitoring">Extended</span>' in html
    assert "originally until" in html


def test_api_status_publishes_the_extension(client, machines):
    mid = _running(machines, target="vm:Media")
    db.extend_maintenance_window(mid, 30)
    window = json.loads(client.get("/api/status").data)["maintenance_windows"][0]
    assert window["extended"] is True and window["original_ends_at"]


# ---------------------------------------------------------------------------
# Duration buttons (#5): the arithmetic is in static/js/admin_maintenance_form.js
# ---------------------------------------------------------------------------
def test_the_form_has_the_four_duration_buttons(admin):
    html = admin.get("/admin/maintenance/new").data.decode()
    assert re.findall(r'data-duration-minutes="(\d+)"', html) == ["30", "60", "120", "240"]
    assert 'js/admin_maintenance_form.js' in html


# ---------------------------------------------------------------------------
# The service checklist is grouped by machine (#3)
# ---------------------------------------------------------------------------
def test_the_checklist_is_grouped_host_then_vms_then_not_mapped(admin, machines):
    html = admin.get("/admin/maintenance/new").data.decode()
    headings = re.findall(r'<div class="checkbox-list__heading">([^<]*)</div>', html)
    assert headings == ["Host", "VM: Media", "VM: Other", "Not mapped"]
    # every service is still exactly one checkbox, under its own heading
    order = re.findall(r'(checkbox-list__heading">[^<]*<|data-run-target="[^"]*")', html)
    assert [o for o in order if o.startswith("data-run-target")] == [
        'data-run-target="host"', 'data-run-target="vm:Media"', 'data-run-target="vm:Media"',
        'data-run-target="vm:Other"', 'data-run-target=""']
    assert len(re.findall(r'name="service_id"', html)) == 5


def test_a_group_with_nothing_in_it_has_no_heading(admin, machines):
    for name in ("smb", "loose", "other"):
        db.delete_service(machines[name])
    headings = re.findall(r'<div class="checkbox-list__heading">([^<]*)</div>',
                          admin.get("/admin/maintenance/new").data.decode())
    assert headings == ["VM: Media"]


def test_grouping_adds_no_query(machines):
    """It works from the services the form already loaded."""
    from routes.admin_content import _maintenance_service_groups
    services = db.list_services()
    groups = _maintenance_service_groups(services)
    assert sum(len(g["services"]) for g in groups) == len(services)
