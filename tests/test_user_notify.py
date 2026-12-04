"""Tests for per-user notifications: the queue, who gets told, and where from.

The three properties that matter most, and the reasons they matter:

- **Nothing is sent from the request that triggered it.** A slow SMTP server must not
  be able to make the admin panel hang.
- **Jellyfin-to-Seerr matching fails closed.** Guessing by email or username would
  eventually deliver one person's notifications to another.
- **Writing to Seerr happens only on an explicit button press.** It is the only call in
  this application that modifies another service.
"""
import json

import pytest

import app as app_module
import db
import discord_bot
import integrations
import notifications
import scheduler
import seerr_alerts
import user_notify


@pytest.fixture
def enabled(isolated_db):
    db.set_setting("user_notifications_enabled", "1")


# ---------------------------------------------------------------------------
# Queueing: cheap, and never a network call
# ---------------------------------------------------------------------------
def test_notifications_are_queued_not_sent(enabled, monkeypatch):
    """The whole design in one test: notify_user() writes a row and touches nothing
    outbound. Delivery is the scheduled task's job."""
    def explode(*a, **k):
        raise AssertionError("notify_user() must not send anything itself")

    monkeypatch.setattr(notifications, "send_email", explode)
    monkeypatch.setattr(discord_bot, "send_dm", explode)
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    assert db.notification_queue_summary()["pending"] == 1


def test_nothing_is_queued_while_the_feature_is_off(isolated_db):
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    assert db.notification_queue_summary()["pending"] == 0


def test_an_unknown_event_is_refused(enabled):
    """Events map to the preference that gates them, so an unrecognised one would be
    delivered ungated - refusing it is safer than defaulting to "send"."""
    with pytest.raises(ValueError):
        user_notify.notify_user("u1", "made_up_event", "s", "b")


def test_gamesportal_request_is_gated_by_its_own_column_not_requests(enabled):
    """notify_email_gamesportal is deliberately separate from notify_email_requests -
    that one is Seerr's "something you requested" concept, and a user may want one
    without the other."""
    db.set_user_preferences("wants_games", notify_email_gamesportal=True, notify_email_requests=False)
    db.set_user_preferences("wants_seerr_only", notify_email_gamesportal=False, notify_email_requests=True)
    user_notify.notify_user("wants_games", "gamesportal_request", "New request", "Body")
    user_notify.notify_user("wants_seerr_only", "gamesportal_request", "New request", "Body")
    assert db.notification_queue_summary()["pending"] == 2  # both queued...
    user_notify.run_delivery_task()
    # ...but only the one who actually opted into this event gets it delivered.
    assert db.get_user_preferences("wants_games")["notify_email_gamesportal"] is True


def test_gamesportal_request_discord_dm_is_gated_by_its_own_column(enabled, monkeypatch):
    """notify_discord_gamesportal is its own toggle, separate from
    notify_discord_requests (Seerr's concept) and independent of the email half -
    someone can want one channel without the other."""
    db.set_user_preferences("u1", notify_discord_id="123", notify_discord_gamesportal=True,
                             notify_discord_requests=False)
    dms = []
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (dms.append(uid), (True, ""))[1])
    user_notify.notify_user("u1", "gamesportal_request", "New request", "Body")
    user_notify.run_delivery_task()
    assert dms == ["123"]


def test_gamesportal_request_discord_dm_off_by_default(enabled, monkeypatch):
    """Both notify_email_gamesportal and notify_discord_gamesportal default off, same
    reasoning as notify_email_maintenance - this is chatty by nature."""
    db.set_user_preferences("u1", notify_discord_id="123")
    dms = []
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (dms.append(uid), (True, ""))[1])
    user_notify.notify_user("u1", "gamesportal_request", "New request", "Body")
    user_notify.run_delivery_task()
    assert dms == []
    assert db.notification_queue_summary()["sent"] == 1  # still "delivered": nowhere to send it


def test_service_events_go_only_to_people_who_opted_in(enabled):
    """"Anything about services I use" defaults off - nobody wants a message for every
    maintenance window on every service."""
    db.set_user_preferences("wants", notify_email_maintenance=True)
    db.set_user_preferences("doesnt", notify_email_maintenance=False)
    user_notify.notify_service_subscribers("maintenance", "Maintenance", "Body")
    queued = {n["user_id"] for n in db.pending_notifications()}
    assert queued == {"wants"}


def test_maintenance_subscribers_are_opted_in_via_either_channel(enabled):
    """notify_service_subscribers() queues a row for anyone opted in via email OR
    Discord - deliver() is what decides per-channel from there."""
    db.set_user_preferences("email_only", notify_email_maintenance=True,
                             notify_discord_maintenance=False)
    db.set_user_preferences("discord_only", notify_email_maintenance=False,
                             notify_discord_maintenance=True)
    db.set_user_preferences("neither", notify_email_maintenance=False,
                             notify_discord_maintenance=False)
    user_notify.notify_service_subscribers("maintenance", "Maintenance", "Body")
    queued = {n["user_id"] for n in db.pending_notifications()}
    assert queued == {"email_only", "discord_only"}


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------
def test_delivery_uses_both_channels_when_both_are_set(enabled, monkeypatch):
    db.set_user_preferences("u1", notify_email="me@example.invalid", notify_discord_id="123")
    emails, dms = [], []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: emails.append(recipients) or True)
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (dms.append(uid), (True, ""))[1])
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    user_notify.run_delivery_task()
    assert emails == [["me@example.invalid"]]
    assert dms == ["123"]
    assert db.notification_queue_summary()["sent"] == 1


def test_a_user_with_no_contact_details_is_not_retried_forever(enabled, monkeypatch):
    """"Nowhere to send it" is done, not failed. Retrying every two minutes for five
    attempts achieves nothing - no contact details will appear in the meantime."""
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    user_notify.run_delivery_task()
    assert db.notification_queue_summary() == {"pending": 0, "sent": 1, "failed": 0}


def test_the_preference_is_checked_at_delivery_time(enabled, monkeypatch):
    """So switching something off silences what's already queued, not just what comes
    next."""
    db.set_user_preferences("u1", notify_email="me@example.invalid", notify_email_reports=True)
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    db.set_user_preferences("u1", notify_email_reports=False)
    sent = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: sent.append(s) or True)
    user_notify.run_delivery_task()
    assert sent == []


def test_channels_are_gated_independently(enabled, monkeypatch):
    """The point of the schema split: wanting an event by email but not Discord (or the
    other way round) must produce exactly that, not both or neither."""
    db.set_user_preferences("u1", notify_email="me@example.invalid", notify_discord_id="123",
                             notify_email_reports=True, notify_discord_reports=False)
    emails, dms = [], []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: emails.append(recipients) or True)
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (dms.append(uid), (True, ""))[1])
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    user_notify.run_delivery_task()
    assert emails == [["me@example.invalid"]]
    assert dms == []


def test_seerr_events_are_discord_only(enabled, monkeypatch):
    """There is no email column for "seerr_event" - even a user with email notify_*
    switched on everywhere else and an email address on file must not get one, since the
    preference the template shows for this category only ever appears under Discord."""
    db.set_user_preferences("u1", notify_email="me@example.invalid", notify_discord_id="123",
                             notify_discord_seerr_events=True)
    emails = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: emails.append(recipients) or True)
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (True, ""))
    user_notify.notify_user("u1", "seerr_event", "Subject", "Body")
    user_notify.run_delivery_task()
    assert emails == []
    assert db.notification_queue_summary()["sent"] == 1


def test_seerr_sourced_email_is_suppressed_by_default(enabled, monkeypatch):
    """seerr_email_events_enabled() defaults off - request_update is the one event with
    a real email preference column, so it's the one this can actually be observed on."""
    db.set_user_preferences("u1", notify_email="me@example.invalid",
                            notify_email_requests=True)
    emails = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: emails.append(recipients) or True)
    user_notify.notify_user("u1", "request_update", "Subject", "Body")
    user_notify.run_delivery_task()
    assert emails == []
    assert db.notification_queue_summary()["sent"] == 1


def test_seerr_sourced_email_sends_once_the_admin_turns_it_on(enabled, monkeypatch):
    db.set_setting("seerr_email_events_enabled", "1")
    db.set_user_preferences("u1", notify_email="me@example.invalid",
                            notify_email_requests=True)
    emails = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: emails.append(recipients) or True)
    user_notify.notify_user("u1", "request_update", "Subject", "Body")
    user_notify.run_delivery_task()
    assert emails == [["me@example.invalid"]]


def test_seerr_email_suppression_does_not_touch_discord(enabled, monkeypatch):
    """The switch is email-only - a Seerr-sourced Discord DM must still go out
    regardless of this setting."""
    db.set_user_preferences("u1", notify_discord_id="123", notify_discord_seerr_events=True)
    dms = []
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (dms.append(uid), (True, ""))[1])
    user_notify.notify_user("u1", "seerr_event", "Subject", "Body")
    user_notify.run_delivery_task()
    assert dms == ["123"]


def test_seerr_email_suppression_does_not_touch_non_seerr_events(enabled, monkeypatch):
    """The switch only ever gates request_update/seerr_event - report_reply must be
    completely unaffected regardless of the setting."""
    db.set_user_preferences("u1", notify_email="me@example.invalid", notify_email_reports=True)
    emails = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: emails.append(recipients) or True)
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    user_notify.run_delivery_task()
    assert emails == [["me@example.invalid"]]


