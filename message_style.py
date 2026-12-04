"""How a notification looks, per kind of message, on every channel - and the HTML email
layout itself.

One table (`KINDS`) holds each kind's label, emoji and colours, plus the Discord embed
colour and the ntfy priority/tags, so an incident is red in the email, red in Discord
and loud on the phone without three lists to keep in step. `TONES` overrides the
colour for messages that carry their own severity (an announcement's type).

`render_email()` builds both parts of an email from a Markdown body. Like
notifications.py, this module imports no Flask: it runs on the health-check thread,
where there is no app context to render a Jinja template in. Every interpolated value
is escaped with html.escape(); the body comes from markdown_render.to_email_html(),
which escapes raw HTML itself.

The layout is table-based with inline styles on purpose: that is what Gmail and
Outlook reliably render. The <style> block only adds the dark-mode overrides for the
clients that honour prefers-color-scheme (Apple Mail, Outlook.com); everywhere else the
light version stands on its own. It loads nothing remote - no images, no fonts - so
it renders the same behind Cloudflare Access as anywhere.
"""
import html
from dataclasses import dataclass

import markdown_render


@dataclass(frozen=True)
class Kind:
    label: str
    emoji: str
    band: str          # the coloured strip under the header
    pill_bg: str
    pill_fg: str
    discord: int       # embed colour
    ntfy_priority: int  # 1 (min) .. 5 (max); 3 is ntfy's default
    ntfy_tags: str


_RED = dict(band="#e5484d", pill_bg="#ffe4e9", pill_fg="#c0213f", discord=0xED4245)
_GREEN = dict(band="#2fb67c", pill_bg="#dcf5ea", pill_fg="#137a4f", discord=0x3BA55C)
_AMBER = dict(band="#f0a020", pill_bg="#fff3dc", pill_fg="#9a6200", discord=0xFAA61A)
_PURPLE = dict(band="#8b6cf0", pill_bg="#ece6fc", pill_fg="#5b3cc4", discord=0x9B84EE)
_BLUE = dict(band="#6c8cff", pill_bg="#e8edff", pill_fg="#3f5fe0", discord=0x6C8CFF)
_GREY = dict(band="#9ca3af", pill_bg="#f1f3f5", pill_fg="#4b5563", discord=0x99AAB5)

KINDS = {
    "down": Kind("Down", "🔴", ntfy_priority=4, ntfy_tags="rotating_light", **_RED),
    "recovered": Kind("Recovered", "🟢", ntfy_priority=3, ntfy_tags="white_check_mark", **_GREEN),
    "incident": Kind("Incident", "🚨", ntfy_priority=4, ntfy_tags="rotating_light", **_RED),
    "incident_update": Kind("Incident update", "📝", ntfy_priority=3, ntfy_tags="memo", **_AMBER),
    "maintenance": Kind("Maintenance", "🛠", ntfy_priority=3, ntfy_tags="hammer_and_wrench", **_PURPLE),
    "warning": Kind("Warning", "⚠️", ntfy_priority=4, ntfy_tags="warning", **_AMBER),
    "report": Kind("Problem reported", "🚩", ntfy_priority=3, ntfy_tags="triangular_flag_on_post", **_AMBER),
    "announcement": Kind("Announcement", "📣", ntfy_priority=3, ntfy_tags="loudspeaker", **_BLUE),
    "your_report": Kind("Your report", "💬", ntfy_priority=3, ntfy_tags="speech_balloon", **_BLUE),
    "your_request": Kind("Your request", "🎬", ntfy_priority=3, ntfy_tags="clapper", **_GREEN),
    "message": Kind("Message", "✉️", ntfy_priority=3, ntfy_tags="envelope", **_BLUE),
    "test": Kind("Test", "🧪", ntfy_priority=2, ntfy_tags="test_tube", **_GREY),
    "info": Kind("Notice", "ℹ️", ntfy_priority=3, ntfy_tags="information_source", **_BLUE),
}

# An announcement's type (and anything else with its own severity) recolours its kind.
TONES = {"info": _BLUE, "success": _GREEN, "warning": _AMBER, "critical": _RED}
_TONE_PRIORITY = {"warning": 4, "critical": 5}


def kind_for(kind, tone=None):
    """The Kind to draw, with `tone`'s colours (and urgency) applied when given."""
    base = KINDS.get(kind) or KINDS["info"]
    if tone in TONES:
        colours = TONES[tone]
        base = Kind(base.label, base.emoji, colours["band"], colours["pill_bg"], colours["pill_fg"],
                    colours["discord"], max(base.ntfy_priority, _TONE_PRIORITY.get(tone, 0)),
                    base.ntfy_tags)
    return base


# Who an email is for decides its footer - and the footer is the answer to "why am I
# getting this", which is the one question every automated email has to answer.
AUDIENCES = ("admin", "user", "direct")


def _link(base_url, path):
    return (base_url.rstrip("/") + path) if base_url else ""


def _footer(audience, site_name, base_url):
    """(html, text) for the footer."""
    site = html.escape(site_name)
    if audience == "admin":
        manage = _link(base_url, "/admin/notifications")
        text = f"You're on the admin alert list of {site_name}."
        body = f"You're on the admin alert list of {site}."
        if manage:
            body += f' <a href="{html.escape(manage)}" style="color:#9ca3af;">Manage alerts</a>'
            text += f" Manage alerts: {manage}"
    elif audience == "user":
        account = _link(base_url, "/account")
        text = f"You get this because of your notification settings on {site_name}."
        body = f"You get this because of your notification settings on {site}."
        if account:
            body += f' <a href="{html.escape(account)}" style="color:#9ca3af;">Change them</a>'
            text += f" Change them: {account}"
        else:
            body += " Sign in and open your account page to change them."
            text += " Sign in and open your account page to change them."
    else:
        text = f"Sent to you by the admin of {site_name}."
        body = f"Sent to you by the admin of {site}."
    return body, text


