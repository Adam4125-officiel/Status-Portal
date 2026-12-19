"""Recurring maintenance: a schedule ("every Sunday 02:00 UTC for 90 minutes, on VM Media")
that the portal turns into ordinary maintenance windows ahead of time.

A schedule is a template and nothing else. Every occurrence starting within the next
HORIZON_DAYS is *materialised* as a normal window (db.create_maintenance_window(...,
schedule_id=...)) by a scheduled task, so the whole existing machinery - the health loop
applying and ending it, the notifications, the public page, extending it, progress updates -
works on it unchanged, and a window can be edited or deleted by hand like any other.

Restarts and overlapping runs never duplicate one: windows are unique on
(schedule_id, starts_at) and the insert ignores a conflict. Times are UTC, stored in the
form the window form writes ("YYYY-MM-DDTHH:MM"), which is also what makes that key
stable. A fixed UTC time drifts an hour against local time when daylight saving changes;
the form says so.

This module deliberately does not call health._process_maintenance_and_notify() from the
task's thread: the health loop applies windows every cycle anyway, and two threads
applying the same window could announce it twice."""
import logging
from datetime import datetime, timedelta, timezone

import db
import scheduler

_logger = logging.getLogger("recurring_maintenance")

HORIZON_DAYS = 7
TASK_NAME = "recurring_maintenance"
STORED_FORMAT = "%Y-%m-%dT%H:%M"


def _stamp(moment):
    return moment.strftime(STORED_FORMAT)


def occurrences(schedule, after, until):
    """The start times (UTC datetimes) of a schedule's occurrences with after < start <= until,
    in order. Pure date arithmetic: it knows nothing about windows or skips."""
    weekdays = set(db.schedule_weekday_list(schedule))
    hour, minute = (int(part) for part in schedule["start_time"].split(":"))
    found = []
    day = after.astimezone(timezone.utc).date() - timedelta(days=1)
    while day <= until.astimezone(timezone.utc).date():
        start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)
        if day.weekday() in weekdays and after < start <= until:
            found.append(start)
        day += timedelta(days=1)
    return found


def next_occurrence(schedule, now=None, skips=None):
    """The next occurrence that has not started and was not skipped, or None (a schedule
    with no weekdays left, which validation prevents)."""
    now = now or datetime.now(timezone.utc)
    skips = db.schedule_skips(schedule["id"]) if skips is None else skips
    for start in occurrences(schedule, now, now + timedelta(days=HORIZON_DAYS * 2)):
        if _stamp(start) not in skips:
            return start
    return None


def materialise_schedule(schedule_id, now=None):
    """Makes the window for every occurrence of an enabled schedule starting in the next
    HORIZON_DAYS that does not have one yet and was not skipped. Returns (created,
    unresolved): how many windows were made, and how many occurrences could not be
    because the schedule's machine has nothing mapped to it (and it names no service)."""
    schedule = db.get_maintenance_schedule(schedule_id)
    if not schedule or not schedule["enabled"]:
        return 0, 0
    now = now or datetime.now(timezone.utc)
    skips = db.schedule_skips(schedule_id)
    db.prune_schedule_skips(schedule_id, _stamp(now - timedelta(days=1)))
    created = unresolved = 0
    for start in occurrences(schedule, now, now + timedelta(days=HORIZON_DAYS)):
        if _stamp(start) in skips:
            continue
        data = {"title": schedule["title"], "description": schedule["description"],
                "starts_at": _stamp(start),
                "ends_at": _stamp(start + timedelta(minutes=schedule["duration_minutes"])),
                "target": schedule["target"] or "", "include_vms": str(schedule["include_vms"])}
        try:
            new_id = db.create_maintenance_window(data, schedule["explicit_service_ids"],
                                                  schedule_id=schedule_id)
        except ValueError:
            unresolved += 1
            continue
        created += 1 if new_id else 0
    return created, unresolved


def rematerialise_schedule(schedule_id, now=None):
    """After a schedule was edited or switched off: forget the windows it made that have not
    started, then make them again from the new definition (nothing, when it is off).
    Applied and ended windows are history and are not touched."""
    db.delete_future_schedule_windows(schedule_id)
    return materialise_schedule(schedule_id, now)


def skip_next(schedule_id, now=None):
    """Skips the next occurrence that has not started: its window (if the task already made
    it) is deleted and the occurrence is remembered, so it is never made again. Returns the
    skipped start as a stored-format string, or None when there is nothing left to skip."""
    schedule = db.get_maintenance_schedule(schedule_id)
    if not schedule:
        return None
    start = next_occurrence(schedule, now)
    if start is None:
        return None
    db.add_schedule_skip(schedule_id, _stamp(start))
    return _stamp(start)


def run_task():
    """The scheduled task: materialise every enabled schedule's coming occurrences."""
    schedules = [s for s in db.list_maintenance_schedules() if s["enabled"]]
    if not schedules:
        raise scheduler.TaskSkipped("No recurring maintenance is switched on.")
    created = unresolved = 0
    for schedule in schedules:
        made, missed = materialise_schedule(schedule["id"])
        created += made
        unresolved += missed
    message = f"{len(schedules)} recurring schedule(s) checked, {created} window(s) made."
    if unresolved:
        message += f" {unresolved} occurrence(s) skipped: nothing runs on their machine yet."
    return message


scheduler.register(
    TASK_NAME,
    "Make recurring maintenance windows",
    f"Turns each recurring maintenance schedule (Maintenance > Recurring) into ordinary "
    f"maintenance windows for the occurrences in the next {HORIZON_DAYS} days. Safe to run "
    f"any time: an occurrence that already has its window is left alone, and one you skipped "
    f"is never made.",
    run_task,
    default_interval_minutes=360,
)
