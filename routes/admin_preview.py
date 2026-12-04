"""Previews of what a message will look like before it is published or sent: on the
page, as an email, on Discord. Every preview goes through the exact function the real
send uses (markdown_render, message_style.render_email via notifications.build_email,
notifications.discord_embed, discord_bot.announcement_embed / build_status_data), so a
preview can't drift from the real thing.

Two routes: POST /admin/preview (the "Preview" buttons next to every message box,
answered as JSON for static/js/admin_md_tools.js) and GET /admin/notifications/preview
(every email and Discord message the portal sends, with sample data).
"""
import html
import re
from datetime import datetime, timezone

from flask import jsonify, render_template, request

import db
import discord_bot
import markdown_render
import message_style
import notifications
from app import app, login_required

# What each message box turns into when it's sent, per preview target. `context` comes
# from the box's data-md-context; anything else is refused rather than guessed.
CONTEXTS = ("announcement", "incident", "incident_update", "maintenance", "info", "direct", "reply")
TARGETS = ("page", "email", "discord")
MAX_PREVIEW_CHARS = 20000


def _site_name():
    return db.get_setting("site_name", "Server")


_DISCORD_TS_RE = re.compile(r"<t:(\d+):([a-zA-Z])>")


def _discord_timestamps_as_text(text):
    """Discord renders <t:...> in the reader's own time zone; a preview here can only
    show it in UTC, labelled as such, or as a relative time."""
    now = datetime.now(timezone.utc)

    def repl(match):
        when = datetime.fromtimestamp(int(match.group(1)), timezone.utc)
        if match.group(2) == "R":
            seconds = int((now - when).total_seconds())
            future = seconds < 0
            seconds = abs(seconds)
            if seconds < 60:
                amount = "a few seconds"
            elif seconds < 3600:
                amount = f"{seconds // 60} minutes"
            elif seconds < 172800:
                amount = f"{seconds // 3600} hours"
            else:
                amount = f"{seconds // 86400} days"
            return f"in {amount}" if future else f"{amount} ago"
        if match.group(2) == "t":
            return when.strftime("%H:%M")
        return when.strftime("%a %d %b %Y %H:%M UTC")
    return _DISCORD_TS_RE.sub(repl, text)


def discord_markdown_to_html(text):
    """How Discord would show its own Markdown, approximately - through the same safe
    renderer the site uses (Discord's syntax is a subset of what it understands)."""
    return markdown_render.to_html(_discord_timestamps_as_text(text or ""))


def _embed_view(embed):
    """An embed dict (webhook / from_dict shape) -> what discord_preview.html draws."""
    return {
        "title": embed.get("title", ""),
        "url": embed.get("url", ""),
        "description_html": discord_markdown_to_html(embed.get("description", "")),
        "color": f"#{int(embed.get('color', 0x6C8CFF)):06x}",
        "fields": [{"name": f["name"], "value_html": discord_markdown_to_html(f["value"]),
                    "inline": f.get("inline", False)} for f in embed.get("fields", [])],
        "footer": (embed.get("footer") or {}).get("text", ""),
        "code_html": "",
    }


def status_embeds_view(data):
    """build_status_data()'s output drawn the way build_embeds() lays it out."""
    status = {
        "title": data["headline"],
        "url": "",
        "description_html": discord_markdown_to_html(" · ".join(
            p for p in (data["site_name"], data["summary"], f"updated <t:{data['updated']}:R>") if p)),
        "color": {"operational": "#2ecc71", "slow": "#e67e22", "degraded": "#f1c40f",
                  "down": "#e74c3c", "maintenance": "#9b59b6"}.get(data["overall"], "#2ecc71"),
        "fields": [{"name": heading, "value_html": discord_markdown_to_html("\n".join(lines)),
                    "inline": inline} for heading, lines, inline in data["sections"]],
        "footer": "Updated",
        "code_html": "",
    }
    embeds = [status]
    resources = data.get("resources")
    if resources:
        block = (resources.get("block") or "").strip("`\n")
        embeds.append({
            "title": resources["title"], "url": "", "description_html": "",
            "color": "#607d8b", "footer": "",
            "code_html": html.escape(block) if block else "",
            "fields": ([{"name": "VMs", "value_html": discord_markdown_to_html(resources["vms"]),
                         "inline": False}] if resources.get("vms") else []),
        })
    return embeds


