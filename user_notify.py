"""
user_notify.py — telling the person who asked, rather than only telling the admin.

The portal already pushes to the admin (Discord webhook, ntfy, email). This is the
other direction: the visitor whose problem report got a reply, whose report became an
incident, whose Seerr request moved on, or who asked to hear about maintenance.

Three things here are load-bearing and easy to get wrong.

**Nothing is ever sent from the request that triggered it.** An admin clicking "reply"
writes one row to `notification_queue` and returns; the `user_notifications` scheduled
task drains it. That is the same rule every other outbound call in this app follows,
and it's why a slow SMTP server can't make the admin panel hang.

**Matching a Jellyfin user to a Seerr user fails closed.** Seerr can import Jellyfin
accounts, and when it has, each Seerr user carries the Jellyfin id it came from. That
real link is the only one followed. Matching on email or username instead would
eventually deliver one person's notifications to another - so an unmatched user is
simply asked for their details instead, which is a mild inconvenience rather than a
privacy failure.

**Writing back to Seerr is opt-in, one user, two fields, one button.** It is the only
call in this application that modifies another service, and it must never happen as a
side effect of a sync or a background task.
"""
import logging
import threading
import time

import requests

import db
import discord_bot
import integrations
import markdown_render
import notifications
import scheduler

_logger = logging.getLogger(__name__)

TASK_NAME = "user_notifications"

# The live answers find_seerr_account() had to fetch - for someone the hourly
# seerr_contact_sync mirror doesn't know yet, most often a person with no Seerr link at
# all. Kept briefly so every render of their account page doesn't ask Seerr again. A
# person in the mirror never gets here: their page reads the mirror and makes no call.
# Keyed per Jellyfin user id. An entry of {"refresh": True} means "this portal just
# changed what Seerr holds for them - ask Seerr, not the mirror, next time" (see
# _invalidate_seerr_account_cache()). 60s mirrors app._uptime_cache's TTL.
SEERR_ACCOUNT_CACHE_TTL_SECONDS = 60
_seerr_account_cache = {}
_seerr_account_cache_lock = threading.Lock()

# Which preference gates which event, per channel. A queued row whose user has since
# switched the relevant preference off is dropped rather than sent - the preference is
# checked at delivery time, not at enqueue time, so turning something off silences
# what's already waiting too. A channel mapped to None is never used for that event
# regardless of whether the person has contact details there - "seerr_event" is
# Discord-only, there is no email equivalent to gate.
EVENT_CHANNEL_PREFERENCE = {
    "report_reply": {"email": "notify_email_reports", "discord": "notify_discord_reports"},
    "report_incident": {"email": "notify_email_reports", "discord": "notify_discord_reports"},
    "maintenance": {"email": "notify_email_maintenance", "discord": "notify_discord_maintenance"},
    "request_update": {"email": "notify_email_requests", "discord": "notify_discord_requests"},
    "seerr_event": {"email": None, "discord": "notify_discord_seerr_events"},
    # Discord is None here for a different reason than seerr_event's None above: an
    # announcement's Discord half is one post to one configured channel, not a
    # per-user DM, so there is no per-user Discord preference to gate it by. The email
    # half does fan out per-user (notify_service_subscribers()) and is gated normally.
    "announcement": {"email": "notify_email_announcements", "discord": None},
    # Games Portal (a sibling project) delegates its own notifications through this
    # portal - see /api/notify/user in app.py and CLAUDE.md. Its own columns, not
    # notify_requests/notify_discord_requests: those are Seerr's "something you
    # requested" concept, and a user may want one without the other.
    "gamesportal_request": {"email": "notify_email_gamesportal",
                            "discord": "notify_discord_gamesportal"},
}


# How each event's email looks (message_style.KINDS) and where its button points.
# Every key of EVENT_CHANNEL_PREFERENCE needs an entry; a test checks it.
EVENT_EMAIL_STYLE = {
    "report_reply": ("your_report", ("Read the reply", "/account")),
    "report_incident": ("your_report", ("Follow it on the status page", "/")),
    "maintenance": ("maintenance", ("Open the status page", "/")),
    "request_update": ("your_request", None),
    "seerr_event": ("your_request", None),
    "announcement": ("announcement", ("Open the status page", "/")),
    "gamesportal_request": ("your_request", None),
}