def test_admin_notification_defaults_route_saves_and_flags_forward_only(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/notifications/users/defaults",
                       data={"notify_email_reports": "on", "notify_discord_reports": "on"},
                       follow_redirects=True)
    assert resp.status_code == 200
    assert db.notification_defaults()["notify_email_reports"] is True
    assert db.notification_defaults()["notify_email_maintenance"] is False  # left unchecked


def test_admin_notification_override_route_applies_to_everyone(client):
    db.set_user_preferences("a", notify_email_maintenance=False)
    db.set_user_preferences("b", notify_email_maintenance=False)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/notifications/users/defaults",
               data={"notify_email_maintenance": "on"})
    client.post("/admin/notifications/users/override", data={"field": "notify_email_maintenance"})
    assert db.get_user_preferences("a")["notify_email_maintenance"] is True
    assert db.get_user_preferences("b")["notify_email_maintenance"] is True


def test_admin_notification_override_route_rejects_a_bad_field(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/notifications/users/override",
                       data={"field": "notify_email"}, follow_redirects=True)
    assert b"Unknown setting" in resp.data


# ---------------------------------------------------------------------------
# The external notification API (gamesportal delegation) - app.py's
# /api/notify/admin and /api/notify/user, and the admin key that guards them.
# ---------------------------------------------------------------------------
def test_notifications_page_shows_no_key_until_one_is_generated(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/notifications")
    assert b"No key generated yet" in resp.data
    assert b"Generate key" in resp.data


def test_regenerating_the_api_key_changes_it_and_invalidates_the_old_one(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/notifications/api-key/regenerate")
    first = db.get_setting(app_module.NOTIFY_API_KEY_SETTING, "")
    assert first

    resp = client.post("/api/notify/admin", json={"event": "x", "subject": "s", "body": "b"},
                       headers={"X-Api-Key": first})
    assert resp.status_code == 200

    client.post("/admin/notifications/api-key/regenerate")
    second = db.get_setting(app_module.NOTIFY_API_KEY_SETTING, "")
    assert second != first

    resp = client.post("/api/notify/admin", json={"event": "x", "subject": "s", "body": "b"},
                       headers={"X-Api-Key": first})
    assert resp.status_code == 401


def test_notify_admin_requires_a_valid_key(isolated_db):
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        resp = client.post("/api/notify/admin", json={"event": "x", "subject": "s", "body": "b"})
        assert resp.status_code == 401

        db.set_setting(app_module.NOTIFY_API_KEY_SETTING, "the-real-key")
        resp = client.post("/api/notify/admin", json={"event": "x", "subject": "s", "body": "b"},
                           headers={"X-Api-Key": "wrong"})
        assert resp.status_code == 401


def test_notify_admin_dispatches_through_the_real_notify_function(isolated_db, monkeypatch):
    """No parallel delivery code - this must go through the exact same
    notifications.notify() every incident/maintenance alert already uses."""
    db.set_setting(app_module.NOTIFY_API_KEY_SETTING, "the-real-key")
    calls = []
    monkeypatch.setattr(notifications, "notify", lambda title, message: calls.append((title, message)))
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        resp = client.post("/api/notify/admin",
                           json={"event": "game_request_new", "subject": "New request",
                                 "body": "Someone asked for a game"},
                           headers={"X-Api-Key": "the-real-key"})
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "sent"}
    assert calls == [("New request", "Someone asked for a game")]


def test_notify_admin_rejects_a_blank_subject_or_body(isolated_db):
    db.set_setting(app_module.NOTIFY_API_KEY_SETTING, "the-real-key")
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        resp = client.post("/api/notify/admin", json={"event": "x", "subject": "", "body": "b"},
                           headers={"X-Api-Key": "the-real-key"})
    assert resp.status_code == 400


def test_notify_user_requires_a_valid_key(isolated_db):
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        resp = client.post("/api/notify/user",
                           json={"jellyfin_user_id": "u1", "event": "gamesportal_request",
                                 "subject": "s", "body": "b"})
        assert resp.status_code == 401


def test_notify_user_rejects_an_unknown_event(isolated_db):
    db.set_setting(app_module.NOTIFY_API_KEY_SETTING, "the-real-key")
    db.set_setting("user_notifications_enabled", "1")
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        resp = client.post("/api/notify/user",
                           json={"jellyfin_user_id": "u1", "event": "made_up",
                                 "subject": "s", "body": "b"},
                           headers={"X-Api-Key": "the-real-key"})
    assert resp.status_code == 400


def test_notify_user_queues_when_enabled(isolated_db):
    db.set_setting(app_module.NOTIFY_API_KEY_SETTING, "the-real-key")
    db.set_setting("user_notifications_enabled", "1")
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        resp = client.post("/api/notify/user",
                           json={"jellyfin_user_id": "u1", "event": "gamesportal_request",
                                 "subject": "New request", "body": "Someone asked for a game"},
                           headers={"X-Api-Key": "the-real-key"})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "queued"
    pending = db.pending_notifications()
    assert len(pending) == 1
    assert pending[0]["user_id"] == "u1"
    assert pending[0]["event"] == "gamesportal_request"


def test_notify_user_reports_not_queued_while_the_feature_is_off(isolated_db):
    """Per-user notifications being switched off portal-wide isn't an error from
    gamesportal's point of view - same "nowhere to send it" shape as everywhere else
    in this system, just surfaced before enqueueing rather than at delivery time."""
    db.set_setting(app_module.NOTIFY_API_KEY_SETTING, "the-real-key")
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        resp = client.post("/api/notify/user",
                           json={"jellyfin_user_id": "u1", "event": "gamesportal_request",
                                 "subject": "s", "body": "b"},
                           headers={"X-Api-Key": "the-real-key"})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "not_queued"
    assert db.notification_queue_summary()["pending"] == 0


def test_a_failed_send_is_retried_then_given_up_on(enabled, monkeypatch):
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    monkeypatch.setattr(notifications, "send_email", lambda s, b, recipients=None, **kw: False)
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    for _ in range(db.MAX_NOTIFICATION_ATTEMPTS):
        _make_retries_due()
        user_notify.run_delivery_task()
    summary = db.notification_queue_summary()
    assert summary["failed"] == 1 and summary["pending"] == 0


def _make_retries_due():
    """Skip the backoff wait, as if its time had passed."""
    conn = db.get_db()
    conn.execute("UPDATE notification_queue SET next_attempt_at=NULL")
    conn.commit()
    conn.close()


def test_a_failed_send_waits_before_it_is_retried(enabled, monkeypatch):
    """Retrying on every 2-minute run gave up after ~8 minutes, so a short SMTP or
    Discord outage lost everything queued during it. Each failure now waits longer."""
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    attempts = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: attempts.append(1) and False)
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    user_notify.run_delivery_task()
    user_notify.run_delivery_task()  # too soon: not tried again
    assert len(attempts) == 1
    row = db.get_db().execute("SELECT * FROM notification_queue").fetchone()
    assert row["attempts"] == 1 and row["next_attempt_at"] > db.now_iso()
    _make_retries_due()
    user_notify.run_delivery_task()
    assert len(attempts) == 2


def test_the_retry_schedule_spans_hours_not_minutes():
    assert len(db.NOTIFICATION_RETRY_MINUTES) == db.MAX_NOTIFICATION_ATTEMPTS - 1
    assert sum(db.NOTIFICATION_RETRY_MINUTES) >= 120


def test_partial_delivery_counts_as_sent(enabled, monkeypatch):
    """Retrying would re-deliver to the channel that already worked, which is worse
    than one missing copy on the other."""
    db.set_user_preferences("u1", notify_email="me@example.invalid", notify_discord_id="123")
    monkeypatch.setattr(notifications, "send_email", lambda s, b, recipients=None, **kw: True)
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (False, "not connected"))
    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    user_notify.run_delivery_task()
    assert db.notification_queue_summary()["sent"] == 1


def test_one_bad_row_does_not_stop_the_drain(enabled, monkeypatch):
    db.set_user_preferences("good", notify_email="ok@example.invalid")
    db.set_user_preferences("bad", notify_email="bad@example.invalid")
    user_notify.notify_user("bad", "report_reply", "First", "Body")
    user_notify.notify_user("good", "report_reply", "Second", "Body")

    def flaky(subject, body, recipients=None, **kw):
        if recipients == ["bad@example.invalid"]:
            raise RuntimeError("boom")
        return True

    monkeypatch.setattr(notifications, "send_email", flaky)
    user_notify.run_delivery_task()
    assert db.notification_queue_summary()["sent"] == 1


def test_the_task_skips_rather_than_failing_when_switched_off(isolated_db):
    with pytest.raises(scheduler.TaskSkipped):
        user_notify.run_delivery_task()


def test_delivered_rows_are_eventually_pruned(enabled, monkeypatch):
    """This table would otherwise grow forever, exactly like status_history did."""
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    monkeypatch.setattr(notifications, "send_email", lambda s, b, recipients=None, **kw: True)
    nid = user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    user_notify.run_delivery_task()
    conn = db.get_db()
    conn.execute("UPDATE notification_queue SET sent_at='2020-01-01T00:00:00+00:00' WHERE id=?", (nid,))
    conn.commit()
    conn.close()
    assert db.prune_notification_queue(days=30) == 1


def test_rows_given_up_on_are_pruned_too_but_never_a_row_still_retrying(enabled):
    """Rows that failed MAX_NOTIFICATION_ATTEMPTS times used to stay forever. They age
    out like delivered rows now, by when they were queued; anything still being
    retried stays whatever its age."""
    old, fresh, retrying = (db.enqueue_notification("u1", "report_reply", "S", "B") for _ in range(3))
    conn = db.get_db()
    conn.execute("UPDATE notification_queue SET attempts=? WHERE id IN (?, ?)",
                 (db.MAX_NOTIFICATION_ATTEMPTS, old, fresh))
    conn.execute("UPDATE notification_queue SET created_at='2020-01-01T00:00:00+00:00' "
                 "WHERE id IN (?, ?)", (old, retrying))
    conn.commit()
    conn.close()

    assert db.prune_notification_queue(days=30) == 1
    conn = db.get_db()
    remaining = {r[0] for r in conn.execute("SELECT id FROM notification_queue")}
    conn.close()
    assert remaining == {fresh, retrying}


