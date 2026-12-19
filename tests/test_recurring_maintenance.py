"""Recurring maintenance: schedules that the scheduled task turns into ordinary windows.

2026-12-19 is a Saturday (weekday 5), which the date arithmetic below relies on."""

import re
from datetime import datetime, timezone

import pytest
from test_maintenance_machine import LOGIN, _svc, machines  # noqa: F401  (fixture)

import db
import recurring_maintenance as rm
import scheduler

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)   # Saturday noon


def _schedule(weekdays="6", start="02:00", minutes=90, target="vm:Media", service_ids=(), **extra):
    data = {"title": "Weekly reboot", "weekdays": weekdays, "start_time": start,
            "duration_minutes": str(minutes), "target": target, "include_vms": "1", **extra}
    return db.create_maintenance_schedule(data, list(service_ids))


def _windows(sid):
    return [w for w in db.list_maintenance_windows() if w["schedule_id"] == sid]


def _starts(sid):
    return sorted(w["starts_at"] for w in _windows(sid))


# ---------------------------------------------------------------------------
# The date arithmetic
# ---------------------------------------------------------------------------
def _occ(weekdays, start, after=NOW, days=7):
    from datetime import timedelta
    schedule = {"weekdays": weekdays, "start_time": start}
    return [o.strftime("%Y-%m-%d %H:%M") for o in rm.occurrences(schedule, after, after + timedelta(days=days))]


def test_a_weekday_means_monday_is_zero_and_sunday_is_six():
    assert _occ("6", "02:00") == ["2026-12-20 02:00"]            # the next Sunday
    assert _occ("0", "02:00") == ["2026-12-21 02:00"]            # Monday
    assert _occ("0,6", "02:00") == ["2026-12-20 02:00", "2026-12-21 02:00"]


def test_today_counts_only_when_its_time_is_still_ahead():
    assert _occ("5", "13:00") == ["2026-12-19 13:00"]            # later today; next week is past the horizon
    assert _occ("5", "11:59") == ["2026-12-26 11:59"]            # already past today: next week
    assert _occ("5", "12:00") == ["2026-12-26 12:00"]            # "after" is exclusive


def test_the_horizon_includes_its_end():
    assert _occ("5", "12:00", days=7) == ["2026-12-26 12:00"]
    assert _occ("5", "12:00", days=6) == []


def test_every_day_gives_seven_occurrences_in_a_week():
    assert len(_occ("0,1,2,3,4,5,6", "05:30")) == 7


def test_the_time_is_utc_whatever_the_clock_says():
    from datetime import timedelta
    late = datetime(2026, 12, 19, 23, 30, tzinfo=timezone(timedelta(hours=-5)))   # 04:30 UTC Sunday
    assert _occ("6", "02:00", after=late) == ["2026-12-27 02:00"]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("weekdays", ["", "7", "-1", "x", "1,9"])
def test_bad_weekdays_are_refused(machines, weekdays):
    with pytest.raises(ValueError):
        _schedule(weekdays=weekdays)


@pytest.mark.parametrize("start", ["", "25:00", "2:75", "noon", "02-00"])
def test_a_bad_start_time_is_refused(machines, start):
    with pytest.raises(ValueError, match="start time"):
        _schedule(start=start)


@pytest.mark.parametrize("minutes", ["0", "-5", "abc", "", "10081"])
def test_a_bad_duration_is_refused(machines, minutes):
    with pytest.raises(ValueError, match="duration"):
        _schedule(minutes=minutes)


def test_a_schedule_needs_something_to_cover(machines):
    with pytest.raises(ValueError, match="Nothing runs on VM: Empty yet"):
        _schedule(target="vm:Empty")
    with pytest.raises(ValueError):
        _schedule(target="")
    assert db.list_maintenance_schedules() == []


def test_weekdays_are_normalised(machines):
    sid = _schedule(weekdays=["6", "0", "6"])
    schedule = db.get_maintenance_schedule(sid)
    assert schedule["weekdays"] == "0,6" and schedule["weekday_labels"] == "Mon, Sun"