# Events sourced from Seerr, which already emails its own users about these directly -
# see seerr_email_enabled() below. Both map to an email preference today only through
# request_update (seerr_event's own email slot is already None in the table above), but
# this set is checked by event, not by column, so a future email preference added for
# seerr_event would automatically be covered by the same switch without touching this
# list again.
SEERR_SOURCED_EVENTS = {"request_update", "seerr_event"}


# Events the admin alert channel already emails about, to everyone on the admin
# recipient list, ignoring personal preferences entirely (notifications.notify() ->
# send_email(), see /admin/notifications). Someone whose address is on that list has
# therefore already been told about this event, so the friendlier per-user copy is the
# same news arriving twice in one inbox seconds apart - which is exactly what an admin
# who is also a signed-in visitor sees today. Only the *email* channel collides: the
# admin's Discord webhook posts to a channel while a per-user DM goes to a person, so
# those two are genuinely different destinations and neither suppresses the other.
#
# Deliberately just maintenance. The admin channel's other alerts (incidents, low disk)
# have no per-user equivalent, and the per-user events it doesn't send at all - a reply
# to your own report, an announcement, something you requested arriving - must keep
# reaching an admin like anybody else.
ADMIN_ALERTED_EVENTS = {"maintenance"}


def _already_on_admin_alert_list(email):
    """True when this address gets the admin's own copy of the same alert anyway.

    Wrapped and defaulting to False for the same reason email_recipients() itself is:
    deliver() runs on a background task, and a failed settings read must not turn a
    deliverable notification into an exception."""
    if not email:
        return False
    try:
        return email.strip().lower() in {r.strip().lower() for r in notifications.email_recipients()}
    except Exception:
        _logger.exception("Could not read the admin alert recipient list")
        return False


def seerr_email_enabled():
    """Off by default - Seerr already sends its own email for these, so this portal's
    copy would otherwise double up on every install upgrading into this feature.
    Discord DMs are unaffected; this only ever suppresses the email channel."""
    return db.get_setting("seerr_email_events_enabled", "0") == "1"


def is_enabled():
    """Off unless the admin has switched per-user notifications on. Enabling it means
    the portal starts messaging visitors, which has to be deliberate."""
    return db.get_setting("user_notifications_enabled", "0") == "1"


def clear_caches():
    """Drops every cached live find_seerr_account() lookup - purely derived data that
    rebuilds itself on the next /account or /admin/users/<id>/account page load, same
    shape as integrations.clear_caches()/monitoring.clear_caches(). Wired into the
    admin System page's "Clear cached data" button (routes.admin_system._clear_all_caches())."""
    with _seerr_account_cache_lock:
        _seerr_account_cache.clear()


# ---------------------------------------------------------------------------
# Queueing (called from request handlers - one INSERT, never a network call)
# ---------------------------------------------------------------------------
def notify_user(user_id, event, subject, body, tone=""):
    """Queues a notification for one Jellyfin user. Safe to call from anywhere,
    including a request handler, and a no-op when the feature is off. `body` is
    Markdown; `tone` recolours it (an announcement's type)."""
    if not user_id or not is_enabled():
        return None
    if event not in EVENT_CHANNEL_PREFERENCE:
        raise ValueError(f"Unknown notification event: {event}")
    return db.enqueue_notification(user_id, event, subject, body, tone)


def notify_service_subscribers(event, subject, body, exclude_user_id=None, tone=""):
    """Queues the same message for everyone opted into this event via at least one
    channel.

    Used for maintenance, which isn't attributable to one person. Reads the opted-in
    ids in a single query rather than every user's preferences one at a time - opted in
    via *either* channel, since deliver() decides per-channel which one(s) actually
    fire for a given row."""
    if not is_enabled():
        return 0
    columns = [c for c in EVENT_CHANNEL_PREFERENCE[event].values() if c]
    queued = 0
    for user_id in db.users_opted_into(*columns):
        if user_id and user_id != exclude_user_id:
            db.enqueue_notification(user_id, event, subject, body, tone)
            queued += 1
    return queued


# ---------------------------------------------------------------------------
# Where a person's contact details come from
# ---------------------------------------------------------------------------
def seerr_integration():
    """Whichever Seerr the admin selected - see integrations.seerr_integration().

    Deliberately delegated rather than re-implemented here: three copies of "the first
    enabled one" is three chances for the search page, the notifier and the diagnostic
    to end up talking to different servers without anyone noticing."""
    return integrations.seerr_integration()