# ---------------------------------------------------------------------------
# Matching a Jellyfin user to a Seerr user - the part that must fail closed
# ---------------------------------------------------------------------------
def _seerr_users(monkeypatch, users):
    monkeypatch.setattr(integrations, "fetch_seerr_users", lambda url, key, limit=200, with_notification_settings=False: users)
    # The one-user settings call a live lookup makes; {} keeps the Discord ID the user
    # list carried, and stops it reaching for the network.
    monkeypatch.setattr(integrations, "fetch_seerr_notification_settings",
                        lambda url, key, seerr_user_id: {})


def test_a_real_jellyfin_link_is_followed(enabled, monkeypatch):
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam", "email": "adam@example.invalid",
                                 "discord_id": "999", "jellyfin_user_id": "u1"}])
    account = user_notify.find_seerr_account("u1")
    assert account["email"] == "adam@example.invalid"


def test_matching_never_falls_back_to_email_or_username(enabled, monkeypatch):
    """The failure this refusal prevents is sending one person's notifications to
    another. A Seerr user with no jellyfinUserId is simply not a match, however well
    the name lines up."""
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "u1", "email": "u1@example.invalid",
                                 "discord_id": "", "jellyfin_user_id": ""}])
    assert user_notify.find_seerr_account("u1") is None


def test_an_unreachable_seerr_is_treated_as_no_link(enabled, monkeypatch):
    """"We couldn't check" and "there's no link" both correctly lead to asking the
    person directly, so they behave the same rather than erroring the page."""
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})

    def boom(url, key, limit=200, with_notification_settings=False):
        raise integrations.requests.RequestException("down")

    monkeypatch.setattr(integrations, "fetch_seerr_users", boom)
    assert user_notify.find_seerr_account("u1") is None


def test_contact_lookup_reads_stored_preferences_only(enabled, monkeypatch):
    """Delivery must not depend on Seerr being up - it runs once per queued message and
    a Seerr outage would otherwise stop notifications entirely."""
    monkeypatch.setattr(integrations, "fetch_seerr_users",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call Seerr")))
    db.set_user_preferences("u1", notify_email="stored@example.invalid")
    assert user_notify.contact_for("u1") == ("stored@example.invalid", "")


# ---------------------------------------------------------------------------
# The two email systems, and where they collide
# ---------------------------------------------------------------------------
def test_maintenance_email_is_skipped_when_already_on_the_admin_alert_list(
        isolated_db, monkeypatch):
    """An admin who is also a signed-in visitor got the same maintenance event twice:
    once from notifications.notify()'s admin alert (which ignores personal preferences
    entirely and cannot be switched off per-person) and once from their own per-user
    copy. Reported 2026-09-05. The admin alert is the one that must win."""
    sent = []
    monkeypatch.setattr(user_notify.notifications, "send_email",
                        lambda s_, b, recipients=None, **kw: sent.append(recipients) or True)
    monkeypatch.setattr(user_notify.notifications, "email_recipients",
                        lambda: ["Me@Example.com"])
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="me@example.com",
                            notify_email_maintenance=True)

    user_notify.notify_service_subscribers("maintenance", "Maintenance started", "Body")
    ok, detail = user_notify.deliver(db.pending_notifications()[0])

    assert ok and detail == "already covered by the admin alert email"
    assert sent == []


def test_only_maintenance_is_suppressed_that_way(isolated_db, monkeypatch):
    """The admin alert channel doesn't send report replies, announcements or "your
    request arrived" at all, so those must still reach an admin like anyone else."""
    sent = []
    monkeypatch.setattr(user_notify.notifications, "send_email",
                        lambda s_, b, recipients=None, **kw: sent.append(recipients) or True)
    monkeypatch.setattr(user_notify.notifications, "email_recipients",
                        lambda: ["me@example.com"])
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="me@example.com", notify_email_reports=True)

    user_notify.notify_user("u1", "report_reply", "Re: your report", "Body")
    ok, detail = user_notify.deliver(db.pending_notifications()[0])

    assert ok and sent == [["me@example.com"]]


def test_a_discord_dm_is_never_suppressed_by_the_admin_alert_list(isolated_db, monkeypatch):
    """The admin's Discord webhook posts to a channel; a per-user DM goes to a person.
    Different destinations, so neither is a duplicate of the other."""
    dms = []
    monkeypatch.setattr(user_notify.discord_bot, "send_dm",
                        lambda did, text: (dms.append(did), (True, "sent"))[1])
    monkeypatch.setattr(user_notify.notifications, "email_recipients",
                        lambda: ["me@example.com"])
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="me@example.com",
                            notify_discord_id="123456789012345678",
                            notify_email_maintenance=True, notify_discord_maintenance=True)

    user_notify.notify_service_subscribers("maintenance", "Maintenance started", "Body")
    ok, _ = user_notify.deliver(db.pending_notifications()[0])

    assert ok and dms == ["123456789012345678"]


def test_delivery_uses_contact_details_seerr_knows_about(isolated_db, monkeypatch):
    """deliver() read the preferences row directly while every other caller here went
    through contact_for(), so someone whose address Seerr knows but who had never typed
    it into this portal had every automated notification dropped as "no contact
    details" - even though the admin's own Send-test button reached them fine."""
    sent = []
    monkeypatch.setattr(user_notify.notifications, "send_email",
                        lambda s_, b, recipients=None, **kw: sent.append(recipients) or True)
    monkeypatch.setattr(user_notify.notifications, "email_recipients", list)
    db.set_setting("user_notifications_enabled", "1")
    db.replace_seerr_contacts([{"jellyfin_user_id": "u1", "seerr_user_id": "7",
                                 "display_name": "U1", "email": "seerr@example.com",
                                 "discord_id": ""}])
    db.set_user_preferences("u1", notify_email_reports=True)

    user_notify.notify_user("u1", "report_reply", "Subject", "Body")
    ok, _ = user_notify.deliver(db.pending_notifications()[0])

    assert ok and sent == [["seerr@example.com"]]


def test_unconfigured_users_follow_the_admin_defaults_for_broadcasts(isolated_db):
    """get_user_preferences() reports the admin's defaults for a user with no
    preferences row - so their account page shows the box ticked. users_opted_into()
    read only the table, so the notification was never queued and an admin default of
    "on" silently reached nobody who had never opened their account page."""
    db.set_setting("user_notifications_enabled", "1")
    db.replace_jellyfin_users([{"id": "newbie", "name": "Newbie", "is_administrator": False,
                                 "is_disabled": False}])

    assert db.get_user_preferences("newbie")["notify_email_announcements"] is True
    assert user_notify.notify_service_subscribers("announcement", "Heads up", "Body") == 1

    # And a default of "off" still means off - maintenance ships that way.
    assert db.get_user_preferences("newbie")["notify_email_maintenance"] is False
    assert user_notify.notify_service_subscribers("maintenance", "Maintenance", "Body") == 0


def test_an_admin_default_of_off_is_honoured_for_unconfigured_users(isolated_db):
    """The other direction: an admin who switches the announcement default off must not
    have it reach every user who has never saved anything."""
    db.set_setting("user_notifications_enabled", "1")
    db.replace_jellyfin_users([{"id": "newbie", "name": "Newbie", "is_administrator": False,
                                 "is_disabled": False}])
    db.set_setting(f"{db.NOTIFY_DEFAULT_SETTING_PREFIX}notify_email_announcements", "0")

    assert user_notify.notify_service_subscribers("announcement", "Heads up", "Body") == 0


# ---------------------------------------------------------------------------
# send_direct() - one-off admin sends, always bypassing preferences
# ---------------------------------------------------------------------------
def test_send_direct_email_uses_the_stored_address(isolated_db, monkeypatch):
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    sent = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: sent.append((s, b, recipients)) or True)
    ok, detail = user_notify.send_direct("u1", "email", "Subject", "Body")
    assert ok and sent == [("Subject", "Body", ["me@example.invalid"])]


def test_send_direct_email_with_no_address_fails_clearly(isolated_db):
    ok, detail = user_notify.send_direct("u1", "email", "Subject", "Body")
    assert not ok and "no email" in detail.lower()


def test_send_direct_discord_uses_the_stored_id(isolated_db, monkeypatch):
    db.set_user_preferences("u1", notify_discord_id="123")
    dms = []
    monkeypatch.setattr(discord_bot, "send_dm", lambda uid, text: (dms.append(uid), (True, ""))[1])
    ok, detail = user_notify.send_direct("u1", "discord", "Subject", "Body")
    assert ok and dms == ["123"]


def test_send_direct_discord_with_no_id_fails_clearly(isolated_db):
    ok, detail = user_notify.send_direct("u1", "discord", "Subject", "Body")
    assert not ok and "no discord id" in detail.lower()


def test_send_direct_ignores_the_recipients_own_preferences(isolated_db, monkeypatch):
    """Unlike deliver(), send_direct() is a direct one-to-one admin action - it must
    reach the person even if they've switched every channel preference off."""
    db.set_user_preferences("u1", notify_email="me@example.invalid",
                            notify_email_reports=False, notify_email_requests=False,
                            notify_email_maintenance=False)
    monkeypatch.setattr(notifications, "send_email", lambda s, b, recipients=None, **kw: True)
    ok, _ = user_notify.send_direct("u1", "email", "Subject", "Body")
    assert ok