def _email_html(subject, body, **style):
    message = notifications.build_email(subject, body, ["preview@example.invalid"], **style)
    return [p for p in message.walk() if p.get_content_type() == "text/html"][0].get_content()


def _page_preview(context, text, title, tone):
    body = '<div class="md">' + markdown_render.to_html(text) + "</div>"
    if context == "announcement":
        return render_template("_preview_announcement.html", title=title, tone=tone or "info",
                               body_html=body)
    return '<div class="md-preview-page">' + body + "</div>"


def _discord_preview(context, text, title, tone, status):
    base_url = db.public_url()
    if context == "announcement":
        embed = discord_bot.announcement_embed(title or "Announcement", text, tone, base_url=base_url)
        buttons = [("Open on the status page", "")] if base_url else []
        return render_template("_discord_preview.html", embeds=[_embed_view(embed)],
                               buttons=buttons, author="Status Portal bot", plain_html="")
    if context == "incident_update":
        embed = notifications.discord_embed(
            f"Incident update — {status or 'investigating'}", f"{title}: {text}" if title else text,
            kind="recovered" if status == "resolved" else "incident_update",
            action=("Open the status page", "/"))
        return render_template("_discord_preview.html", embeds=[_embed_view(embed)],
                               buttons=[], author="Admin alerts webhook", plain_html="")
    # A direct message is a DM: plain message text, not an embed.
    dm = f"**Message from {_site_name()}**\n{markdown_render.to_discord(text, base_url)}"
    return render_template("_discord_preview.html", embeds=[], buttons=[],
                           author="Status Portal bot (DM)",
                           plain_html=discord_markdown_to_html(dm))


def _email_preview(context, text, title, tone, status):
    if context == "announcement":
        return _email_html(title or "Announcement", text, kind="announcement", tone=tone,
                           action=("Open the status page", "/"), audience="user")
    if context == "incident_update":
        return _email_html(f"Incident update — {status or 'investigating'}",
                           f"{title}: {text}" if title else text,
                           kind="recovered" if status == "resolved" else "incident_update",
                           action=("Open the status page", "/"), audience="admin")
    return _email_html(f"Message from {_site_name()}", text, kind="message", audience="direct")


# Which previews each context offers - mirrored by the buttons the templates draw.
_ALLOWED = {
    "announcement": ("page", "email", "discord"),
    "incident_update": ("page", "email", "discord"),
    "direct": ("email", "discord"),
    "incident": ("page",), "maintenance": ("page",), "info": ("page",), "reply": ("page",),
}


@app.route("/admin/preview", methods=["POST"])
@login_required
def admin_preview():
    context = request.form.get("context", "")
    target = request.form.get("target", "")
    if context not in CONTEXTS or target not in _ALLOWED.get(context, ()):
        return jsonify({"error": "Nothing to preview here."}), 400
    text = request.form.get("text", "")[:MAX_PREVIEW_CHARS]
    title = request.form.get("title", "")[:300]
    tone = request.form.get("tone", "")
    tone = tone if tone in message_style.TONES else None
    status = request.form.get("status", "")
    if status not in ("investigating", "identified", "monitoring", "resolved"):
        status = ""
    if not text.strip():
        return jsonify({"error": "Write something first."}), 400
    if target == "page":
        return jsonify({"html": _page_preview(context, text, title, tone)})
    if target == "email":
        return jsonify({"email": _email_preview(context, text, title, tone, status),
                        "note": "" if db.public_url() else
                        "Buttons and links back to the portal appear once the public "
                        "address is set (Settings)."})
    return jsonify({"html": _discord_preview(context, text, title, tone, status)})