def find_seerr_account(jellyfin_user_id, live=False):
    """The Seerr account belonging to this Jellyfin user, or None.

    Only ever follows Seerr's own `jellyfinUserId`. If Seerr hasn't imported Jellyfin
    accounts there is no link to follow, and this returns None rather than guessing -
    see the module docstring. Network failures also return None: "we couldn't check"
    and "there's no link" both correctly lead to asking the person directly.

    Where the answer comes from, because this runs on every /account and
    /admin/users/<id>/account page load:

    * By default, from the local mirror seerr_contact_sync keeps (seerr_contacts), with
      no call to Seerr at all. It used to ask Seerr for every user's notification
      settings - one call per linked user - on the first render of each page, inside
      the request, which could take minutes against a slow Seerr.
    * live=True, for anything about to write to Seerr on this person's behalf, asks
      Seerr directly, so an hour-old link is never what decides whose account is
      written to. At most two calls: the user list without anyone's settings, then the
      one matched user's settings for their Discord ID.
    * Someone the mirror doesn't know yet (linked in Seerr since the last sync, or not
      linked at all) gets that same two-call lookup, cached for
      SEERR_ACCOUNT_CACHE_TTL_SECONDS, and so does the first lookup after this portal
      changed their Seerr details. A live answer is written through to the mirror,
      so the next render reads it from there."""
    if not jellyfin_user_id:
        return None
    now = time.monotonic()
    with _seerr_account_cache_lock:
        cached = _seerr_account_cache.get(jellyfin_user_id)
    must_ask_seerr = live or bool(cached and cached.get("refresh"))
    if not must_ask_seerr:
        mirrored = db.get_seerr_contact(jellyfin_user_id)
        if mirrored:
            return _account_from_mirror(mirrored)
        if cached and now - cached["fetched_at"] < SEERR_ACCOUNT_CACHE_TTL_SECONDS:
            return cached["value"]
    integration = seerr_integration()
    if integration is None:
        return None
    value = _live_seerr_account(integration, jellyfin_user_id)
    if value:
        db.upsert_seerr_contact(jellyfin_user_id, value["id"], email=value["email"],
                                 discord_id=value["discord_id"],
                                 display_name=value["display_name"])
    # Computed outside the lock, same reasoning as app._cached_uptime_percentages(): an
    # idempotent read, so two requests racing on a cold cache just do the same harmless
    # work twice rather than queueing.
    with _seerr_account_cache_lock:
        _seerr_account_cache[jellyfin_user_id] = {"value": value, "fetched_at": now}
    return value


def _account_from_mirror(row):
    """A seerr_contacts row in the shape a live lookup returns."""
    return {"id": row["seerr_user_id"], "display_name": row["display_name"],
            "email": row["email"], "discord_id": row["discord_id"],
            "jellyfin_user_id": row["jellyfin_user_id"]}


def _live_seerr_account(integration, jellyfin_user_id):
    """Asks Seerr, in two calls rather than one per linked user: the user list without
    anyone's notification settings, then only the matched user's settings, which is
    where Seerr keeps a Discord ID. None when there's no link or Seerr can't be read.
    A failed settings call keeps whatever Discord ID the user list carried."""
    base_url, api_key = integration["base_url"], integration["api_key"]
    try:
        users = integrations.fetch_seerr_users(base_url, api_key)
    except (requests.RequestException, ValueError) as e:
        _logger.info("Could not read Seerr users while looking for a link: %s", e)
        return None
    match = next((u for u in users if u["jellyfin_user_id"] == str(jellyfin_user_id)), None)
    if match:
        try:
            settings = integrations.fetch_seerr_notification_settings(base_url, api_key, match["id"])
            match["discord_id"] = integrations.first_discord_id(settings) or match["discord_id"]
        except (requests.RequestException, ValueError) as e:
            _logger.info("Could not read Seerr notification settings for user %s: %s",
                          match["id"], e)
    return match


def _invalidate_seerr_account_cache(jellyfin_user_id):
    """Called right after this portal successfully changes what Seerr holds for someone
    (save_contact() and routes.account.user_account_push_seerr_contact(), after a successful
    push_seerr_contact()). Their next lookup then asks Seerr instead of the mirror -
    otherwise the account page's "Linked to X in Seerr, which has: ..." line would go
    on showing the pre-push values until the next hourly sync - and writes the fresh
    answer back to the mirror."""
    with _seerr_account_cache_lock:
        _seerr_account_cache[jellyfin_user_id] = {"refresh": True}