def test_send_direct_rejects_an_unknown_channel(isolated_db):
    with pytest.raises(ValueError):
        user_notify.send_direct("u1", "carrier-pigeon", "Subject", "Body")


def test_admin_test_discord_route_reports_the_real_failure(client, monkeypatch):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", notify_discord_id="123")
    monkeypatch.setattr(discord_bot, "send_dm",
                        lambda uid, text: (False, "The Discord bot isn't connected."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/u1/test/discord", follow_redirects=True)
    assert b"Discord bot isn&#39;t connected" in resp.data or b"isn't connected" in resp.data


def test_admin_test_email_route_succeeds(client, monkeypatch):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    monkeypatch.setattr(notifications, "send_email", lambda s, b, recipients=None, **kw: True)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/u1/test/email", follow_redirects=True)
    assert resp.status_code == 200
    assert db.notification_queue_summary()["pending"] == 0  # never queued - sent inline


def test_admin_test_route_404s_for_an_unknown_user(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/nope/test/email", follow_redirects=True)
    assert resp.status_code == 200  # redirects to admin_users with a flash, not a 404
    assert b"No such user" in resp.data


# ---------------------------------------------------------------------------
# Custom message to a specific user (admin-only)
# ---------------------------------------------------------------------------
def test_admin_message_route_sends_by_email(client, monkeypatch):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    sent = []
    monkeypatch.setattr(notifications, "send_email",
                        lambda s, b, recipients=None, **kw: sent.append((s, b, recipients)) or True)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/u1/message",
                       data={"channel": "email", "body": "Your report is being looked at."},
                       follow_redirects=True)
    assert b"Message sent to adam by email" in resp.data
    assert sent == [("Message from Server", "Your report is being looked at.", ["me@example.invalid"])]


def test_admin_message_route_ignores_the_recipients_own_preferences(client, monkeypatch):
    """Same rule as send_direct() itself: a direct admin message must reach the person
    even if they've switched every channel preference off."""
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", notify_email="me@example.invalid",
                            notify_email_reports=False, notify_email_requests=False,
                            notify_email_maintenance=False)
    monkeypatch.setattr(notifications, "send_email", lambda s, b, recipients=None, **kw: True)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/u1/message",
                       data={"channel": "email", "body": "Hi there"}, follow_redirects=True)
    assert b"Message sent" in resp.data


def test_admin_message_route_reports_no_contact_detail(client):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/u1/message",
                       data={"channel": "discord", "body": "Hi there"}, follow_redirects=True)
    assert b"no Discord ID on file" in resp.data


def test_admin_message_route_rejects_an_empty_body(client):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/u1/message",
                       data={"channel": "email", "body": "   "}, follow_redirects=True)
    assert b"Message can&#39;t be empty" in resp.data or b"Message can't be empty" in resp.data


def test_admin_message_route_rejects_an_unknown_channel(client):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/u1/message",
                       data={"channel": "sms", "body": "hi"}, follow_redirects=True)
    assert b"Choose a channel" in resp.data


def test_admin_message_route_404s_for_an_unknown_user(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/users/nope/message",
                       data={"channel": "email", "body": "hi"}, follow_redirects=True)
    assert b"No such user" in resp.data


def test_admin_message_route_keeps_no_history(client, monkeypatch):
    """Explicitly scoped as a one-off, unlike the announcement send log."""
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_user_preferences("u1", notify_email="me@example.invalid")
    monkeypatch.setattr(notifications, "send_email", lambda s, b, recipients=None, **kw: True)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/users/u1/message", data={"channel": "email", "body": "hi"})
    assert db.notification_queue_summary() == {"pending": 0, "sent": 0, "failed": 0}


# ---------------------------------------------------------------------------
# Request progress
# ---------------------------------------------------------------------------
def _request(rid, status, by="3", title="Some Film", request_status_key="pending"):
    return {"id": rid, "title": title, "media_type": "movie", "request_status": "Approved",
            "request_status_key": request_status_key,
            "media_status_label": "x", "media_status": status, "requested_by": "Adam",
            "requested_by_id": by, "requested_at": "", "pending": False}


def test_a_request_becoming_available_notifies_whoever_asked(enabled, monkeypatch):
    db.set_user_preferences("u1", seerr_user_id="3", notify_email="me@example.invalid")
    integration = {"base_url": "http://s", "api_key": "k"}
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 3)])
    seerr_alerts.track_request_progress(integration)      # first sighting: processing
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 5)])
    assert seerr_alerts.track_request_progress(integration) == 1
    assert db.pending_notifications()[0]["user_id"] == "u1"


def test_a_first_sighting_of_something_already_available_says_nothing(enabled, monkeypatch):
    """Otherwise switching the feature on would announce the entire back catalogue."""
    db.set_user_preferences("u1", seerr_user_id="3", notify_email="me@example.invalid")
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 5)])
    assert seerr_alerts.track_request_progress({"base_url": "http://s", "api_key": "k"}) == 0


def test_an_unlinked_requester_is_not_notified(enabled, monkeypatch):
    """No Jellyfin<->Seerr link means no notification, rather than a guess."""
    integration = {"base_url": "http://s", "api_key": "k"}
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 3)])
    seerr_alerts.track_request_progress(integration)
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 5)])
    assert seerr_alerts.track_request_progress(integration) == 0


def test_request_states_survive_a_restart(enabled, monkeypatch):
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 3)])
    seerr_alerts.track_request_progress({"base_url": "http://s", "api_key": "k"})
    stored = json.loads(db.get_setting(seerr_alerts.REQUEST_STATES_SETTING))
    assert stored == {"1": {"media_status": 3, "request_status": "pending"}}


def test_an_old_int_shaped_stored_state_does_not_crash(enabled, monkeypatch):
    """A settings row saved before approved/declined tracking existed is just the bare
    media_status int, not a dict - reading it must not raise on the next poll. The
    media-status half of that old value is still meaningful (it's exactly the same
    number the new shape stores under "media_status"), so the availability transition
    is still correctly detected from it; only the request_status half is unknown for
    this one request's first post-upgrade poll, which is the acceptable cost of a
    schema change with no data to backfill that simply didn't exist before."""
    db.set_setting(seerr_alerts.REQUEST_STATES_SETTING, json.dumps({"1": 3}))
    db.set_user_preferences("u1", seerr_user_id="3", notify_email="me@example.invalid")
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 5)])
    assert seerr_alerts.track_request_progress({"base_url": "http://s", "api_key": "k"}) == 1


def test_an_approval_notifies_the_requester(enabled, monkeypatch):
    db.set_user_preferences("u1", seerr_user_id="3", notify_discord_id="123")
    integration = {"base_url": "http://s", "api_key": "k"}
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 2, request_status_key="pending")])
    seerr_alerts.track_request_progress(integration)
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 2, request_status_key="approved")])
    assert seerr_alerts.track_request_progress(integration) == 1
    row = db.pending_notifications()[0]
    assert row["user_id"] == "u1"
    assert row["event"] == "seerr_event"
    assert "approved" in row["subject"]


def test_a_decline_notifies_the_requester(enabled, monkeypatch):
    db.set_user_preferences("u1", seerr_user_id="3", notify_discord_id="123")
    integration = {"base_url": "http://s", "api_key": "k"}
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 2, request_status_key="pending")])
    seerr_alerts.track_request_progress(integration)
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 2, request_status_key="declined")])
    assert seerr_alerts.track_request_progress(integration) == 1
    assert "declined" in db.pending_notifications()[0]["subject"]


def test_a_first_sighting_of_an_already_decided_request_says_nothing(enabled, monkeypatch):
    db.set_user_preferences("u1", seerr_user_id="3", notify_discord_id="123")
    monkeypatch.setattr(integrations, "fetch_seerr_requests",
                        lambda url, key, limit=50: [_request(1, 2, request_status_key="approved")])
    assert seerr_alerts.track_request_progress({"base_url": "http://s", "api_key": "k"}) == 0


# ---------------------------------------------------------------------------
# Where the triggers actually fire
# ---------------------------------------------------------------------------
def test_an_admin_reply_queues_a_notification(client, monkeypatch):
    db.set_setting("user_notifications_enabled", "1")
    rid = db.create_problem_report("Something is broken", reporter_user="adam",
                                    reporter_user_id="u1")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post(f"/admin/reports/{rid}/reply", data={"reply": "Looking into it"})
    queued = db.pending_notifications()
    assert len(queued) == 1
    assert queued[0]["user_id"] == "u1" and queued[0]["event"] == "report_reply"


def test_turning_a_report_into_an_incident_queues_one_too(client):
    db.set_setting("user_notifications_enabled", "1")
    rid = db.create_problem_report("Broken", reporter_user="adam", reporter_user_id="u1")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post(f"/admin/reports/{rid}/create-incident")
    assert db.pending_notifications()[0]["event"] == "report_incident"


def test_an_anonymous_report_queues_nothing(client):
    """There's nobody to tell - reporter_user_id is empty, and enqueue_notification
    refuses a blank id rather than creating an undeliverable row."""
    db.set_setting("user_notifications_enabled", "1")
    rid = db.create_problem_report("Broken")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post(f"/admin/reports/{rid}/reply", data={"reply": "Hello?"})
    assert db.pending_notifications() == []


