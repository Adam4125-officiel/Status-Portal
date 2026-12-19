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