def adopt_seerr_contact(user_id, account):
    """Copies a linked Seerr account's email/Discord ID into this portal's own copy.

    One write, shared by the manual "Use these details here" button and the automatic
    first-load fill-in on the account page - both are "take what Seerr already has",
    the only difference is whether a person clicked something to trigger it."""
    # fetch_seerr_users() already drops a non-address, but this is the write that puts
    # a value into *this portal's own* record of someone, so it re-checks rather than
    # trusting its input - a stale cache row written before that filter existed would
    # otherwise get promoted into user_preferences and outlive the fix.
    email = account["email"] if db.looks_like_email(account["email"]) else ""
    db.set_user_preferences(user_id,
                             notify_email=email,
                             notify_discord_id=account["discord_id"],
                             seerr_user_id=account["id"])


def contact_for(user_id):
    """(email, discord_id) for a user, from the local caches only.

    Never calls Seerr. This runs once per queued notification in a background task, so
    going out to Seerr each time would be slow *and* would let a Seerr outage stop
    delivery to people whose details are perfectly well known.

    Precedence is "what was entered here" over "what Seerr last said", which sounds
    backwards for a system where Seerr is the source of truth - but anything entered
    here is written straight to Seerr and mirrored into the cache, so the two agree.
    The exception is a write-back that failed, and in that case the value the person
    actually typed is the better one to use."""
    prefs = db.get_user_preferences(user_id)
    cached = db.get_seerr_contact(user_id) or {}
    # Anything that isn't address-shaped counts as *not having* an email, at read time,
    # so a value stored before this was guarded stops being used immediately rather than
    # waiting for a restart or a re-sync. It also keeps every consumer consistent: the
    # delivery task, send_direct() and needs_contact_details() (which will now correctly
    # go back to asking the person) all get the same answer from this one function.
    email = prefs["notify_email"] or cached.get("email", "")
    return (email if db.looks_like_email(email) else "",
            prefs["notify_discord_id"] or cached.get("discord_id", ""))


def contact_errors(email=None, discord_id=None):
    """{field: message} for each contact detail that can't be stored. Blank is legal
    (clearing a field). The one rule set for every path that writes these two fields."""
    errors = {}
    if email and not db.looks_like_email(email.strip()):
        errors["notify_email"] = (f"{email.strip()!r} doesn't look like a complete email "
                                   "address, so it wasn't saved.")
    discord_id = (discord_id or "").strip()
    if discord_id and not (discord_id.isascii() and discord_id.isdigit()
                           and len(discord_id) <= 32):
        errors["notify_discord_id"] = ("The Discord user ID should be digits only, so it "
                                        "wasn't saved.")
    return errors


def save_contact(jellyfin_user_id, email=None, discord_id=None):
    """Stores a contact detail and pushes it to Seerr. Returns (ok, message).

    Seerr is where this data belongs - people fill it in once there, and Seerr uses it
    for its own notifications - so anything entered in this portal is written back
    rather than kept as a private second copy that drifts. It's still stored locally
    too: the delivery task reads the local copy, and it must keep working when Seerr is
    down or when the account isn't linked at all.

    A failed write-back is reported, not swallowed, but does not undo the local save -
    losing what somebody just typed because another service was unreachable would be
    the worse outcome."""
    fields = {}
    if email is not None:
        email = email.strip()
        # Checked here, not only inside push_seerr_contact(), because that one runs
        # exclusively for users who have a Seerr account linked - so an unlinked user
        # could save anything at all and only find out when a notification silently
        # failed. Blank stays legal: clearing the field is a real thing to want.
        errors = contact_errors(email=email)
        if errors:
            return False, errors["notify_email"]
        fields["notify_email"] = email
    if discord_id is not None:
        errors = contact_errors(discord_id=discord_id)
        if errors:
            return False, errors["notify_discord_id"]
        fields["notify_discord_id"] = discord_id.strip()
    if not fields:
        return True, ""
    db.set_user_preferences(jellyfin_user_id, **fields)

    integration = seerr_integration()
    # Live: about to write to this person's Seerr account, so the link that decides
    # which account is asked for now rather than read from the hourly mirror.
    account = find_seerr_account(jellyfin_user_id, live=True) if integration else None
    if not account:
        return True, ("Saved here. Your Jellyfin account isn't linked to a Seerr one, so "
                      "there's nowhere to copy it to.")
    try:
        integrations.push_seerr_contact(
            integration["base_url"], integration["api_key"], account["id"],
            email=fields.get("notify_email"), discord_id=fields.get("notify_discord_id"))
    except (requests.RequestException, ValueError) as e:
        _logger.warning("Saved contact details locally but could not push them to Seerr: %s", e)
        return False, ("Saved here, but Seerr couldn't be updated "
                       f"({integrations.describe_request_error(e)}).")

    db.set_user_preferences(jellyfin_user_id, seerr_user_id=account["id"])
    db.upsert_seerr_contact(jellyfin_user_id, account["id"],
                             email=fields.get("notify_email"),
                             discord_id=fields.get("notify_discord_id"),
                             display_name=account["display_name"])
    _invalidate_seerr_account_cache(jellyfin_user_id)
    return True, "Saved, and copied to your Seerr account."