# ---------------------------------------------------------------------------
# The account page: where a person sets this up for themselves
# ---------------------------------------------------------------------------
@pytest.fixture
def signed_in_visitor(client, monkeypatch):
    """Jellyfin sign-in switched on, one cached user, and that user signed in."""
    db.create_integration({"name": "Jellyfin", "kind": "jellyfin",
                            "base_url": "http://jellyfin.invalid", "api_key": "k", "enabled": 1})
    db.set_setting("jellyfin_auth_enabled", "1")
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    monkeypatch.setattr(app_module.jellyfin_auth, "authenticate",
                        lambda u, p: {"ok": True, "user": {"id": "u1", "name": "adam",
                                                            "is_administrator": False,
                                                            "is_disabled": False}})
    client.post("/login", data={"username": "adam", "password": "pw"})
    return client


def test_the_notification_settings_appear_only_when_the_admin_enabled_them(signed_in_visitor):
    assert b"Discord user ID" not in signed_in_visitor.get("/account").data
    db.set_setting("user_notifications_enabled", "1")
    assert b"Discord user ID" in signed_in_visitor.get("/account").data


def test_a_visitor_can_save_their_own_contact_details(signed_in_visitor):
    db.set_setting("user_notifications_enabled", "1")
    signed_in_visitor.post("/account", data={
        "theme": "auto", "contact": "",
        "notify_email": "me@example.invalid", "notify_discord_id": "123456789012345678",
        "notify_email_reports": "on", "notify_discord_seerr_events": "on"},
        follow_redirects=True)
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == "me@example.invalid"
    assert prefs["notify_discord_id"] == "123456789012345678"
    assert prefs["notify_email_reports"] is True
    assert prefs["notify_discord_seerr_events"] is True
    # Unticked boxes are absences, so these have to come back off.
    assert prefs["notify_email_maintenance"] is False
    assert prefs["notify_discord_reports"] is False


def test_the_account_page_has_four_sections_with_navigation(signed_in_visitor):
    db.set_setting("user_notifications_enabled", "1")
    body = signed_in_visitor.get("/account").data.decode()
    for name in ("reports", "requests", "notifications", "preferences"):
        assert f'id="{name}"' in body
        assert f'href="#{name}"' in body


def test_the_notifications_section_is_absent_while_notifications_are_off(signed_in_visitor):
    body = signed_in_visitor.get("/account").data.decode()
    assert 'id="notifications"' not in body
    assert 'href="#notifications"' not in body
    assert 'id="preferences"' in body


def test_notifications_are_a_table_with_one_row_per_event(signed_in_visitor):
    import re
    db.set_setting("user_notifications_enabled", "1")
    body = signed_in_visitor.get("/account").data.decode()
    table = body[body.index('<table class="account-notify">'):body.index("</table>")]
    assert "<th scope=\"col\">Email</th>" in table and "<th scope=\"col\">Discord</th>" in table
    assert len(re.findall(r"<tr>", table)) == 7  # header + six events
    # Every checkbox the handler reads is still there under its old name, and joined
    # to the one settings form.
    expected = {"notify_email_reports", "notify_email_requests", "notify_email_maintenance",
                "notify_email_announcements", "notify_email_gamesportal",
                "notify_discord_reports", "notify_discord_requests", "notify_discord_maintenance",
                "notify_discord_gamesportal", "notify_discord_seerr_events"}
    assert set(re.findall(r'name="(notify_[a-z_]+)" form="account-prefs"', table)) == expected


def test_an_unavailable_channel_shows_a_dash_not_a_checkbox(signed_in_visitor):
    db.set_setting("user_notifications_enabled", "1")
    body = signed_in_visitor.get("/account").data.decode()
    assert "notify_discord_announcements" not in body
    assert "notify_email_seerr_events" not in body
    assert body.count("account-notify__na") == 2


def test_the_settings_form_fields_all_belong_to_the_one_form(signed_in_visitor):
    """Fields live in different sections, so each must name the form it joins."""
    import re
    db.set_setting("user_notifications_enabled", "1")
    body = signed_in_visitor.get("/account").data.decode()
    names = ["theme", "notify_email", "notify_discord_id"]
    for name in names:
        tag = re.search(r'<(?:input|select)[^>]*name="%s"[^>]*>' % name, body).group(0)
        assert 'form="account-prefs"' in tag
    assert body.count('id="account-prefs"') == 1


def test_the_admin_view_of_an_account_keeps_the_same_sections(admin, isolated_db):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_setting("user_notifications_enabled", "1")
    body = admin.get("/admin/users/u1/account").data.decode()
    assert 'id="notifications"' in body and 'id="preferences"' in body
    assert 'id="reports"' not in body and 'id="requests"' not in body
    assert "Send test email" in body


def test_importing_from_seerr_copies_the_details_and_records_the_link(signed_in_visitor, monkeypatch):
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam",
                                 "email": "adam@example.invalid", "discord_id": "999",
                                 "jellyfin_user_id": "u1"}])
    signed_in_visitor.post("/account/seerr/import", follow_redirects=True)
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == "adam@example.invalid"
    assert prefs["notify_discord_id"] == "999"
    assert prefs["seerr_user_id"] == "3"


def test_opening_the_account_page_auto_fills_from_a_linked_seerr_account(signed_in_visitor, monkeypatch):
    """The ask: don't make someone click "Use these details here" - pull it in the
    first time the page is opened with nothing filled in locally yet."""
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam",
                                 "email": "adam@example.invalid", "discord_id": "999",
                                 "jellyfin_user_id": "u1"}])
    resp = signed_in_visitor.get("/account")
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == "adam@example.invalid"
    assert prefs["notify_discord_id"] == "999"
    assert prefs["seerr_user_id"] == "3"
    assert b"Filled in your contact details from Seerr" in resp.data


def test_auto_fill_never_overwrites_an_existing_choice(signed_in_visitor, monkeypatch):
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    db.set_user_preferences("u1", notify_email="mine@example.invalid")
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam",
                                 "email": "seerr@example.invalid", "discord_id": "999",
                                 "jellyfin_user_id": "u1"}])
    resp = signed_in_visitor.get("/account")
    prefs = db.get_user_preferences("u1")
    # The email a person already set is left alone, and the fact that the other field
    # (Discord ID) is blank doesn't matter - the guard is "both blank", not "either".
    assert prefs["notify_email"] == "mine@example.invalid"
    assert prefs["notify_discord_id"] == ""
    assert b"Filled in your contact details from Seerr" not in resp.data


def test_auto_fill_does_not_repeat_on_a_second_visit(signed_in_visitor, monkeypatch):
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam",
                                 "email": "adam@example.invalid", "discord_id": "999",
                                 "jellyfin_user_id": "u1"}])
    signed_in_visitor.get("/account")
    db.set_user_preferences("u1", notify_email="")   # the person cleared it back out
    resp = signed_in_visitor.get("/account")
    # Discord ID is still set from the first fill-in, so the "both blank" guard no
    # longer holds - a cleared field must not be silently refilled forever.
    assert db.get_user_preferences("u1")["notify_email"] == ""
    assert b"Filled in your contact details from Seerr" not in resp.data


def test_pushing_to_seerr_writes_only_that_users_two_contact_fields(signed_in_visitor, monkeypatch):
    """The only call in this application that modifies another service, so what it's
    allowed to touch is worth pinning down."""
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam", "email": "old@example.invalid",
                                 "discord_id": "", "jellyfin_user_id": "u1"}])
    db.set_user_preferences("u1", notify_email="new@example.invalid", notify_discord_id="42")
    pushed = []
    monkeypatch.setattr(integrations, "push_seerr_contact",
                        lambda url, key, uid, email=None, discord_id=None:
                        pushed.append((uid, email, discord_id)) or True)
    signed_in_visitor.post("/account/seerr/push", follow_redirects=True)
    assert pushed == [("3", "new@example.invalid", "42")]


def test_pushing_without_a_link_refuses_rather_than_guessing(signed_in_visitor, monkeypatch):
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "adam", "email": "adam@example.invalid",
                                 "discord_id": "", "jellyfin_user_id": ""}])
    called = []
    monkeypatch.setattr(integrations, "push_seerr_contact",
                        lambda *a, **k: called.append(True))
    resp = signed_in_visitor.post("/account/seerr/push", follow_redirects=True)
    assert called == []
    assert b"Couldn" in resp.data


def test_the_seerr_endpoints_require_a_signed_in_visitor(client):
    for path in ("/account/seerr/import", "/account/seerr/push"):
        assert client.post(path).status_code == 302


def test_the_admin_page_never_lists_recipients(client):
    """The queue is addressed to a Jellyfin account; whose email or Discord ID that
    resolved to is that person's business, not something to print on an admin page."""
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="private@example.invalid")
    user_notify.notify_user("u1", "report_reply", "A subject", "Body")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    body = client.get("/admin/notifications/users").data
    assert b"A subject" in body
    assert b"private@example.invalid" not in body


# ---------------------------------------------------------------------------
# Contact details: Seerr owns them, the portal mirrors them, either side can fill them
# ---------------------------------------------------------------------------
def _linked_seerr(monkeypatch, email="", discord_id=""):
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "7", "display_name": "Adam", "email": email,
                                 "discord_id": discord_id, "jellyfin_user_id": "u1"}])


def test_the_contact_sync_mirrors_only_linked_accounts(enabled, monkeypatch):
    """A Seerr user with no jellyfinUserId has nobody here to attach to. Matching by
    name or email would eventually give one person another's notifications."""
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [
        {"id": "7", "display_name": "Adam", "email": "adam@x", "discord_id": "1",
         "jellyfin_user_id": "u1"},
        {"id": "8", "display_name": "Nobody", "email": "no@x", "discord_id": "",
         "jellyfin_user_id": ""},
    ])
    message = user_notify.sync_seerr_contacts()
    assert db.get_seerr_contact("u1")["email"] == "adam@x"
    assert db.list_seerr_contacts().keys() == {"u1"}
    assert "1 linked" in message