# ---------------------------------------------------------------------------
# Every email and Discord message, with sample data
# ---------------------------------------------------------------------------
_SAMPLE_ANNOUNCEMENT = (
    "> [!WARNING]\n> Downloads in progress will be paused, not lost.\n\n"
    "I'm moving the server to a new drive. What's affected:\n"
    "- **Jellyfin** – offline about 2 hours\n- Requests – queued, processed after\n\n"
    "### When?\nSaturday 14:00–16:00 UTC.")


def _email_samples():
    now = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC").lstrip("0")
    return [
        ("Service down (admin alert)", "Jellyfin is down",
         "Jellyfin is unreachable.", dict(kind="down", facts=[("Service", "Jellyfin"), ("Detected", now)],
                                         action=("Open the status page", "/"), audience="admin")),
        ("Several services down at once", "3 services are down",
         "These stopped answering in the same check:\n\n- **Jellyfin**\n- **Sonarr**\n- **Radarr**",
         dict(kind="down", facts=[("Detected", now)], action=("Open the status page", "/"),
              audience="admin")),
        ("Recovered", "Jellyfin has recovered", "Jellyfin is answering again.",
         dict(kind="recovered", facts=[("Service", "Jellyfin"), ("Down for", "12 min")],
              action=("Open the status page", "/"), audience="admin")),
        ("Maintenance", "Maintenance started: Jellyfin, Seerr", "Jellyfin and Seerr are now under "
         "maintenance (Drive swap).", dict(kind="maintenance", action=("Open the status page", "/"),
                                           audience="user")),
        ("Low disk space", "Low disk space on Jeux (D:)", "Jeux (D:): 93% used (35 GB free)",
         dict(kind="warning", facts=[("Disk", "Jeux (D:)"), ("Used", "93%"), ("Free", "35 GB")],
              action=("Open the status page", "/"), audience="admin")),
        ("Announcement (warning type)", "Planned downtime this Saturday", _SAMPLE_ANNOUNCEMENT,
         dict(kind="announcement", tone="warning", action=("Open the status page", "/"),
              audience="user")),
        ("Reply to a report", "Your problem report got a reply",
         'The admin replied to the report you filed:\n\n> Subtitles are out of sync on episode 3\n\n'
         "Open your account page to read it and reply.",
         dict(kind="your_report", action=("Read the reply", "/account"), audience="user")),
        ("Request available", "Severance is now available",
         "Something you requested has arrived: Severance.", dict(kind="your_request", audience="user")),
        ("Direct message", f"Message from {_site_name()}", "Hi! The server will restart tonight.",
         dict(kind="message", audience="direct")),
    ]


@app.route("/admin/notifications/preview")
@login_required
def admin_notifications_preview():
    emails = [{"label": label, "html": _email_html(subject, body, **style)}
              for label, subject, body, style in _email_samples()]
    include = discord_bot.include_settings()
    status = status_embeds_view(discord_bot.build_status_data(include))
    webhook = _embed_view(notifications.discord_embed(
        "Jellyfin is down", "Jellyfin is unreachable.", kind="down",
        facts=[("Service", "Jellyfin")], action=("Open the status page", "/")))
    announcement = _embed_view(discord_bot.announcement_embed(
        "Planned downtime this Saturday", _SAMPLE_ANNOUNCEMENT, "warning",
        base_url=db.public_url()))
    links = [label for label, _url in discord_bot.build_status_data(
        {"services": False, "resources": {}})["links"]]
    return render_template("admin_notifications_preview.html", emails=emails, status_embeds=status,
                           status_buttons=links, webhook_embed=webhook,
                           announcement_embed=announcement, public_url=db.public_url(),
                           active="notifications")