def needs_contact_details(user_id):
    """Whether this person has nowhere to be reached, and hasn't said they'd rather not
    be asked. Drives the one-time prompt after signing in."""
    if not is_enabled():
        return False
    if db.get_user_preferences(user_id).get("contact_prompt_dismissed"):
        return False
    email, discord_id = contact_for(user_id)
    return not (email or discord_id)


def sync_seerr_contacts():
    """Body of the `seerr_contact_sync` scheduled task.

    Refreshes the local mirror of what Seerr holds. Same shape and same reasoning as the
    Jellyfin user sync: replaced wholesale on success, left completely alone on failure,
    and only users with a real jellyfinUserId link are stored - matching by name or email
    would eventually attach one person's contact details to another."""
    integration = seerr_integration()
    if integration is None:
        raise scheduler.TaskSkipped(
            "No enabled Jellyseerr/Overseerr integration - add one under Integrations.")
    # Discord IDs live on a per-user sub-resource, not the user list, so the sync has to
    # ask for them explicitly - that is exactly why email synced and Discord never did.
    users = integrations.fetch_seerr_users(integration["base_url"], integration["api_key"],
                                            with_notification_settings=True)
    linked = [{"jellyfin_user_id": u["jellyfin_user_id"], "seerr_user_id": u["id"],
               "display_name": u["display_name"], "email": u["email"],
               "discord_id": u["discord_id"]}
              for u in users if u["jellyfin_user_id"]]
    db.replace_seerr_contacts(linked)
    with_contact = sum(1 for c in linked if c["email"] or c["discord_id"])
    return (f"Cached {len(linked)} linked Seerr account(s) of {len(users)}; "
            f"{with_contact} have contact details.")


scheduler.register(
    "seerr_contact_sync",
    "Seerr contact sync",
    "Mirrors the email and Discord ID each linked Seerr account holds, so per-user "
    "notifications can be delivered without calling Seerr - and keep working while it's "
    "down. Only accounts Seerr has linked to a Jellyfin user are stored.",
    sync_seerr_contacts,
    default_interval_minutes=60,
)


# ---------------------------------------------------------------------------
# One-off admin-initiated sends (test notifications, a direct message) - always
# immediate, always bypassing the recipient's channel preferences. Both are explicit
# one-to-one admin actions, not automated events, so the only thing that can stop one
# is the person having no contact detail on that channel at all. Callers run these
# synchronously in the request, the same sanctioned exception admin_notifications_test()
# already uses: both discord_bot.send_dm() and notifications.send_email() carry their
# own hard timeouts, so this is bounded, and the admin gets the real error back
# ("Discord refused the DM...") instead of a queued row they'd have to go check.
# ---------------------------------------------------------------------------
def _dm_text(subject, body):
    """A DM: bold subject line, then the Markdown body in Discord's dialect (alerts
    become quotes, relative links absolute), capped at Discord's 2000 characters."""
    text = f"**{subject}**\n{markdown_render.to_discord(body, db.public_url())}"
    return text if len(text) <= 2000 else text[:1999] + "…"