# ---------------------------------------------------------------------------
# Materialising
# ---------------------------------------------------------------------------
def test_the_coming_week_becomes_ordinary_windows(machines):
    sid = _schedule(weekdays="0,6")
    created, unresolved = rm.materialise_schedule(sid, NOW)
    assert (created, unresolved) == (2, 0)
    assert _starts(sid) == ["2026-12-20T02:00", "2026-12-21T02:00"]
    window = _windows(sid)[0]
    assert window["ends_at"] in ("2026-12-20T03:30", "2026-12-21T03:30")
    assert window["title"] == "Weekly reboot" and window["target"] == "vm:Media"
    assert window["service_names"] == "Sonarr, Radarr"           # resolved like any machine window
    assert window["applied"] == 0 and window["schedule_id"] == sid


def test_a_window_made_by_a_schedule_is_an_ordinary_window_in_every_other_way(machines):
    sid = _schedule(weekdays="6", service_ids=[machines["loose"]])
    rm.materialise_schedule(sid, NOW)
    window = _windows(sid)[0]
    assert window["explicit_service_ids"] == [machines["loose"]]
    db.update_maintenance_window(window["id"], {"title": "Renamed", "starts_at": window["starts_at"],
                                                "ends_at": window["ends_at"]})
    assert db.get_maintenance_window(window["id"])["title"] == "Renamed"
    db.delete_maintenance_window(window["id"])
    assert _windows(sid) == []


def test_running_it_again_or_restarting_never_duplicates(machines):
    sid = _schedule(weekdays="0,6")
    rm.materialise_schedule(sid, NOW)
    assert rm.materialise_schedule(sid, NOW) == (0, 0)
    db.init_db()
    db.init_db()
    assert rm.materialise_schedule(sid, NOW) == (0, 0)
    assert len(_windows(sid)) == 2


def test_the_database_itself_refuses_a_second_window_for_one_occurrence(machines):
    sid = _schedule(weekdays="6")
    rm.materialise_schedule(sid, NOW)
    window = _windows(sid)[0]
    again = db.create_maintenance_window(
        {"title": "x", "starts_at": window["starts_at"], "ends_at": window["ends_at"], "target": "vm:Media"},
        [], schedule_id=sid)
    assert again is None and len(_windows(sid)) == 1
    # Windows made by hand with the same start are not constrained by it.
    db.create_maintenance_window({"title": "a", "starts_at": window["starts_at"],
                                  "ends_at": window["ends_at"], "target": "vm:Media"}, [])
    db.create_maintenance_window({"title": "b", "starts_at": window["starts_at"],
                                  "ends_at": window["ends_at"], "target": "vm:Media"}, [])


def test_a_disabled_schedule_makes_nothing(machines):
    sid = _schedule(weekdays="6", enabled="0")
    assert rm.materialise_schedule(sid, NOW) == (0, 0) and _windows(sid) == []


def test_an_occurrence_whose_machine_has_nothing_on_it_is_counted_not_made(machines):
    sid = _schedule(weekdays="6", target="vm:Other")
    other = db.get_service(machines["other"])
    db.update_service(other["id"], {**other, "run_target": ""})
    assert rm.materialise_schedule(sid, NOW) == (0, 1)
    assert _windows(sid) == []


def test_services_mapped_later_are_covered_without_remaking_the_windows(machines):
    sid = _schedule(weekdays="6", target="vm:Media")
    rm.materialise_schedule(sid, NOW)
    late = _svc("Bazarr", "vm:Media", 9)
    assert "Bazarr" in _windows(sid)[0]["service_names"]
    assert late