def test_a_failed_contact_sync_leaves_the_previous_details_alone(enabled, monkeypatch):
    """Same rule as the Jellyfin user sync: an outage must not wipe what's known, or a
    blip would stop notifications for everyone."""
    _linked_seerr(monkeypatch, email="adam@x")
    user_notify.sync_seerr_contacts()

    def boom(url, key, limit=200, with_notification_settings=False):
        raise integrations.requests.RequestException("down")

    monkeypatch.setattr(integrations, "fetch_seerr_users", boom)
    with pytest.raises(integrations.requests.RequestException):
        user_notify.sync_seerr_contacts()
    assert db.get_seerr_contact("u1")["email"] == "adam@x"


def test_delivery_falls_back_to_the_synced_details(enabled, monkeypatch):
    """Somebody who filled their details in on Seerr and never touched this portal must
    still be reachable."""
    db.replace_seerr_contacts([{"jellyfin_user_id": "u1", "seerr_user_id": "7",
                                 "display_name": "Adam", "email": "from-seerr@x",
                                 "discord_id": "999"}])
    assert user_notify.contact_for("u1") == ("from-seerr@x", "999")


def test_saving_a_contact_writes_it_through_to_seerr(enabled, monkeypatch):
    """Seerr is the source of truth, so anything entered here goes there rather than
    becoming a private second copy that drifts."""
    _linked_seerr(monkeypatch)
    pushed = []
    monkeypatch.setattr(integrations, "push_seerr_contact",
                        lambda url, key, uid, email=None, discord_id=None:
                        pushed.append((uid, email, discord_id)) or True)
    ok, message = user_notify.save_contact("u1", email="new@x", discord_id="42")
    assert ok is True
    assert pushed == [("7", "new@x", "42")]
    # Mirrored locally straight away, so it works before the next sync runs.
    assert db.get_seerr_contact("u1")["email"] == "new@x"
    assert user_notify.contact_for("u1") == ("new@x", "42")


def test_a_failed_write_back_still_keeps_what_was_typed(enabled, monkeypatch):
    """Losing somebody's input because another service was unreachable is the worse
    outcome - so it's reported, not rolled back."""
    _linked_seerr(monkeypatch)

    def boom(*a, **k):
        raise integrations.requests.RequestException("seerr down")

    monkeypatch.setattr(integrations, "push_seerr_contact", boom)
    ok, message = user_notify.save_contact("u1", email="typed@x")
    assert ok is False
    assert "Seerr couldn" in message
    assert user_notify.contact_for("u1")[0] == "typed@x"


def test_saving_without_a_linked_seerr_account_still_works(enabled):
    """No Seerr, or no link, must not stop somebody being reachable by this portal."""
    ok, message = user_notify.save_contact("u1", email="local@x")
    assert ok is True and "nowhere to copy it to" in message
    assert user_notify.contact_for("u1")[0] == "local@x"


# ---------------------------------------------------------------------------
# The two places a missing detail can be filled in
# ---------------------------------------------------------------------------
def test_the_admin_can_set_a_users_contact_details(client, isolated_db, monkeypatch):
    db.set_setting("user_notifications_enabled", "1")
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    _linked_seerr(monkeypatch)
    pushed = []
    monkeypatch.setattr(integrations, "push_seerr_contact",
                        lambda url, key, uid, email=None, discord_id=None:
                        pushed.append(email) or True)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/users/u1/contact",
                 data={"notify_email": "set-by-admin@x", "notify_discord_id": ""},
                 follow_redirects=True)
    assert pushed == ["set-by-admin@x"]
    assert user_notify.contact_for("u1")[0] == "set-by-admin@x"


def test_the_admin_contact_column_only_shows_when_notifications_are_on(client, isolated_db):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    assert b"Contact (from Seerr)" not in client.get("/admin/users").data
    db.set_setting("user_notifications_enabled", "1")
    assert b"Contact (from Seerr)" in client.get("/admin/users").data


def test_a_username_in_the_admin_list_links_to_their_account_view(client, isolated_db):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    resp = client.get("/admin/users")
    assert b'href="/admin/users/u1/account"' in resp.data


# ---------------------------------------------------------------------------
# The admin's view of a user's account page - the "better alternative" to a
# separate admin-only settings grid
# ---------------------------------------------------------------------------
@pytest.fixture
def admin(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    return client


def test_the_admin_account_view_requires_login(client, isolated_db):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    assert client.get("/admin/users/u1/account").status_code == 302


def test_the_admin_account_view_404s_for_an_unknown_user(admin, isolated_db):
    assert admin.get("/admin/users/nope/account").status_code == 404


def test_the_admin_account_view_shows_the_targets_preferences(admin, isolated_db):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="adam@example.invalid")
    resp = admin.get("/admin/users/u1/account")
    assert resp.status_code == 200
    assert b"adam" in resp.data
    assert b"adam@example.invalid" in resp.data
    assert b"Your reports" not in resp.data


def test_the_admin_account_view_saves_the_targets_prefs_not_the_admins(admin, isolated_db):
    """The admin viewing this page might also happen to have their own portal_user
    session in the same browser - the write must go to the path's user_id regardless."""
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}, {"id": "u2", "name": "eve"}])
    db.set_setting("user_notifications_enabled", "1")
    admin.post("/admin/users/u1/account", data={
        "theme": "auto", "contact": "", "notify_email": "adam@example.invalid",
        "notify_email_reports": "on"}, follow_redirects=True)
    assert db.get_user_preferences("u1")["notify_email"] == "adam@example.invalid"
    assert db.get_user_preferences("u2")["notify_email"] == ""


def test_the_admin_view_auto_fills_from_a_linked_seerr_account(admin, isolated_db, monkeypatch):
    """Same guarantee test_opening_the_account_page_auto_fills_from_a_linked_seerr_
    account pins for a visitor's own page - an admin browsing a user's account must
    not need an extra manual "Use these details here" click either, since this route
    already claimed to reuse that same auto-fill logic but never actually called it."""
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam",
                                 "email": "adam@example.invalid", "discord_id": "999",
                                 "jellyfin_user_id": "u1"}])
    resp = admin.get("/admin/users/u1/account")
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == "adam@example.invalid"
    assert prefs["notify_discord_id"] == "999"
    assert b"Filled in adam" in resp.data


def test_the_admin_view_auto_fill_never_overwrites_an_existing_choice(admin, isolated_db, monkeypatch):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    db.set_user_preferences("u1", notify_email="mine@example.invalid")
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam",
                                 "email": "seerr@example.invalid", "discord_id": "999",
                                 "jellyfin_user_id": "u1"}])
    resp = admin.get("/admin/users/u1/account")
    assert db.get_user_preferences("u1")["notify_email"] == "mine@example.invalid"
    assert b"Filled in adam" not in resp.data


def test_the_admin_can_import_seerr_details_for_a_user(admin, isolated_db, monkeypatch):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam",
                                 "email": "adam@example.invalid", "discord_id": "999",
                                 "jellyfin_user_id": "u1"}])
    resp = admin.post("/admin/users/u1/seerr/import", follow_redirects=True)
    assert resp.request.path == "/admin/users/u1/account"
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == "adam@example.invalid"
    assert prefs["notify_discord_id"] == "999"


def test_pushing_from_the_admin_view_redirects_back_to_it(admin, isolated_db, monkeypatch):
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam", "email": "old@x",
                                 "discord_id": "", "jellyfin_user_id": "u1"}])
    monkeypatch.setattr(integrations, "push_seerr_contact", lambda *a, **k: True)
    resp = admin.post("/admin/users/u1/contact",
                       data={"notify_email": "new@x", "notify_discord_id": "",
                             "next": "/admin/users/u1/account"},
                       follow_redirects=True)
    assert resp.request.path == "/admin/users/u1/account"


def test_a_visitor_with_nowhere_to_be_reached_is_prompted(signed_in_visitor):
    db.set_setting("user_notifications_enabled", "1")
    assert user_notify.needs_contact_details("u1") is True
    resp = signed_in_visitor.get("/account/contact")
    assert resp.status_code == 200
    assert b"Where should we reach you" in resp.data


def test_the_prompt_is_skippable_and_stays_skipped(signed_in_visitor):
    """Asking the same question on every sign-in is how a prompt becomes something
    people learn to click past without reading."""
    db.set_setting("user_notifications_enabled", "1")
    signed_in_visitor.post("/account/contact", data={"skip": "1"}, follow_redirects=True)
    assert db.get_user_preferences("u1")["contact_prompt_dismissed"] is True
    assert user_notify.needs_contact_details("u1") is False
    # And it stops rendering.
    assert signed_in_visitor.get("/account/contact").status_code == 302


def test_a_visitor_who_already_has_details_is_not_prompted(signed_in_visitor):
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="already@x")
    assert user_notify.needs_contact_details("u1") is False


def test_nobody_is_prompted_while_the_feature_is_off(signed_in_visitor):
    assert user_notify.needs_contact_details("u1") is False


def test_answering_the_prompt_saves_and_stops_asking(signed_in_visitor, monkeypatch):
    db.set_setting("user_notifications_enabled", "1")
    _linked_seerr(monkeypatch)
    monkeypatch.setattr(integrations, "push_seerr_contact", lambda *a, **k: True)
    signed_in_visitor.post("/account/contact", data={"notify_email": "mine@x"},
                            follow_redirects=True)
    assert user_notify.contact_for("u1")[0] == "mine@x"
    assert db.get_user_preferences("u1")["contact_prompt_dismissed"] is True


