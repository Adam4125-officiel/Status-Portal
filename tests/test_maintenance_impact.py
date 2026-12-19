"""Services that depend on one in maintenance are shown as "may be disrupted" (display only).

A service is impacted when it is not itself in maintenance and something it depends on, directly
or through other services, is. It must never change a status, the overall status, an incident or
the health loop: the pill is information, not a verdict. The device API's side of this is in
tests/test_device_api.py."""

import json

import pytest

import db
import health as health_module
from app import _enrich_services, compute_overall_status


def _svc(name, **fields):
    return db.create_service({"name": name, "url": "", "status": "operational", **fields})


def _maintain(*service_ids):
    db.create_maintenance_window({"title": "Work", "starts_at": "2000-01-01T00:00",
                                  "ends_at": "2099-01-01T00:00"}, list(service_ids))
    db.process_maintenance_windows()


def _by_name():
    return {s["name"]: s for s in db.list_services()}


@pytest.fixture
def chain(isolated_db):
    """app -> api -> db_; "loner" depends on nothing. Only db_ ever goes into maintenance."""
    db_ = _svc("Database", sort_order=1)
    api = _svc("Api", sort_order=2)
    app = _svc("App", sort_order=3)
    loner = _svc("Loner", sort_order=4)
    db.set_service_dependencies(api, [db_])
    db.set_service_dependencies(app, [api])
    return {"db": db_, "api": api, "app": app, "loner": loner}


def test_nothing_is_impacted_while_nothing_is_in_maintenance(chain):
    assert all(not s["impacted_by_maintenance"] and s["impacted_by"] == [] for s in db.list_services())


def test_a_direct_and_a_transitive_dependent_are_both_impacted(chain):
    _maintain(chain["db"])
    services = _by_name()
    assert services["Api"]["impacted_by_maintenance"] and services["Api"]["impacted_by"] == ["Database"]
    assert services["App"]["impacted_by_maintenance"] and services["App"]["impacted_by"] == ["Database"]
    assert not services["Loner"]["impacted_by_maintenance"]
    assert not services["Database"]["impacted_by_maintenance"]   # in maintenance itself
    assert db.get_service(chain["app"])["impacted_by"] == ["Database"]
    assert db.get_service(chain["loner"])["impacted_by"] == []


def test_a_service_in_maintenance_itself_is_not_also_impacted(chain):
    _maintain(chain["db"], chain["api"])
    services = _by_name()
    assert services["Api"]["in_maintenance"] and not services["Api"]["impacted_by_maintenance"]
    assert services["App"]["impacted_by"] == ["Database", "Api"]   # in sort order


def test_a_dependency_cycle_ends(isolated_db):
    a, b, c = _svc("A", sort_order=1), _svc("B", sort_order=2), _svc("C", sort_order=3)
    db.set_service_dependencies(a, [b])
    db.set_service_dependencies(b, [c])
    db.set_service_dependencies(c, [a])
    d = _svc("D", sort_order=4)
    db.set_service_dependencies(d, [a])
    _maintain(c)
    services = _by_name()
    assert services["A"]["impacted_by"] == ["C"] and services["B"]["impacted_by"] == ["C"]
    assert services["D"]["impacted_by"] == ["C"]
    assert services["C"]["impacted_by"] == [] and services["C"]["in_maintenance"]


def test_only_a_window_in_progress_counts(chain):
    db.create_maintenance_window({"title": "Later", "starts_at": "2099-01-01T00:00",
                                  "ends_at": "2099-01-02T00:00"}, [chain["db"]])
    assert not _by_name()["Api"]["impacted_by_maintenance"]
    _maintain(chain["db"])
    assert _by_name()["Api"]["impacted_by_maintenance"]


def test_a_machine_window_impacts_the_dependents_of_what_runs_on_it(isolated_db):
    media = _svc("Sonarr", run_target="vm:Media")
    other = _svc("Overseerr")
    db.set_service_dependencies(other, [media])
    db.create_maintenance_window({"title": "Work", "starts_at": "2000-01-01T00:00",
                                  "ends_at": "2099-01-01T00:00", "target": "vm:Media"}, [])
    db.process_maintenance_windows()
    assert _by_name()["Overseerr"]["impacted_by"] == ["Sonarr"]


def _edge_queries(monkeypatch):
    import sqlite3
    real = sqlite3.connect
    seen = []

    def tracing(*a, **k):
        conn = real(*a, **k)
        conn.set_trace_callback(seen.append)
        return conn

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", tracing)
        db.list_services()
    return [s for s in seen if "FROM service_dependencies" in s]