# ---------------------------------------------------------------------------
# Skipping
# ---------------------------------------------------------------------------
def test_skipping_deletes_the_next_window_and_it_never_comes_back(machines):
    sid = _schedule(weekdays="0,6")
    rm.materialise_schedule(sid, NOW)
    assert rm.skip_next(sid, NOW) == "2026-12-20T02:00"
    assert _starts(sid) == ["2026-12-21T02:00"]
    assert rm.materialise_schedule(sid, NOW) == (0, 0)
    assert _starts(sid) == ["2026-12-21T02:00"]
    # The next skip is the one after.
    assert rm.skip_next(sid, NOW) == "2026-12-21T02:00"
    assert _windows(sid) == []


def test_skipping_before_the_window_was_made_still_sticks(machines):
    sid = _schedule(weekdays="6")
    assert rm.skip_next(sid, NOW) == "2026-12-20T02:00"
    assert rm.materialise_schedule(sid, NOW) == (0, 0) and _windows(sid) == []
    later = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    assert rm.materialise_schedule(sid, later) == (1, 0)         # the Sunday after that
    assert _starts(sid) == ["2026-12-27T02:00"]


def test_the_next_occurrence_shown_skips_over_skipped_ones(machines):
    sid = _schedule(weekdays="0,6")
    schedule = db.get_maintenance_schedule(sid)
    assert rm.next_occurrence(schedule, NOW).strftime("%Y-%m-%d") == "2026-12-20"
    rm.skip_next(sid, NOW)
    assert rm.next_occurrence(schedule, NOW).strftime("%Y-%m-%d") == "2026-12-21"


def test_a_window_already_in_progress_is_never_deleted_by_a_skip(machines):
    sid = _schedule(weekdays="6")
    rm.materialise_schedule(sid, NOW)
    window = _windows(sid)[0]
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET applied=1 WHERE id=?", (window["id"],))
    conn.commit()
    conn.close()
    assert db.add_schedule_skip(sid, window["starts_at"]) is False
    assert len(_windows(sid)) == 1


def test_old_skips_are_forgotten(machines):
    sid = _schedule(weekdays="6")
    db.add_schedule_skip(sid, "2026-01-01T02:00")
    rm.materialise_schedule(sid, NOW)
    assert db.schedule_skips(sid) == set()


def test_nothing_to_skip_without_weekdays_left(machines):
    assert rm.skip_next(99999, NOW) is None


# ---------------------------------------------------------------------------
# Editing, switching off, deleting
# ---------------------------------------------------------------------------
def test_editing_replaces_the_windows_that_have_not_started_and_only_those(machines):
    sid = _schedule(weekdays="0,6")
    rm.materialise_schedule(sid, NOW)
    started, future = sorted(_windows(sid), key=lambda w: w["starts_at"])
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET applied=1 WHERE id=?", (started["id"],))   # "in progress"
    conn.commit()
    conn.close()
    db.update_maintenance_schedule(sid, {"title": "New", "weekdays": "1", "start_time": "05:00",
                                         "duration_minutes": "30", "target": "vm:Media", "include_vms": "1"}, [])
    rm.rematerialise_schedule(sid, NOW)
    assert _starts(sid) == ["2026-12-20T02:00", "2026-12-22T05:00"]      # the started one stays
    assert future["id"] not in {w["id"] for w in _windows(sid)}
    assert db.get_maintenance_window(started["id"])["title"] == "Weekly reboot"


def test_an_ended_window_is_history_and_survives_everything(machines):
    sid = _schedule(weekdays="6")
    past = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    rm.materialise_schedule(sid, past)
    db.process_maintenance_windows()                      # 2026 is "now": the old ones start and end
    assert all(w["ended"] for w in _windows(sid))
    count = len(_windows(sid))
    rm.rematerialise_schedule(sid, NOW)
    db.delete_maintenance_schedule(sid)
    assert len([w for w in db.list_maintenance_windows() if w["schedule_id"] == sid]) == count
    assert db.get_maintenance_schedule(sid) is None


def test_deleting_a_schedule_removes_its_windows_that_have_not_started(machines):
    sid = _schedule(weekdays="0,6")
    rm.materialise_schedule(sid, NOW)
    db.delete_maintenance_schedule(sid)
    assert _windows(sid) == [] and db.list_maintenance_schedules() == []
    conn = db.get_db()
    assert conn.execute("SELECT COUNT(*) FROM maintenance_schedule_services").fetchone()[0] == 0
    conn.close()


