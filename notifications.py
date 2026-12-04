"""
notifications.py — best-effort outbound push notifications (Discord webhook, ntfy,
email). Fire-and-forget: any failure (unreachable, misconfigured, timeout, encoding
oddities) is caught and logged, never raised - a notification failing must never break
the action that triggered it, whether that's the background health-check loop or an
admin submitting a form.

Adding a channel means touching exactly two things in this file, and they are kept
adjacent on purpose: `notify()` (so it actually sends) and `channel_summary()` (so the
admin page knows it exists). A channel that sends perfectly but is invisible on
/admin/notifications, or vice versa, is the failure mode that split causes.
"""
import logging
import smtplib
import ssl
import threading
from email.message import EmailMessage
from datetime import datetime, timezone
from email.utils import formatdate, make_msgid, parseaddr

import requests

import config
import db
import markdown_render
import message_style

_logger = logging.getLogger(__name__)

TIMEOUT = 5


RECIPIENTS_SETTING = "smtp_recipients"


def email_recipients():
    """The admin alert recipients. Comma-separated, blanks dropped, so a trailing comma
    or a stray space isn't an empty address.

    Stored as a DB setting rather than an env var, unlike the rest of the SMTP block.
    That is a deliberate split rather than an inconsistency: the host, username and
    password are credentials and static deployment config, whereas *who gets told* is a
    routine choice an admin changes without wanting to edit a file and restart - exactly
    the distinction this project's config split is built on.

    PORTAL_SMTP_TO is still read as the fallback, so an install that set it before this
    moved keeps working untouched until someone edits the list in the admin panel."""
    try:
        raw = db.get_setting(RECIPIENTS_SETTING, "")
    except Exception:
        # notify() is documented as never raising - it is called from the background
        # health-check thread, where an exception would take the whole check cycle down
        # over a notification. Reading a setting is a new way for that to happen, so a
        # database that isn't there or isn't readable falls back to the env var rather
        # than propagating.
        _logger.warning("Could not read the email recipient list; falling back to PORTAL_SMTP_TO")
        raw = ""
    if not raw.strip():
        raw = config.SMTP_TO
    return [address.strip() for address in raw.split(",") if address.strip()]


def normalize_recipients(raw):
    """Cleans admin-entered input (mixed commas/newlines/whitespace) into a canonical
    comma-separated string, the same shape the Discord ID lists use."""
    parts = [p.strip() for p in (raw or "").replace("\n", ",").split(",") if p.strip()]
    return ", ".join(parts)


def email_configured():
    """Email needs three things to work at all. A half-filled block counts as "not set
    up" rather than as a channel that fails on every send - the admin page can then say
    so, instead of the log filling with the same error every time a service blips."""
    return bool(config.SMTP_HOST and config.SMTP_FROM and email_recipients())


def channel_summary():
    """What delivery channels exist and whether each one is set up.

    Lives here rather than in the admin route so that adding a channel is a change to
    this module alone - see the module docstring."""
    return [
        {"key": "discord",
         "label": "Discord webhook",
         "description": "Posts to one Discord channel. Separate from the Discord bot - "
                        "a webhook is a one-way URL and needs no bot in your server.",
         "env_var": "PORTAL_DISCORD_WEBHOOK_URL",
         "configured": bool(config.DISCORD_WEBHOOK_URL)},
        {"key": "ntfy",
         "label": "ntfy",
         "description": "Push notification to your phone via ntfy.sh or your own ntfy server.",
         "env_var": "PORTAL_NTFY_URL",
         "configured": bool(config.NTFY_URL)},
        {"key": "email",
         "label": "Email",
         "description": "Sent through your own SMTP server or provider. Needs a host, a "
                        "from-address and at least one recipient before it counts as set up. "
                        "Recipients are set below; the rest is in .env.",
         "env_var": "PORTAL_SMTP_HOST",
         "configured": email_configured()},
    ]


def notify(title, message, *, allow_mentions=True, kind="info", tone=None, facts=None,
           action=("Open the status page", "/")):
    """Sends `title`/`message` to every configured channel. No-op if none are set.

    `message` is Markdown (markdown_render): each channel renders it its own way.
    `kind`/`tone` pick the colours, label and urgency (message_style.KINDS); `facts`
    is a list of (label, value) rows and `action` a (label, path) button, both shown
    where the channel can show them. Links need the public address (db.public_url()).

    allow_mentions=False is for a message carrying text a stranger wrote (the public
    report form): Discord then pings nobody, whatever "@everyone" or role mention the
    text contains. Everything else keeps the default, so its posts are unchanged."""
    style = {"kind": kind, "tone": tone, "facts": facts, "action": action}
    if config.DISCORD_WEBHOOK_URL:
        _send_discord(title, message, allow_mentions=allow_mentions, **style)
    if config.NTFY_URL:
        _send_ntfy(title, message, **style)
    if email_configured():
        send_email(title, message, **style)