def send_direct(user_id, channel, subject, body, kind="message"):
    """Sends one message to one person on one channel right now. Returns (ok, detail).

    channel is 'discord' or 'email'. Never touches EVENT_CHANNEL_PREFERENCE - this is
    not a queued, preference-gated notification. `kind` is "message" or "test"."""
    email, discord_id = contact_for(user_id)
    if channel == "discord":
        if not discord_id:
            return False, "This person has no Discord ID on file."
        return discord_bot.send_dm(discord_id, _dm_text(subject, body))
    if channel == "email":
        if not email:
            return False, "This person has no email address on file."
        if notifications.send_email(subject, body, recipients=[email], kind=kind,
                                    audience="direct"):
            return True, f"Sent to {email}."
        return False, "Send failed (see the log)."
    raise ValueError(f"Unknown channel: {channel}")


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------
def deliver(row):
    """Sends one queued notification. Returns (ok, detail).

    Each channel is gated independently against its own preference column (see
    EVENT_CHANNEL_PREFERENCE) - someone who wants an event by email but not Discord (or
    the other way around) must get exactly that, not both or neither. "Nowhere to send
    it" counts as done, not as a failure to retry: the person has no contact details or
    has every applicable channel switched off, and neither is fixed by trying again in
    two minutes."""
    channel_prefs = EVENT_CHANNEL_PREFERENCE.get(row["event"], {})
    prefs = db.get_user_preferences(row["user_id"])
    # Through contact_for(), not prefs directly: someone whose details Seerr knows but
    # who has never typed them into this portal has a perfectly good address on file,
    # and reading only the preferences row meant every automated notification to them
    # was dropped as "no contact details" - while the admin's own Send-test button,
    # which already went through contact_for(), reached them without trouble. Every
    # other caller here resolves contact details this way; this one was the exception.
    email, discord_id = contact_for(row["user_id"])

    email_pref = channel_prefs.get("email")
    discord_pref = channel_prefs.get("discord")
    send_email = bool(email) and email_pref is not None and prefs.get(email_pref)
    if row["event"] in SEERR_SOURCED_EVENTS and not seerr_email_enabled():
        send_email = False
    suppressed_as_duplicate = (send_email and row["event"] in ADMIN_ALERTED_EVENTS
                               and _already_on_admin_alert_list(email))
    if suppressed_as_duplicate:
        send_email = False
    send_discord = bool(discord_id) and discord_pref is not None and prefs.get(discord_pref)

    if not send_email and not send_discord:
        if suppressed_as_duplicate:
            return True, "already covered by the admin alert email"
        if not email and not discord_id:
            return True, "no contact details"
        return True, "recipient has this switched off"

    delivered, errors = [], []
    if send_discord:
        ok, error = discord_bot.send_dm(discord_id, _dm_text(row["subject"], row["body"]))
        delivered.append("discord") if ok else errors.append(f"discord: {error}")
    if send_email:
        kind, action = EVENT_EMAIL_STYLE.get(row["event"], ("info", None))
        if notifications.send_email(row["subject"], row["body"], recipients=[email], kind=kind,
                                    tone=row.get("tone") or None, action=action, audience="user"):
            delivered.append("email")
        else:
            errors.append("email: send failed (see the log)")

    if delivered:
        # Partial success counts as sent. Retrying would re-deliver to the channel that
        # already worked, which is worse than one missing copy on the other.
        return True, ", ".join(delivered) + ("; " + "; ".join(errors) if errors else "")
    return False, "; ".join(errors) or "no channel available"


def run_delivery_task():
    """Body of the `user_notifications` scheduled task."""
    if not is_enabled():
        raise scheduler.TaskSkipped(
            "Per-user notifications are switched off - enable them under Notifications.")

    pending = db.pending_notifications()
    if not pending:
        db.prune_notification_queue()
        return "Nothing waiting."

    sent, failed = 0, 0
    for row in pending:
        try:
            ok, detail = deliver(row)
        except Exception as e:
            _logger.exception("Delivering notification %s failed", row["id"])
            ok, detail = False, str(e)
        if ok:
            db.mark_notification_sent(row["id"])
            sent += 1
        else:
            db.mark_notification_failed(row["id"], detail)
            failed += 1
    db.prune_notification_queue()

    message = f"Delivered {sent}."
    if failed:
        message += (f" {failed} failed and will be retried "
                    f"(up to {db.MAX_NOTIFICATION_ATTEMPTS} attempts).")
    return message


scheduler.register(
    TASK_NAME,
    "Per-user notifications",
    "Delivers queued notifications to the people they're about - a reply to their "
    "problem report, their report becoming an incident, a request of theirs moving on, "
    "or maintenance they asked to hear about. Sending happens here rather than in the "
    "request that triggered it, so nothing in the admin panel ever waits on an email.",
    run_delivery_task,
    default_interval_minutes=2,
)