def test_switching_off_removes_the_coming_windows_and_switching_on_makes_them(machines):
    sid = _schedule(weekdays="0,6")
    rm.materialise_schedule(sid, NOW)
    db.set_maintenance_schedule_enabled(sid, False)
    rm.rematerialise_schedule(sid, NOW)
    assert _windows(sid) == []
    db.set_maintenance_schedule_enabled(sid, True)
    rm.rematerialise_schedule(sid, NOW)
    assert len(_windows(sid)) == 2


# ---------------------------------------------------------------------------
# The task
# ---------------------------------------------------------------------------
def test_it_is_a_registered_scheduled_task_not_a_loop():
    task = scheduler.get_task(rm.TASK_NAME)
    assert task is not None and task.run is rm.run_task


def test_the_task_skips_when_nothing_is_switched_on(machines):
    with pytest.raises(scheduler.TaskSkipped):
        rm.run_task()
    _schedule(weekdays="6", enabled="0")
    with pytest.raises(scheduler.TaskSkipped):
        rm.run_task()


def test_the_task_makes_the_windows_of_every_enabled_schedule(machines):
    a, b = _schedule(weekdays="0,1,2,3,4,5,6"), _schedule(weekdays="0,1,2,3,4,5,6", target="vm:Other")
    message = rm.run_task()
    assert "2 recurring schedule(s)" in message
    assert len(_windows(a)) >= 6 and len(_windows(b)) >= 6
    assert "0 window(s) made" in rm.run_task()                 # a second run adds nothing


def test_the_task_says_when_a_machine_has_nothing_on_it(machines):
    sid = _schedule(weekdays="0,1,2,3,4,5,6", target="vm:Other")
    other = db.get_service(machines["other"])
    db.update_service(other["id"], {**other, "run_target": ""})
    assert "nothing runs on their machine yet" in rm.run_task()
    assert sid


def test_the_task_runs_through_the_scheduler(machines):
    _schedule(weekdays="0,1,2,3,4,5,6")
    status, message = scheduler.run_task(rm.TASK_NAME)
    assert status == "success" and "window(s) made" in message
    assert scheduler.run_task(rm.TASK_NAME)[0] == "success"       # and again: nothing new, still fine


# ---------------------------------------------------------------------------
# The admin pages
# ---------------------------------------------------------------------------
@pytest.fixture
def admin(client, machines):
    client.post("/admin/login", data=LOGIN)
    return client


def _post_schedule(client, url="/admin/maintenance/schedules/new", **fields):
    data = {"title": "Weekly reboot", "weekday": ["0", "6"], "start_time": "02:00",
            "duration_minutes": "90", "target": "vm:Media", "include_vms": "1", "enabled": "1", **fields}
    return client.post(url, data=data)


def test_the_form_says_utc_and_that_daylight_saving_drifts(admin):
    html = admin.get("/admin/maintenance/schedules/new").data.decode()
    assert "UTC" in html and "daylight saving" in html
    assert re.findall(r'name="weekday" value="(\d)"', html) == list("0123456")
    assert 'id="target"' in html and 'checkbox-list__heading">VM: Media<' in html


def test_creating_one_from_the_form_makes_the_coming_windows(admin):
    resp = _post_schedule(admin, weekday=["0", "1", "2", "3", "4", "5", "6"])
    assert resp.status_code == 302
    (schedule,) = db.list_maintenance_schedules()
    assert schedule["title"] == "Weekly reboot" and schedule["target"] == "vm:Media"
    assert len(_windows(schedule["id"])) >= 6


def test_the_form_refuses_bad_input_and_keeps_the_page(admin):
    for bad in ({"weekday": []}, {"start_time": "99:99"}, {"duration_minutes": "0"}, {"title": " "},
                {"target": "vm:Empty"}, {"target": "bogus"}):
        assert _post_schedule(admin, **bad).status_code == 200, bad
    assert _post_schedule(admin, target="", service_id=[]).status_code == 200
    assert db.list_maintenance_schedules() == []