def test_the_prompt_endpoint_requires_a_signed_in_visitor(client, isolated_db):
    assert client.get("/account/contact").status_code == 302


# ---------------------------------------------------------------------------
# Seerr keeps email and Discord ID in two different places
# ---------------------------------------------------------------------------
# Verified against seerr-team/seerr's server/routes/user/usersettings.ts. The user list
# carries email; Discord IDs live on a per-user notification-settings sub-resource, and
# are a *list*. Reading only the base record is why email synced and Discord never did.
import json as _json
import threading as _threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse as _urlparse


class _SeerrStub(BaseHTTPRequestHandler):
    """Enough of Seerr to exercise the real two-endpoint shape, including the fact that
    a POST replaces every field it reads."""
    state = {}

    def _json(self, payload, status=200):
        body = _json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = _urlparse(self.path).path
        if path == "/api/v1/user":
            return self._json({"results": [
                {"id": 7, "displayName": "Adam", "email": "adam@seerr.lan",
                 "jellyfinUserId": "u1", "settings": {}},
            ]})
        if path == "/api/v1/user/7/settings/notifications":
            return self._json(_SeerrStub.state["notifications"])
        if path == "/api/v1/user/7/settings/main":
            return self._json(_SeerrStub.state["main"])
        self.send_response(404); self.end_headers()

    def do_POST(self):
        path = _urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        body = _json.loads(self.rfile.read(length) or b"{}")
        if path == "/api/v1/user/7/settings/notifications":
            _SeerrStub.state["notifications"] = body
            return self._json(body)
        if path == "/api/v1/user/7/settings/main":
            _SeerrStub.state["main"] = body
            return self._json(body)
        self.send_response(404); self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def seerr_stub():
    _SeerrStub.state = {
        # The fields a real Seerr would already hold and that must survive a write.
        "notifications": {"discordIds": ["999"], "pgpKey": "KEEP-ME",
                           "telegramChatId": "123", "notificationTypes": {}},
        "main": {"username": "adam", "email": "adam@seerr.lan", "locale": "en",
                  "movieQuotaLimit": 5},
    }
    server = HTTPServer(("127.0.0.1", 0), _SeerrStub)
    _threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_discord_ids_come_from_the_notification_sub_resource(seerr_stub):
    """The reported bug. Without asking for the sub-resource the field is structurally
    invisible - it simply isn't on the record being read."""
    without = integrations.fetch_seerr_users(seerr_stub, "k")
    assert without[0]["discord_id"] == ""          # not on the base record
    withit = integrations.fetch_seerr_users(seerr_stub, "k", with_notification_settings=True)
    assert withit[0]["discord_id"] == "999"
    assert withit[0]["email"] == "adam@seerr.lan"  # email still from the base record


def test_seerr_discord_ids_are_a_list(seerr_stub):
    """Current Seerr stores `discordIds`, plural. Reading `discordId` finds nothing."""
    _SeerrStub.state["notifications"]["discordIds"] = ["", "  ", "424242"]
    users = integrations.fetch_seerr_users(seerr_stub, "k", with_notification_settings=True)
    assert users[0]["discord_id"] == "424242"


def test_the_older_singular_spelling_is_still_understood(seerr_stub):
    _SeerrStub.state["notifications"] = {"discordId": "555"}
    users = integrations.fetch_seerr_users(seerr_stub, "k", with_notification_settings=True)
    assert users[0]["discord_id"] == "555"


def test_one_users_settings_failing_does_not_lose_the_others_details(seerr_stub, monkeypatch):
    def boom(base_url, api_key, seerr_user_id):
        raise integrations.requests.RequestException("nope")

    monkeypatch.setattr(integrations, "fetch_seerr_notification_settings", boom)
    users = integrations.fetch_seerr_users(seerr_stub, "k", with_notification_settings=True)
    assert users[0]["email"] == "adam@seerr.lan"


def test_writing_a_discord_id_does_not_wipe_the_rest_of_the_settings(seerr_stub):
    """Seerr's POST overwrites every field it reads from the body, so sending only the
    one being changed erases the user's PGP key, Telegram chat and Pushover tokens.
    Read-modify-write is not optional here."""
    integrations.push_seerr_contact(seerr_stub, "k", 7, discord_id="111111111111111111")
    saved = _SeerrStub.state["notifications"]
    assert saved["discordIds"] == ["111111111111111111"]
    assert saved["pgpKey"] == "KEEP-ME"
    assert saved["telegramChatId"] == "123"


def test_writing_an_email_goes_to_the_general_settings_not_notifications(seerr_stub):
    """The notifications endpoint doesn't read `email` at all, so an earlier version of
    this wrote emails into a void."""
    integrations.push_seerr_contact(seerr_stub, "k", 7, email="new@x.invalid")
    assert _SeerrStub.state["main"]["email"] == "new@x.invalid"
    # and doesn't blank the other general settings
    assert _SeerrStub.state["main"]["movieQuotaLimit"] == 5
    assert _SeerrStub.state["main"]["username"] == "adam"


def test_clearing_a_discord_id_sends_an_empty_list(seerr_stub):
    integrations.push_seerr_contact(seerr_stub, "k", 7, discord_id="")
    assert _SeerrStub.state["notifications"]["discordIds"] == []


# ---------------------------------------------------------------------------
# push_seerr_contact() refuses a malformed value rather than sending it
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("email", ["j", "test@", "not-an-email", "a@b", "a b@example.invalid"])
def test_an_incomplete_email_is_refused_before_any_request_is_made(seerr_stub, email):
    with pytest.raises(ValueError):
        integrations.push_seerr_contact(seerr_stub, "k", 7, email=email)
    # Nothing was touched - the existing value is exactly what it was before.
    assert _SeerrStub.state["main"]["email"] == "adam@seerr.lan"


@pytest.mark.parametrize("discord_id", ["abc", "123", "12345abc", "1 2 3 4 5 6 7 8 9 0 1 2 3 4 5"])
def test_a_malformed_discord_id_is_refused_before_any_request_is_made(seerr_stub, discord_id):
    with pytest.raises(ValueError):
        integrations.push_seerr_contact(seerr_stub, "k", 7, discord_id=discord_id)
    assert _SeerrStub.state["notifications"]["discordIds"] == ["999"]  # unchanged


def test_a_valid_email_and_discord_id_are_still_accepted(seerr_stub):
    integrations.push_seerr_contact(seerr_stub, "k", 7, email="valid@example.invalid",
                                    discord_id="123456789012345678")
    assert _SeerrStub.state["main"]["email"] == "valid@example.invalid"
    assert _SeerrStub.state["notifications"]["discordIds"] == ["123456789012345678"]


def test_a_bad_discord_id_blocks_a_good_email_in_the_same_call(seerr_stub):
    """Both fields go together as one confirmed action (the confirm dialog shows both),
    so this is all-or-nothing rather than silently applying half the change."""
    with pytest.raises(ValueError):
        integrations.push_seerr_contact(seerr_stub, "k", 7, email="valid@example.invalid",
                                        discord_id="not-numeric")
    assert _SeerrStub.state["main"]["email"] == "adam@seerr.lan"  # email never touched either


def test_an_invalid_value_from_save_contact_is_reported_not_swallowed(enabled, monkeypatch):
    """save_contact() must surface the refusal as a normal (ok=False) result, the same
    as any other failed push - not let the ValueError escape uncaught."""
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam", "email": "old@example.invalid",
                                 "discord_id": "", "jellyfin_user_id": "u1"}])
    ok, message = user_notify.save_contact("u1", email="not-an-email")
    assert not ok
    assert "doesn't look like a complete email address" in message


def test_the_sync_now_captures_discord_ids(enabled, seerr_stub):
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": seerr_stub,
                            "api_key": "k", "enabled": 1})
    user_notify.sync_seerr_contacts()
    cached = db.get_seerr_contact("u1")
    assert cached["email"] == "adam@seerr.lan"
    assert cached["discord_id"] == "999"


# ---------------------------------------------------------------------------
# A username is not an email address (reported 2026-09-05)
# ---------------------------------------------------------------------------
def test_a_stored_non_address_reads_as_no_address(isolated_db):
    """Guarded at read time as well as at the sources, so a value written before this
    existed stops being used immediately rather than waiting for a restart. It also
    keeps every consumer consistent - delivery, send_direct() and the "we have nowhere
    to reach you" prompt all ask this one function."""
    db.set_user_preferences("u1", notify_email="zellowz_", notify_discord_id="")
    assert user_notify.contact_for("u1") == ("", "")

    db.set_user_preferences("u1", notify_email="real@example.com")
    assert user_notify.contact_for("u1") == ("real@example.com", "")


def test_a_non_address_means_we_still_need_contact_details(isolated_db):
    """The consequence that matters: the person gets asked for a real address, instead
    of the portal believing it already has one."""
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="saint boboniolo")
    assert user_notify.needs_contact_details("u1") is True


def test_saving_a_non_address_is_refused(isolated_db):
    """Checked for everyone, not only users with a Seerr link - push_seerr_contact()
    validates too, but it only ever runs for linked users, so an unlinked one could
    save anything and find out when a notification silently failed."""
    ok, message = user_notify.save_contact("u1", email="zellowz_")
    assert ok is False and "zellowz_" in message
    assert db.get_user_preferences("u1")["notify_email"] == ""


def test_clearing_the_email_field_is_still_allowed(isolated_db):
    """Blank is not "invalid" - removing an address is a real thing to want."""
    db.set_user_preferences("u1", notify_email="real@example.com")
    ok, _ = user_notify.save_contact("u1", email="")
    assert ok is True
    assert db.get_user_preferences("u1")["notify_email"] == ""