def notify_async(title, message, **kwargs):
    """Fires notify() on its own one-shot daemon thread instead of inline - same
    shape as routes/admin_content.py's _send_announcement_discord() and app.py's _restart_process() delayed action,
    applied here because notify() itself can block on up to three sequential
    outbound calls (Discord webhook, ntfy, SMTP - each with its own multi-second
    timeout) and several of its callers are request handlers, including /report,
    which is reachable by anyone with no login at all.

    notify() is already fire-and-forget from every caller's point of view - nothing
    reads a return value or shows delivery status in the response - so moving the
    call off the request thread changes nothing about what happens, only how long
    the request waits for it to."""
    threading.Thread(target=notify, args=(title, message), kwargs=kwargs,
                     daemon=True).start()


def discord_embed(title, message, *, kind="info", tone=None, facts=None, action=None):
    """An alert as a Discord embed (a plain dict, as the webhook API takes it): coloured
    and labelled by kind like the email, Markdown rendered for Discord, facts as inline
    fields, and the action as the title's link - webhooks can't carry buttons."""
    style = message_style.kind_for(kind, tone)
    base_url = db.public_url()
    embed = {
        "title": f"{style.emoji} {title}"[:256],
        "description": markdown_render.to_discord(message, base_url)[:4000],
        "color": style.discord,
        "footer": {"text": _site_name()[:200]},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if facts:
        embed["fields"] = [{"name": str(k)[:256], "value": str(v)[:1024] or "-", "inline": True}
                           for k, v in facts[:10]]
    if action:
        target = action[1]
        url = target if target.startswith(("http://", "https://")) else (
            base_url + target if base_url else "")
        if url:
            embed["url"] = url
    return embed


def _send_discord(title, message, allow_mentions=True, **style):
    payload = {"embeds": [discord_embed(title, message, **style)]}
    if not allow_mentions:
        payload["allowed_mentions"] = {"parse": []}
    try:
        requests.post(config.DISCORD_WEBHOOK_URL, json=payload, timeout=TIMEOUT)
    except Exception as e:
        _logger.warning("Discord webhook failed: %s", e)


def ntfy_request(title, message, *, kind="info", tone=None, facts=None, action=None):
    """(headers, body) for one ntfy push.

    Priority and tags come from message_style.KINDS, so an outage buzzes louder than a
    recovery and shows its emoji. The body is plain text (markdown_render.to_plain):
    phone apps don't all render Markdown. The title goes in the Title header when it is
    plain ASCII; otherwise it stays as the body's first line, because ntfy requires
    non-ASCII header values to be RFC 2047-encoded and a service name with an accent or
    emoji would otherwise raise before the request is even sent. `Click` opens the
    action's page when the public address is known."""
    style = message_style.kind_for(kind, tone)
    base_url = db.public_url()
    body = markdown_render.to_plain(message, base_url)
    if facts:
        body += "\n\n" + "\n".join(f"{k}: {v}" for k, v in facts)
    headers = {"Priority": str(style.ntfy_priority), "Tags": style.ntfy_tags}
    title = " ".join(str(title).splitlines())
    if title.isascii():
        headers["Title"] = title
    else:
        body = f"{title}\n{body}"
    if action:
        target = action[1]
        url = target if target.startswith(("http://", "https://")) else (
            base_url + target if base_url else "")
        if url and url.isascii():
            headers["Click"] = url
    return headers, body


def _send_ntfy(title, message, **style):
    try:
        headers, body = ntfy_request(title, message, **style)
        requests.post(config.NTFY_URL, data=body.encode(), headers=headers, timeout=TIMEOUT)
    except Exception as e:
        _logger.warning("ntfy failed: %s", e)


def _site_name():
    try:
        return db.get_setting("site_name", "Server") or "Server"
    except Exception:
        return "Server"


def build_email(subject, message, recipients, *, kind="info", tone=None, facts=None,
                action=None, audience="admin"):
    """A multipart/alternative message: plain text first, then the HTML layout from
    message_style.render_email() - both built from the same Markdown `message`.

    Built without Jinja on purpose: this module deliberately doesn't import Flask - it's
    called from the background health-check thread, where there is no request or app
    context to render a template in. render_email() escapes every interpolated value;
    nothing is ever marked safe.

    Plain text is set first because in multipart/alternative the *last* part is the
    preferred one, so this offers HTML to clients that want it and text to those that
    don't, which is the right way round.

    Date and Message-ID are set here because nothing else does: smtplib sends exactly
    the headers it is given, and a message without them scores worse with spam filters
    (and some servers add a Message-ID that names the relay, not us)."""
    # A header can't contain a line break (EmailMessage raises ValueError), and callers
    # such as /api/notify/* pass free text; flatten it rather than let notify() raise.
    subject = " ".join(str(subject).splitlines())
    html_body, text_body = message_style.render_email(
        subject, message, kind=kind, tone=tone, facts=facts, action=action,
        audience=audience, site_name=_site_name(), base_url=db.public_url())
    email = EmailMessage()
    email["Subject"] = subject
    email["From"] = config.SMTP_FROM
    email["To"] = ", ".join(recipients)
    email["Date"] = formatdate(localtime=True)
    email["Message-ID"] = make_msgid(domain=_sender_domain())
    email.set_content(text_body)
    email.add_alternative(html_body, subtype="html")
    return email


def _sender_domain():
    """The From address's domain, for the Message-ID - so it identifies the sender
    rather than this machine's hostname (often something like DESKTOP-1A2B3C)."""
    address = parseaddr(config.SMTP_FROM or "")[1]
    domain = address.rpartition("@")[2].strip()
    return domain or None


def send_email(subject, message, recipients=None, *, kind="info", tone=None, facts=None,
               action=None, audience=None):
    """Sends one email. `recipients` defaults to the admin alert list, and is a
    parameter so per-user notifications can reuse this without going near PORTAL_SMTP_TO.
    `audience` picks the footer ("admin", "user", "direct"); left out, it follows from
    whether `recipients` was given.

    Best-effort like every other channel here: returns True/False rather than raising,
    so a caller that wants to record delivery can, and one that doesn't can ignore it."""
    explicit_recipients = recipients
    recipients = recipients if recipients is not None else email_recipients()
    # Last line of defence, and the only one that covers the admin recipient list too -
    # that is a free-text field, and a typo there used to reach the SMTP server and come
    # back as a 553 with the address mangled past recognition. Refusing here means the
    # log names the value we actually refused, which is the thing you need to fix it.
    deliverable = [r for r in recipients if db.looks_like_email(r)]
    rejected = [r for r in recipients if not db.looks_like_email(r)]
    if rejected:
        _logger.warning("Not an email address, so not sent to: %s", ", ".join(repr(r) for r in rejected))
    recipients = deliverable
    if not (config.SMTP_HOST and config.SMTP_FROM and recipients):
        return False
    if audience is None:
        audience = "admin" if explicit_recipients is None else "user"
    email = build_email(subject, message, recipients, kind=kind, tone=tone, facts=facts,
                        action=action, audience=audience)
    try:
        with _smtp_connection() as smtp:
            if config.SMTP_USERNAME:
                smtp.login(config.SMTP_USERNAME, config.SMTP_PASSWORD)
            smtp.send_message(email)
        return True
    except Exception as e:
        # Including the recipients would put addresses in the log on every failure;
        # the count is enough to tell "one address is wrong" from "SMTP is down".
        _logger.warning("Email to %d recipient(s) failed: %s", len(recipients), e)
        return False


def _smtp_connection():
    """The connection, per PORTAL_SMTP_SECURITY.

    'ssl' wraps the socket from the start (implicit TLS, usually port 465); 'starttls'
    connects in the clear and upgrades (the common case, port 587); anything else is
    unencrypted, which is only reasonable for a relay on the same machine or LAN.
    An unrecognised value is treated as starttls rather than silently downgrading to
    plaintext - failing to connect is a far better outcome than quietly sending
    credentials in the clear."""
    context = ssl.create_default_context()
    if not config.SMTP_VERIFY_TLS:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if config.SMTP_SECURITY == "ssl":
        return smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT,
                                 timeout=config.SMTP_TIMEOUT_SECONDS, context=context)
    smtp = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT,
                         timeout=config.SMTP_TIMEOUT_SECONDS)
    if config.SMTP_SECURITY != "none":
        smtp.starttls(context=context)
    return smtp