def test_the_list_shows_schedules_with_their_next_occurrence_and_the_controls(admin):
    _post_schedule(admin)
    html = admin.get("/admin/maintenance").data.decode()
    assert "Weekly reboot" in html and "Mon, Sun at 02:00 for 90 min" in html
    assert "Skip next" in html and "/admin/maintenance/schedules/1/edit" in html
    assert re.search(r"<td>\d{4}-\d\d-\d\d 02:00</td>", html)
    assert len(re.findall(r"<div\b", html)) == len(re.findall(r"</div\s*>", html))


def test_editing_through_the_form_replaces_the_windows(admin):
    _post_schedule(admin)
    (schedule,) = db.list_maintenance_schedules()
    before = {w["id"] for w in _windows(schedule["id"])}
    resp = _post_schedule(admin, url=f"/admin/maintenance/schedules/{schedule['id']}/edit",
                          weekday=["3"], start_time="04:15")
    assert resp.status_code == 302
    after = _windows(schedule["id"])
    assert after and not before & {w["id"] for w in after}
    assert all(w["starts_at"].endswith("T04:15") for w in after)
    html = admin.get(f"/admin/maintenance/schedules/{schedule['id']}/edit").data.decode()
    assert 'value="04:15"' in html and 'name="weekday" value="3" checked' in html


def test_toggle_skip_and_delete_routes(admin):
    _post_schedule(admin)
    (schedule,) = db.list_maintenance_schedules()
    sid = schedule["id"]
    first = _starts(sid)[0]
    admin.post(f"/admin/maintenance/schedules/{sid}/skip")
    assert first not in _starts(sid)
    admin.post(f"/admin/maintenance/schedules/{sid}/toggle", data={"enabled": "0"})
    assert db.get_maintenance_schedule(sid)["enabled"] == 0 and _windows(sid) == []
    admin.post(f"/admin/maintenance/schedules/{sid}/toggle", data={"enabled": "1"})
    assert first not in _starts(sid) and _windows(sid)       # the skip is remembered
    admin.post(f"/admin/maintenance/schedules/{sid}/delete")
    assert db.list_maintenance_schedules() == [] and _windows(sid) == []


def test_unknown_ids_flash_instead_of_failing(admin):
    for path in ("edit", "toggle", "skip"):
        method = admin.get if path == "edit" else admin.post
        assert method(f"/admin/maintenance/schedules/999/{path}").status_code == 302
    assert admin.post("/admin/maintenance/schedules/999/delete").status_code == 302


def test_every_schedule_route_needs_a_login(client, machines):
    for method, path in (("get", "/admin/maintenance/schedules/new"), ("post", "/admin/maintenance/schedules/new"),
                         ("post", "/admin/maintenance/schedules/1/toggle"),
                         ("post", "/admin/maintenance/schedules/1/skip"),
                         ("post", "/admin/maintenance/schedules/1/delete")):
        resp = getattr(client, method)(path)
        assert resp.status_code in (302, 401), path
        assert "/admin/login" in resp.headers.get("Location", "/admin/login")
    assert db.list_maintenance_schedules() == []


def test_the_new_page_is_in_the_admin_search():
    import admin_search
    assert any(r["endpoint"] == "admin_maintenance_schedule_new" for r in admin_search.search("recurring"))


def test_an_older_database_gets_the_schedule_columns_and_index(machines):
    conn = db.get_db()
    conn.execute("DROP INDEX IF EXISTS idx_maintenance_windows_schedule")
    conn.execute("ALTER TABLE maintenance_windows DROP COLUMN schedule_id")
    conn.commit()
    conn.close()
    db.init_db()
    sid = _schedule(weekdays="6")
    rm.materialise_schedule(sid, NOW)
    assert len(_windows(sid)) == 1