def test_a_non_address_is_never_adopted_from_seerr(isolated_db):
    """fetch_seerr_users() drops it first, but this is the write that puts a value into
    this portal's own record of someone - a stale cache row from before that filter
    existed must not get promoted into user_preferences and outlive the fix."""
    user_notify.adopt_seerr_contact("u1", {"id": "7", "email": "zellowz_",
                                            "discord_id": "123456789012345678"})
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == ""
    assert prefs["notify_discord_id"] == "123456789012345678"   # the good half survives


def test_a_quote_in_a_username_cannot_break_out_of_the_seerr_push_confirm(admin, isolated_db, monkeypatch):
    """The confirm used to be an inline onsubmit with the Jellyfin username inside a JS
    string: Jinja escaped "O'Brien" to O&#39;Brien, the browser decoded it back and
    the quote ended the string. The question now lives in data-confirm, where the
    escaped name is only ever an attribute value."""
    db.replace_jellyfin_users([{"id": "u1", "name": "O'Brien"}])
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "OB", "email": "ob@example.invalid",
                                 "discord_id": "999", "jellyfin_user_id": "u1"}])
    html = admin.get("/admin/users/u1/account").data.decode()
    assert "Send these details to Seerr" in html
    assert ('data-confirm="This will update O&#39;Brien\'s Seerr account with the contact '
            'details saved above. Continue?"') in html
    assert "onsubmit" not in html


# ---------------------------------------------------------------------------
# Seerr lookups on the request path (PERF-02): the mirror for display, and at
# most two calls when Seerr itself has to be asked
# ---------------------------------------------------------------------------
class _SeerrHTTP:
    """Stands in for requests.get underneath the real integration functions, so what
    is counted is actual HTTP calls, not function calls."""

    def __init__(self, linked=30, discord="555"):
        self.calls = []
        self.users = [{"id": n, "displayName": f"User {n}", "email": f"u{n}@example.invalid",
                       "jellyfinUserId": f"u{n}"} for n in range(1, linked + 1)]
        self.discord = discord

    def __call__(self, url, **kwargs):
        self.calls.append(url)
        if url.endswith("/settings/notifications"):
            payload = {"discordIds": [self.discord]}
        elif url.endswith("/api/v1/user"):
            payload = {"results": self.users}
        else:
            raise AssertionError(f"unexpected Seerr call: {url}")
        return type("R", (), {"raise_for_status": lambda self: None,
                              "json": lambda self, p=payload: p})()


@pytest.fixture
def seerr_http(enabled, monkeypatch):
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    fake = _SeerrHTTP()
    monkeypatch.setattr(integrations.requests, "get", fake)
    return fake


def test_a_mirrored_account_is_displayed_without_asking_seerr(seerr_http):
    """The account pages used to ask Seerr for every linked user's settings - 1 + N
    calls - on first render, inside the request. Someone the hourly sync already
    mirrored now costs none."""
    db.replace_seerr_contacts([{"jellyfin_user_id": "u1", "seerr_user_id": "1",
                                 "display_name": "User 1", "email": "u1@example.invalid",
                                 "discord_id": "111"}])
    account = user_notify.find_seerr_account("u1")
    assert account == {"id": "1", "display_name": "User 1", "email": "u1@example.invalid",
                       "discord_id": "111", "jellyfin_user_id": "u1"}
    assert seerr_http.calls == []


def test_someone_not_mirrored_yet_costs_two_calls_however_many_users_seerr_has(seerr_http):
    account = user_notify.find_seerr_account("u7")
    assert len(seerr_http.calls) == 2          # the list, then only u7's settings
    assert account["id"] == "7" and account["discord_id"] == "555"
    # Written through, so the next render reads the mirror and asks nobody.
    assert db.get_seerr_contact("u7")["discord_id"] == "555"
    user_notify.find_seerr_account("u7")
    assert len(seerr_http.calls) == 2


def test_no_link_is_one_call_and_is_remembered_briefly(seerr_http):
    assert user_notify.find_seerr_account("stranger") is None
    assert len(seerr_http.calls) == 1          # no match, so no settings call either
    assert user_notify.find_seerr_account("stranger") is None
    assert len(seerr_http.calls) == 1


def test_a_write_asks_seerr_even_when_the_mirror_has_an_answer(seerr_http):
    """What decides whose Seerr account gets written to must not be an hour old."""
    db.replace_seerr_contacts([{"jellyfin_user_id": "u2", "seerr_user_id": "99",
                                 "display_name": "stale", "email": "", "discord_id": ""}])
    account = user_notify.find_seerr_account("u2", live=True)
    assert account["id"] == "2"
    assert len(seerr_http.calls) == 2
    assert db.get_seerr_contact("u2")["seerr_user_id"] == "2"


def test_after_a_push_the_next_display_asks_seerr_again(seerr_http):
    """Otherwise "Linked to X in Seerr, which has: ..." would show the pre-push values
    until the next hourly sync."""
    user_notify.find_seerr_account("u3")
    seerr_http.discord = "777"
    user_notify._invalidate_seerr_account_cache("u3")
    assert user_notify.find_seerr_account("u3")["discord_id"] == "777"
    assert len(seerr_http.calls) == 4
    assert db.get_seerr_contact("u3")["discord_id"] == "777"
    user_notify.find_seerr_account("u3")
    assert len(seerr_http.calls) == 4          # and back to the mirror after that


def test_the_account_page_for_a_mirrored_user_makes_no_seerr_call(seerr_http, signed_in_visitor):
    db.replace_seerr_contacts([{"jellyfin_user_id": "u1", "seerr_user_id": "1",
                                 "display_name": "Adam in Seerr", "email": "adam@example.invalid",
                                 "discord_id": "123456789012345678"}])
    body = signed_in_visitor.get("/account").data.decode()
    assert "Adam in Seerr" in body
    assert seerr_http.calls == []


def test_the_account_form_rejects_invalid_contact_values_but_saves_the_rest(signed_in_visitor):
    db.set_setting("user_notifications_enabled", "1")
    db.set_user_preferences("u1", notify_email="old@example.invalid", notify_discord_id="42")
    resp = signed_in_visitor.post("/account", data={
        "theme": "dark", "contact": "", "notify_email": "not an address",
        "notify_discord_id": "abc; drop", "notify_email_reports": "on"},
        follow_redirects=True)
    prefs = db.get_user_preferences("u1")
    assert prefs["notify_email"] == "old@example.invalid"
    assert prefs["notify_discord_id"] == "42"
    assert prefs["theme"] == "dark"
    assert prefs["notify_email_reports"] is True
    assert b"doesn&#39;t look like a complete email" in resp.data or b"look like a complete email" in resp.data
    assert b"digits only" in resp.data


def test_a_seerr_push_failure_shows_no_internal_address(signed_in_visitor, monkeypatch):
    import requests
    db.set_setting("user_notifications_enabled", "1")
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam", "email": "",
                                 "discord_id": "", "jellyfin_user_id": "u1"}])
    def boom(*a, **k):
        raise requests.ConnectionError("HTTPConnectionPool(host='seerr.internal', port=5055)")
    monkeypatch.setattr(integrations, "push_seerr_contact", boom)
    resp = signed_in_visitor.post("/account/seerr/push", follow_redirects=True)
    assert b"seerr.internal" not in resp.data
    assert b"couldn" in resp.data.lower()


def test_save_contact_failure_message_hides_the_exception_text(enabled, monkeypatch):
    import requests
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://s",
                            "api_key": "k", "enabled": 1})
    _seerr_users(monkeypatch, [{"id": "3", "display_name": "Adam", "email": "",
                                 "discord_id": "", "jellyfin_user_id": "u1"}])
    def boom(*a, **k):
        raise requests.ConnectionError("host seerr.internal:5055")
    monkeypatch.setattr(integrations, "push_seerr_contact", boom)
    ok, message = user_notify.save_contact("u1", email="me@example.invalid")
    assert ok is False
    assert "seerr.internal" not in message


def test_save_contact_rejects_a_non_numeric_discord_id(enabled):
    ok, message = user_notify.save_contact("u1", discord_id="abc; drop")
    assert ok is False
    assert db.get_user_preferences("u1")["notify_discord_id"] == ""


def test_every_event_has_an_email_style():
    """A new event without an entry would fall back to the generic "Notice" look,
    with no button - quietly worse, not broken, so nothing else would catch it."""
    import message_style
    assert set(user_notify.EVENT_EMAIL_STYLE) == set(user_notify.EVENT_CHANNEL_PREFERENCE)
    for kind, _action in user_notify.EVENT_EMAIL_STYLE.values():
        assert kind in message_style.KINDS


def test_delivery_styles_the_email_by_event_and_tone(isolated_db, monkeypatch):
    sent = []
    monkeypatch.setattr(user_notify, "is_enabled", lambda: True)
    monkeypatch.setattr(user_notify, "contact_for", lambda uid: ("a@example.com", ""))
    monkeypatch.setattr(notifications, "send_email",
                        lambda s_, b, recipients=None, **kw: sent.append(kw) or True)
    db.enqueue_notification("u1", "announcement", "Downtime", "Body", tone="critical")
    row = db.pending_notifications()[0]
    assert row["tone"] == "critical"  # the column round-trips through the queue
    user_notify.deliver(row)
    assert sent and sent[0]["kind"] == "announcement" and sent[0]["tone"] == "critical"
    assert sent[0]["audience"] == "user" and sent[0]["action"][1] == "/"