def test_the_dependency_edges_are_read_once_and_only_while_something_is_in_maintenance(chain, monkeypatch):
    assert _edge_queries(monkeypatch) == []
    _maintain(chain["db"])
    assert len(_edge_queries(monkeypatch)) == 1


# ---------------------------------------------------------------------------
# It is display only
# ---------------------------------------------------------------------------
def test_impact_changes_no_status_and_not_the_overall_status(chain):
    before = {s["name"]: (s["status"], s["checked_status"]) for s in db.list_services()}
    overall_before = compute_overall_status([s for s in db.list_services() if s["name"] != "Database"])
    _maintain(chain["db"])
    after = {s["name"]: (s["status"], s["checked_status"]) for s in db.list_services()}
    for name in ("Api", "App", "Loner"):
        assert after[name] == before[name] == ("operational", "operational")
    assert after["Database"] == ("maintenance", "operational")
    # The overall status is what the services themselves say; nothing impacted moved it.
    assert compute_overall_status(db.list_services()) == "maintenance"
    assert compute_overall_status([s for s in db.list_services() if s["name"] != "Database"]) == overall_before


def test_an_impacted_service_still_opens_incidents_and_is_not_held_back(chain):
    _maintain(chain["db"])
    api = db.get_service(chain["api"])
    assert api["impacted_by_maintenance"] and not api["in_maintenance"]
    assert health_module._holds_back_incidents(api) is False
    assert health_module._holds_back_incidents(db.get_service(chain["db"])) is True


def test_the_health_loop_ignores_the_impact_keys(chain):
    import inspect
    source = inspect.getsource(health_module)
    assert "impacted_by" not in source


# ---------------------------------------------------------------------------
# Public output
# ---------------------------------------------------------------------------
def _page(client):
    return client.get("/").data.decode()


def test_the_public_card_says_may_be_disrupted_with_names_when_dependencies_are_public(client, chain):
    api = db.get_service(chain["api"])
    db.update_service(chain["api"], {**api, "show_dependencies_public": 1})
    _maintain(chain["db"])
    html = _page(client)
    assert "May be disrupted: maintenance on Database" in html


def test_without_public_dependencies_the_card_says_so_without_the_names(client, chain):
    _maintain(chain["db"])
    html = _page(client)
    assert html.count("May be disrupted by maintenance") == 2     # Api and App
    assert "May be disrupted: maintenance on" not in html


def test_a_service_nobody_depends_on_has_no_pill(client, isolated_db):
    _svc("Alone")
    assert "May be disrupted" not in _page(client)


def test_the_pill_has_its_own_colour_in_both_themes():
    css = open("static/css/style.css", encoding="utf-8").read()
    assert css.count("--impacted:") == 2 and css.count("--impacted-dim:") == 2
    import re
    colours = {name: re.findall(rf"--{name}: (#[0-9a-f]+);", css) for name in ("impacted", "maint", "warn", "crit", "ok")}
    for other in ("maint", "warn", "crit", "ok"):
        assert not set(colours["impacted"]) & set(colours[other])


def test_the_kiosk_services_view_carries_the_same_marker(client, chain):
    db.set_setting("kiosk_enabled", "1")
    _maintain(chain["db"])
    html = client.get("/kiosk/views").data.decode()
    assert html.count("kiosk-tile__impact") == 2 and "May be disrupted by maintenance" in html
    assert "kiosk-tile maint" in html     # the service in maintenance keeps its own colour


def test_api_status_publishes_the_flag_and_hides_the_names_unless_dependencies_are_public(client, chain):
    api = db.get_service(chain["api"])
    db.update_service(chain["api"], {**api, "show_dependencies_public": 1})
    _maintain(chain["db"])
    services = {s["name"]: s for s in json.loads(client.get("/api/status").data)["services"]}
    assert services["Api"]["impacted_by_maintenance"] is True and services["Api"]["impacted_by"] == ["Database"]
    assert services["App"]["impacted_by_maintenance"] is True and services["App"]["impacted_by"] == []
    assert services["Loner"]["impacted_by_maintenance"] is False and services["Loner"]["impacted_by"] == []
    assert services["Api"]["status"] == "operational"
    assert services["Database"]["status"] == "maintenance"


def test_enrichment_masks_names_only_in_the_public_copy(chain):
    api = db.get_service(chain["api"])
    db.update_service(chain["api"], {**api, "show_dependencies_public": 0})
    _maintain(chain["db"])
    rows = db.list_services()
    assert next(s for s in rows if s["name"] == "Api")["impacted_by"] == ["Database"]
    public = _enrich_services(rows)
    assert next(s for s in public if s["name"] == "Api")["impacted_by"] == []
    assert next(s for s in public if s["name"] == "Api")["impacted_by_maintenance"] is True