def _facts(facts):
    if not facts:
        return "", ""
    rows, lines = [], []
    for label, value in facts:
        rows.append(
            f'<tr><td class="em-fact-k" style="padding:7px 12px 7px 0;border-top:1px solid #f0f1f4;'
            f'color:#6b7280;width:38%;vertical-align:top;">{html.escape(str(label))}</td>'
            f'<td class="em-fact-v" style="padding:7px 0;border-top:1px solid #f0f1f4;color:#111827;'
            f'font-weight:600;vertical-align:top;">{html.escape(str(value))}</td></tr>')
        lines.append(f"{label}: {value}")
    table = ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
             'style="border-collapse:collapse;margin:4px 0 16px;font-size:14px;">'
             + "".join(rows) + "</table>")
    return table, "\n".join(lines)


def _button(action, base_url, style):
    """`action` is (label, path-or-absolute-url). No public address and a relative
    path means no button: a link that only works on the server's own network is
    worse than none."""
    if not action:
        return "", ""
    label, target = action
    url = target if target.startswith(("http://", "https://")) else _link(base_url, target)
    if not url:
        return "", ""
    button = (f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:6px 0 18px;">'
              f'<tr><td style="border-radius:7px;background:{style.band};">'
              f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer" '
              f'style="display:inline-block;padding:11px 20px;font-size:14px;font-weight:600;'
              f'color:#ffffff;text-decoration:none;border-radius:7px;">{html.escape(label)} &rarr;</a>'
              f'</td></tr></table>')
    return button, f"{label}: {url}"


_DARK_CSS = """
:root { color-scheme: light dark; supported-color-schemes: light dark; }
@media (prefers-color-scheme: dark) {
  .em-bg { background:#0b0d12 !important; }
  .em-card { background:#12151c !important; border-color:#232833 !important; }
  .em-brand { color:#e4e7ec !important; border-color:#1b1f29 !important; }
  .em-body, .em-body p, .em-body li { color:#c9ced8 !important; }
  .em-title, .em-body h1, .em-body h2, .em-body h3, .em-body h4, .em-fact-v { color:#e4e7ec !important; }
  .em-fact-k { color:#7b8494 !important; }
  .em-fact-k, .em-fact-v { border-color:#1b1f29 !important; }
  .em-foot { color:#6b7280 !important; border-color:#1b1f29 !important; }
  .em-body code, .em-body pre { background:#181c25 !important; border-color:#232833 !important; color:#e4e7ec !important; }
  .em-body .md-alert { background:#181c25 !important; }
  .em-body .md-alert, .em-body .md-alert p { color:#e4e7ec !important; }
}
"""


def render_email(subject, body, *, kind="info", tone=None, facts=None, action=None,
                 audience="admin", site_name="Status Portal", base_url=""):
    """(html, text) for one email.

    `body` is Markdown. `facts` is a list of (label, value) rows shown as a small
    table; `action` a (label, path) button. Relative links and the button need
    `base_url` (the public address); without it they are left out rather than broken.
    """
    style = kind_for(kind, tone)
    subject = " ".join(str(subject).splitlines())
    body = body or ""
    body_html = markdown_render.to_email_html(body, base_url)
    body_text = markdown_render.to_plain(body, base_url)
    facts_html, facts_text = _facts(facts)
    button_html, button_text = _button(action, base_url, style)
    footer_html, footer_text = _footer(audience if audience in AUDIENCES else "admin",
                                       site_name, base_url)
    preheader = (body_text.split("\n", 1)[0] if body_text else facts_text.split("\n", 1)[0])[:140]
    site = html.escape(site_name)

    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">
<title>{html.escape(subject)}</title>
<style>{_DARK_CSS}</style></head>
<body class="em-bg" style="margin:0;padding:0;background:#f3f4f6;">
<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">{html.escape(preheader)}</div>
<table role="presentation" class="em-bg" width="100%" cellpadding="0" cellspacing="0" style="background:#f3f4f6;">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" class="em-card" width="100%" cellpadding="0" cellspacing="0"
 style="max-width:560px;background:#ffffff;border:1px solid #e5e7eb;border-radius:10px;border-collapse:separate;
 font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
<tr><td class="em-brand" style="padding:16px 24px;font-size:15px;font-weight:700;color:#111827;border-bottom:1px solid #eef0f3;">
<span style="color:#6c8cff;">&#9679;</span>&nbsp; {site}</td></tr>
<tr><td style="height:4px;line-height:4px;font-size:0;background:{style.band};">&nbsp;</td></tr>
<tr><td class="em-body" style="padding:22px 24px 6px;font-size:15px;line-height:1.55;color:#1f2937;">
<span style="display:inline-block;font-size:11px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;
 padding:3px 9px;border-radius:999px;background:{style.pill_bg};color:{style.pill_fg};">{style.emoji}&nbsp; {html.escape(style.label)}</span>
<h1 class="em-title" style="margin:10px 0 12px;font-size:21px;line-height:1.3;color:#111827;">{html.escape(subject)}</h1>
{body_html}
{facts_html}
{button_html}
</td></tr>
<tr><td class="em-foot" style="padding:14px 24px 18px;font-size:12px;line-height:1.5;color:#9ca3af;border-top:1px solid #f0f1f4;">
{footer_html}<br>Sent by Status Portal.</td></tr>
</table>
</td></tr></table>
</body></html>"""

    text_parts = [subject, body_text, facts_text, button_text]
    text = "\n\n".join(p for p in text_parts if p)
    text += f"\n\n-- \n{footer_text}\nSent by Status Portal."
    return page, text
