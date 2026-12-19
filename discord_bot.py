"""
discord_bot.py — optional Discord bot integration (separate from the simple Discord
webhook in notifications.py, which only ever sends one-way messages). This one is a
real bot connection: it can update its own presence/status, and/or respond to a
`/status`-style slash command in any channel by posting a status summary and then
continuously editing that same message on a timer instead of spamming new ones.

Uses application (slash) commands, not a text prefix command - Discord's own
guidance is that reading plain message text for commands requires the privileged
"Message Content" intent, which is unnecessary friction for something a slash command
does natively without it, and prefix commands aren't a valid justification for that
intent if a bot is ever large enough to need approval for it. Slash commands need no
privileged intent at all.

Fully optional and lazily loaded - this module has NO hard dependency on the
`discord.py` package. If PORTAL_DISCORD_BOT_TOKEN is unset, or discord.py isn't
installed, start() is a clean no-op and logs why. Nothing else in this app is
affected either way - app.py imports this module unconditionally, so it must never
raise merely from being imported.
"""
import asyncio
import logging
import platform
import re
import threading
import time
from datetime import datetime, timezone

import config
import db
import integrations
import monitoring
import scheduler

_logger = logging.getLogger(__name__)

# "disconnected_since" is a wall-clock float (not an ISO string like everything
# rendered through a .local-time span) because only the watchdog below reads it, to
# measure a duration - get_status() converts it for display.
_state = {"connected": False, "user": None, "last_error": None, "guilds": [],
          "disconnected_since": None}

# Serialises start()/stop()/restart(). Since the watchdog task can restart the bot
# from its own thread at the same moment an admin clicks "Restart Discord bot", the
# "is it already running" guard in start() is not enough on its own: two callers
# could both pass it before either had assigned _runtime["client"], leaving two live
# connections on one token. Re-entrant because restart() calls the other two.
_lifecycle_lock = threading.RLock()

# The running bot's client/event-loop/thread, if any - set by start(), cleared by
# stop(). Unlike _state above (a read-only snapshot for the admin page), this is
# what actually lets stop()/restart() below command the running connection to shut
# down from a different thread (the request-handling thread an admin's "restart"
# click runs on), something the original fire-and-forget start() had no way to do.
_runtime = {"client": None, "loop": None, "thread": None}

STATUS_ICON = {"operational": "🟢", "slow": "🐢", "degraded": "🟡", "maintenance": "🟣", "down": "🔴"}
STATUS_LABEL = {"operational": "Operational", "slow": "Slow", "degraded": "Degraded",
                "maintenance": "Maintenance", "down": "Down"}

# Phrasing for the bot's own presence/activity text and embed summary specifically -
# "Operational" reads like a status-page label, not something you'd say out loud.
PRESENCE_TEXT = {
    "operational": "✅ All services up!",
    "slow": "🐢 Some services are responding slowly",
    "degraded": "⚠️ Some services are degraded",
    "down": "🔴 Some services are down",
    "maintenance": "🛠 Maintenance in progress",
}
_EMBED_COLOR_NAME = {"operational": "green", "slow": "orange", "degraded": "gold",
                      "down": "red", "maintenance": "purple"}

RESOURCE_KEYS = ("cpu", "memory", "disks", "network", "gpu", "vms")
_RESOURCE_DEFAULTS = {key: "0" for key in RESOURCE_KEYS}  # all off by default, admin opts in per-item

INCLUDE_KEYS = ("services", "incidents", "announcements", "maintenance", "highload")
_INCLUDE_DEFAULTS = {"services": "1", "incidents": "1", "announcements": "1", "maintenance": "1",
                     "highload": "0"}  # opt-in, like resources - costs a live resource snapshot

# How many times _edit_tracked_status_message() retries a transient failure (e.g. a
# timed-out Discord API call) before giving up for this refresh cycle - see its
# docstring. Module-level so tests can shrink the delay instead of actually sleeping.
REFRESH_RETRY_ATTEMPTS = 3
REFRESH_RETRY_DELAY_SECONDS = 2


def get_status():
    """Read-only snapshot for the admin page - never raises, reflects whatever the
    bot thread has last reported via the module-level _state dict, plus two derived
    fields the panel needs to tell "offline" apart from "gone".

    `running` is deliberately about the *thread*, not the connection: "not connected
    but the thread is alive" means discord.py is retrying on its own, while "not
    connected and no thread" means there is nothing left to retry - two situations
    that need different responses and used to look identical on the page."""
    snapshot = dict(_state)
    thread = _runtime["thread"]
    snapshot["running"] = thread is not None and thread.is_alive()
    since = snapshot.get("disconnected_since")
    snapshot["offline_for"] = _humanize_seconds(time.time() - since) if since else None
    return snapshot


def _humanize_seconds(seconds):
    seconds = int(max(seconds, 0))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def include_settings():
    include = {key: db.get_setting(f"discordbot_include_{key}", _INCLUDE_DEFAULTS[key]) == "1"
               for key in INCLUDE_KEYS}
    include["resources"] = {key: db.get_setting(f"discordbot_resource_{key}", _RESOURCE_DEFAULTS[key]) == "1"
                             for key in RESOURCE_KEYS}
    return include


def _parse_id_list(raw):
    """Shared parsing for every comma/newline-separated Discord-ID list setting in
    this module (allowed user IDs, allowed guild/server IDs)."""
    return [part.strip() for part in (raw or "").replace("\n", ",").split(",") if part.strip()]


def allowed_user_ids():
    """Discord user IDs (as strings) permitted to invoke the slash command - parsed
    from a comma/newline-separated DB setting. An empty result means unrestricted
    (anyone in the server can use it) - this is the default, so the command keeps
    working for anyone who hasn't set this up, but it's called out clearly in the
    admin UI since leaving it unrestricted is exactly what allows the spam/abuse this
    setting exists to prevent."""
    return set(_parse_id_list(db.get_setting("discordbot_allowed_user_ids", "")))


def normalize_user_ids(raw):
    """Cleans up admin-entered input (mixed commas/newlines/whitespace, digits only
    per ID) into a canonical comma-separated string for storage/redisplay."""
    return ", ".join(_parse_id_list(raw))


def allowed_guild_ids():
    """Discord server (guild) IDs (as strings) this bot is allowed to remain in -
    parsed the same way as allowed_user_ids(). An empty result means unrestricted
    (the bot stays in any server it's invited to) - same default-open rationale as
    the user allowlist, called out in the admin UI."""
    return set(_parse_id_list(db.get_setting("discordbot_guild_whitelist", "")))


def normalize_guild_ids(raw):
    return ", ".join(_parse_id_list(raw))


def allowed_channel_ids():
    """Discord channel IDs (as strings) the slash commands are allowed to respond in
    - parsed the same way as allowed_user_ids()/allowed_guild_ids(). An empty result
    means unrestricted (any channel the bot can see), same default-open convention.
    Unlike the guild whitelist, this only refuses the command reply - it has no
    "leave" behavior, since a channel isn't something the bot can be a member of
    independently of its server."""
    return set(_parse_id_list(db.get_setting("discordbot_channel_whitelist", "")))


def normalize_channel_ids(raw):
    return ", ".join(_parse_id_list(raw))


def dm_user_ids():
    """Discord user IDs to send direct messages to (Seerr approval alerts, and the
    per-user notification path built on top of it).

    Deliberately **not** default-open, unlike the three lists above. Those decide who
    may *ask* the bot for something already public in the channel they asked from;
    this decides who the bot messages unprompted. An empty list therefore means "DM
    nobody", which is the safe direction for something that pushes rather than
    responds."""
    return _parse_id_list(db.get_setting("discordbot_dm_user_ids", ""))


def normalize_dm_user_ids(raw):
    return ", ".join(_parse_id_list(raw))


# ---------------------------------------------------------------------------
# Direct messages - a different code path from the guild/channel posting above
# ---------------------------------------------------------------------------
# Everything else this bot sends is a reply to a slash command or an edit to a message
# it already posted, all of which happen *inside* the bot's own event loop. A DM is
# initiated from outside it: a scheduled task's thread decides someone should be told
# something. So this uses the same asyncio.run_coroutine_threadsafe bridge stop() does,
# for the same reason - it is the only correct way to reach the bot's loop from another
# thread.
#
# The limitation to remember, because it is Discord's and cannot be engineered around:
# a bot may only DM a user who shares a server with it and who hasn't turned off
# "Direct Messages from server members". A perfectly valid user ID can therefore be
# undeliverable, and it surfaces as Forbidden (50007). That is reported explicitly
# rather than logged as a generic failure, because the fix is a human action nobody
# would guess from "sending failed".
DM_TIMEOUT_SECONDS = 15


def send_dm(user_id, text):
    """Sends one direct message. Returns (ok, error) - never raises.

    Callers are background tasks that must carry on and record the outcome rather than
    die, exactly like notifications.notify()'s contract."""
    client, loop = _runtime["client"], _runtime["loop"]
    if client is None or loop is None or not _state["connected"]:
        return False, "The Discord bot isn't connected."
    discord, _, _ = _try_import_discord()
    if discord is None:
        return False, "discord.py isn't installed."

    async def _deliver():
        # get_user reads the gateway cache; fetch_user is a real API call and is the
        # fallback for a user the bot hasn't seen this session - the same cache-then-
        # fetch pattern _edit_tracked_status_message() uses for channels, and it
        # matters for the same reason: right after a restart the cache is cold, which
        # would otherwise look identical to "no such user".
        user = client.get_user(int(user_id)) or await client.fetch_user(int(user_id))
        await user.send(text)

    try:
        asyncio.run_coroutine_threadsafe(_deliver(), loop).result(timeout=DM_TIMEOUT_SECONDS)
        return True, ""
    except discord.Forbidden:
        return False, ("Discord refused the DM. A bot can only message someone who "
                       "shares a server with it and who allows DMs from server members.")
    except discord.NotFound:
        return False, "No Discord user with that ID."
    except ValueError:
        return False, f"'{user_id}' isn't a valid Discord user ID."
    except Exception as e:
        _logger.exception("Could not DM Discord user %s", user_id)
        return False, str(e)


def broadcast_dm(text, user_ids=None):
    """DMs every configured recipient. Returns (sent, failures) where failures is a
    list of (user_id, reason) - so a caller can record "3 of 4 delivered, and why the
    fourth didn't" rather than a bare success/failure for the whole batch."""
    recipients = user_ids if user_ids is not None else dm_user_ids()
    sent, failures = 0, []
    for user_id in recipients:
        ok, error = send_dm(user_id, text)
        if ok:
            sent += 1
        else:
            failures.append((user_id, error))
    return sent, failures


def announcement_embed(title, message, tone=None, site_name=None, base_url=""):
    """An announcement as an embed dict (Embed.from_dict shape): coloured by the
    announcement's type, Markdown rendered for Discord. Pure - no discord.py needed."""
    import markdown_render
    import message_style
    style = message_style.kind_for("announcement", tone)
    return {
        "title": f"📣 {title}"[:256],
        "description": markdown_render.to_discord(message, base_url)[:4000],
        "color": style.discord,
        "footer": {"text": f"{site_name or db.get_setting('site_name', 'Server')} · Announcement"[:200]},
    }


def send_channel_message(channel_id, text, embed=None, links=None):
    """Posts one message to one channel. Returns (ok, error) - never raises.

    `embed` is a dict in discord.Embed.from_dict() shape and `links` a list of
    (label, url) link buttons; with either, `text` may be empty.

    Same asyncio.run_coroutine_threadsafe bridge as send_dm(), for the same reason: an
    admin action decides to post from outside the bot's own event loop, not from inside
    a command handler. get_channel()-then-fetch_channel() is the same cache-then-fetch
    resolution _fetch_channel() uses internally for the tracked /status message - a
    cold gateway cache right after a restart must not look identical to "channel
    deleted". Unlike _edit_tracked_status_message()'s periodic retry loop, this is a
    discrete one-shot send with its own caller-visible outcome (an announcement's send
    history) to record, so it tries once and reports what happened - the same shape
    send_dm() already uses - rather than silently retrying and delaying that outcome."""
    client, loop = _runtime["client"], _runtime["loop"]
    if client is None or loop is None or not _state["connected"]:
        return False, "The Discord bot isn't connected."
    discord, _, _ = _try_import_discord()
    if discord is None:
        return False, "discord.py isn't installed."

    async def _deliver():
        channel = client.get_channel(int(channel_id)) or await client.fetch_channel(int(channel_id))
        if not embed and not links:
            await channel.send(text)
            return
        kwargs = {}
        if embed:
            kwargs["embed"] = discord.Embed.from_dict(embed)
        if links:
            # Built here, inside the bot's loop: a View needs a running event loop.
            view = discord.ui.View(timeout=None)
            for label, url in links[:5]:
                view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=url))
            kwargs["view"] = view
        await channel.send(content=text or None, **kwargs)

    try:
        asyncio.run_coroutine_threadsafe(_deliver(), loop).result(timeout=DM_TIMEOUT_SECONDS)
        return True, ""
    except discord.Forbidden:
        return False, "The bot doesn't have permission to post in that channel."
    except discord.NotFound:
        return False, "No channel with that ID, or the bot can't see it."
    except ValueError:
        return False, f"'{channel_id}' isn't a valid channel ID."
    except Exception as e:
        _logger.exception("Could not post to Discord channel %s", channel_id)
        return False, str(e)


def _overall_status(services):
    """Mirrors app.compute_overall_status() - a service with ignore_in_overall_status
    set is excluded from this aggregate the same way, so the two never disagree."""
    services = [s for s in services if not s.get("ignore_in_overall_status")]
    statuses = [s["status"] for s in services]
    if "down" in statuses:
        return "down"
    if "degraded" in statuses:
        return "degraded"
    if "maintenance" in statuses:
        return "maintenance"
    if "slow" in statuses:
        return "slow"
    return "operational"


def sanitize_command_name(raw):
    """Discord slash command names must be 1-32 chars, lowercase, and effectively
    only letters/digits/-/_ . Also strips a leading '!' or '/' in case an old
    prefix-command-style value is still stored from before this became a slash
    command. Falls back to 'status' if nothing usable is left."""
    name = (raw or "").strip().lstrip("!/").lower()
    name = re.sub(r"[^a-z0-9_-]", "", name)
    return name[:32] or "status"


# ---------------------------------------------------------------------------
# The /status message (2.1.0 layout)
# ---------------------------------------------------------------------------
# Read on phones first: short lines, problems on top, every healthy service still
# listed (asked for explicitly - "show what's up even when something is down"),
# services excluded from the overall status in their own "Not counted" group so the
# headline never contradicts a red dot right under it, and Discord timestamps
# (<t:...:R>) so every reader sees their own time zone and a live "12 minutes ago".
_DISK_TEMP_HOT_C = 50
_GPU_TEMP_HOT_C = 80
_USAGE_WARN_PERCENT = 90
_BAR_WIDTH = 10
_VM_ICON = {"running": "🟢", "off": "⚫"}


def _epoch(iso):
    """Seconds since the epoch for a stored timestamp, or None. A value with no
    offset (a datetime-local field: maintenance windows) is UTC, as everywhere else."""
    if not iso:
        return None
    try:
        parsed = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _when(iso, style="R"):
    """A Discord timestamp tag: rendered by each reader's own client, in their own
    time zone and language. Falls back to the raw text if it can't be parsed."""
    epoch = _epoch(iso)
    if epoch is None:
        return str(iso or "")[:16].replace("T", " ")
    return f"<t:{epoch}:{style}>"


def _service_link(service, links_by_service):
    """A service's name, linked to where it lives: its own URL, else its first extra
    link. One link per name - the old "(Open, Web, Stats)" tail made every line wrap
    on a phone."""
    url = service.get("url") or next((l["url"] for l in links_by_service.get(service["id"], [])), "")
    name = _escape_md(service["name"])
    return f"[{name}]({url})" if url.startswith(("http://", "https://")) else name


def _escape_md(text):
    return re.sub(r"([\\*_~`|\[\]])", r"\\\1", str(text))


def _headline(counted):
    """"✅ All services up", "🔴 Sonarr is down", "🔴 1 service down · 1 slow"."""
    groups = [(status, [s for s in counted if s["status"] == status])
              for status in ("down", "degraded", "slow")]
    groups = [(status, group) for status, group in groups if group]
    if not groups:
        if any(s["status"] == "maintenance" for s in counted):
            return "🛠 Maintenance in progress"
        return "✅ All services up"
    icon = STATUS_ICON[groups[0][0]]
    if len(groups) == 1 and len(groups[0][1]) == 1:
        status, (service,) = groups[0]
        return f"{icon} {service['name']} is {status}"
    parts = []
    for n, (status, group) in enumerate(groups):
        noun = (" service" if len(group) == 1 else " services") if n == 0 else ""
        parts.append(f"{len(group)}{noun} {status}")
    return f"{icon} " + " · ".join(parts)


def _problem_line(service, links_by_service, open_incident):
    icon = STATUS_ICON.get(service["status"], "⚪")
    line = f"{icon} **{_service_link(service, links_by_service)}** — {STATUS_LABEL.get(service['status'], service['status']).lower()}"
    if service["status"] == "down" and open_incident:
        line += f" since {_when(open_incident['started_at'])}"
    elif service["status"] == "slow" and service.get("response_ms"):
        line += f" ({service['response_ms'] / 1000:.1f} s)"
    return line


def _two_columns(lines):
    half = (len(lines) + 1) // 2
    return lines[:half], lines[half:]


def _bar(percent):
    try:
        filled = max(0, min(_BAR_WIDTH, round(float(percent) / 100 * _BAR_WIDTH)))
    except (TypeError, ValueError):
        filled = 0
    return "█" * filled + "░" * (_BAR_WIDTH - filled)


def _disk_label(disk):
    """'Jeux D:' rather than 'Jeux (D:\\)' - short enough for a phone's code block."""
    path = str(disk.get("path") or disk.get("display_name") or "").rstrip("\\/") or "/"
    label = (disk.get("label") or "").strip()
    text = f"{label} {path}" if label and label != path else path
    return text if len(text) <= 9 else text[:8] + "…"


def _gb(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "?"
    if value >= 1000:
        return f"{value / 1024:.1f}T"
    return f"{value:.1f}G" if value < 10 else f"{value:.0f}G"


def _resource_block(toggles):
    """The server-resources code block: one aligned line per metric, a warning mark
    at the *end* of a line (so it can't break the alignment) when usage is high or a
    temperature hot. Read/write rates are left out on purpose: almost always 0.0 and
    the main cause of lines wrapping on a phone."""
    if not any(v for k, v in toggles.items() if k != "vms"):
        return None
    try:
        snap = monitoring.get_resource_snapshot()
    except Exception:
        return None
    rows = []

    def row(label, percent, extra="", warn=False):
        pct = f"{float(percent):3.0f}%" if percent is not None else "  ?%"
        rows.append(f"{label:<9} {_bar(percent or 0)} {pct}" + (f" {extra}" if extra else "")
                    + (" ⚠" if warn else ""))

    if toggles.get("cpu"):
        temp = snap.get("cpu_temp_c")
        row("CPU", snap.get("cpu_percent"), f"{temp:.0f}°C" if temp is not None else "",
            warn=(snap.get("cpu_percent") or 0) >= _USAGE_WARN_PERCENT)
    if toggles.get("memory"):
        row("RAM", snap.get("mem_percent"),
            f"{snap.get('mem_used_gb', 0):.0f}/{snap.get('mem_total_gb', 0):.0f}G",
            warn=(snap.get("mem_percent") or 0) >= _USAGE_WARN_PERCENT)
    if toggles.get("gpu"):
        for g in snap.get("gpus") or []:
            temp = g.get("temp_c")
            hot = temp is not None and temp >= _GPU_TEMP_HOT_C
            row("GPU", g.get("util_percent"), f"{temp:.0f}°C" if temp is not None else "", warn=hot)
    if toggles.get("disks"):
        for d in snap.get("disks") or []:
            temp = d.get("temp_c")
            hot = temp is not None and temp >= _DISK_TEMP_HOT_C
            extra = f"{_gb(d.get('free_gb'))} free" + (f" {temp:.0f}°C" if hot else "")
            row(_disk_label(d), d.get("percent"), extra,
                warn=hot or (d.get("percent") or 0) >= _USAGE_WARN_PERCENT)
    if toggles.get("network") and snap.get("network"):
        net = snap["network"]
        rows.append(f"{'Net':<9} ↓ {net.get('down_mb_s', 0)}  ↑ {net.get('up_mb_s', 0)} MB/s")
    if not rows:
        return None
    return "```\n" + "\n".join(rows) + "\n```"


def _vm_line(vms):
    """'🟢 BR-2 · ⚫ VM-1' - with the prefix every VM shares ("Adam4125-") taken off."""
    names = [vm["name"] for vm in vms]
    prefix = ""
    if len(names) > 1:
        common = names[0]
        for name in names[1:]:
            while not name.startswith(common):
                common = common[:-1]
        cut = common.rfind("-")
        prefix = common[:cut + 1] if cut > 0 else ""
    parts = []
    for vm in vms:
        state = str(vm.get("state", "")).lower()
        icon = _VM_ICON.get(state, "🟡")
        parts.append(f"{icon} {_escape_md(vm['name'][len(prefix):] or vm['name'])}")
    return " · ".join(parts)


_ALERT_HEADER_RE = re.compile(r"^(\S+) \*\*(Note|Tip|Important|Warning|Caution)\*\*$")


def _announcement_preview(announcement, base_url):
    """(field name, value) for an announcement: its title, then its first line of text
    rendered for Discord, plus a link to the page for the rest. An alert's own header
    line ("⚠️ **Warning**") is folded into the text it introduces, so the preview shows
    what the alert says rather than just its type."""
    import markdown_render  # local: keeps this module's import light for the bot thread
    text = markdown_render.to_discord(announcement["message"], base_url)
    lines = [line.lstrip(">").strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    first, prefix = "", ""
    for line in lines:
        header = _ALERT_HEADER_RE.match(line)
        if header and not prefix:
            prefix = header.group(1) + " "
            continue
        first = prefix + line
        break
    if not first:
        first = prefix.strip()
    if len(first) > 140:
        first = first[:139].rstrip() + "…"
    more = f" [Read more]({base_url}/)" if base_url and len(lines) > (2 if prefix else 1) else ""
    return f"📣 {announcement['title']}"[:256], f"{first}{more}"


def build_status_data(include):
    """Pure and side-effect free (no discord.py dependency, no network calls beyond
    the local psutil/PowerShell reads already used elsewhere) so it's cheaply
    testable on its own - given the same DB/system state, always builds the same
    data, regardless of how it's ultimately rendered.

    `sections` are the status embed's fields, as (heading, lines, inline). The
    resources go in a second embed (`resources`), and `links` become buttons."""
    site_name = db.get_setting("site_name", "Server")
    base_url = db.public_url()
    services = db.list_services()
    counted = [s for s in services if not s.get("ignore_in_overall_status")]
    not_counted = [s for s in services if s.get("ignore_in_overall_status")]
    overall = _overall_status(services)
    sections = []
    links_by_service = db.list_service_links_for_services([s["id"] for s in services]) if services else {}

    if include.get("services") and services:
        attention = [s for s in counted if s["status"] != "operational"]
        healthy = [s for s in counted if s["status"] == "operational"]
        if attention:
            lines = [_problem_line(s, links_by_service,
                                   db.get_open_auto_incident_for_service(s["id"]) if s["status"] == "down" else None)
                     for s in attention]
            sections.append(("Needs attention", lines, False))
        if healthy:
            entries = [f"{STATUS_ICON['operational']} {_service_link(s, links_by_service)}" for s in healthy]
            left, right = _two_columns(entries)
            heading = "Everything else" if attention else "Services"
            sections.append((heading, left, True))
            if right:
                sections.append(("\u200b", right, True))
        if not_counted:
            sections.append(("Not counted", [" · ".join(
                f"{STATUS_ICON.get(s['status'], '⚪')} {_service_link(s, links_by_service)}"
                for s in not_counted)], False))

    if include.get("incidents"):
        # Any still-open incident, uncapped and separate from the "recent" list below
        # - a long-running incident shouldn't silently scroll out of the summary just
        # because newer (already-resolved) incidents pushed it past a 5-item cap.
        open_incidents = [i for i in db.list_incidents(limit=20) if i["status"] != "resolved"]
        for i in open_incidents:
            services_part = f" · {i['service_names']}" if i.get("service_names") else ""
            sections.append((f"🚨 {i['title']}"[:256],
                             [f"{i['status'].capitalize()}{services_part} · opened {_when(i['started_at'])}"],
                             False))
        # Resolved only, and filtered before capping - an incident moves here once
        # it's resolved, not while it's still open (it's already shown above).
        recent = [i for i in db.list_incidents(limit=20) if i["status"] == "resolved"][:5]
        if recent:
            lines = []
            for i in recent:
                line = f"{_escape_md(i['title'])} · {_when(i.get('resolved_at') or i['started_at'])}"
                start, end = _epoch(i["started_at"]), _epoch(i.get("resolved_at"))
                if start and end and end >= start:
                    line += f" · {_short_duration(end - start)}"
                lines.append(line)
            sections.append(("Recent incidents", lines, False))

    if include.get("maintenance"):
        for w in db.list_public_maintenance_windows():
            state = (f"in progress, ends {_when(w['ends_at'])}" if w["applied"]
                     else f"{_when(w['starts_at'], 'f')} → {_when(w['ends_at'], 't')} · {_when(w['starts_at'])}")
            sections.append((f"🛠 {'Maintenance' if w['applied'] else 'Upcoming maintenance'}",
                             [f"**{_escape_md(w['title'])}** · {w['service_names'] or w.get('target_label') or ''}", state], False))

    if include.get("announcements"):
        for a in db.list_active_announcements(limit=3):
            name, value = _announcement_preview(a, base_url)
            sections.append((name, [value], False))

    if include.get("highload"):
        try:
            high_load = integrations.evaluate_high_load(monitoring.get_resource_snapshot())
        except Exception:
            high_load = {"active": False, "reasons": []}
        if high_load["active"]:
            sections.append(("High load", [f"⚠ {r}" for r in high_load["reasons"]], False))

    toggles = include.get("resources") or {}
    resources = None
    block = _resource_block(toggles)
    vms = monitoring.get_cached_vm_snapshot() if toggles.get("vms") else []
    if block or vms:
        resources = {"title": f"🖥 {platform.node() or 'Server'}", "block": block,
                     "vms": _vm_line(vms) if vms else None}

    summary = f"{sum(1 for s in counted if s['status'] == 'operational')} of {len(counted)} up" if counted else ""
    links = []
    if base_url:
        links.append(("Status page", f"{base_url}/"))
        links.append(("Report a problem", f"{base_url}/report"))
    return {"site_name": site_name, "overall": overall, "headline": _headline(counted),
            "summary": summary, "updated": int(time.time()), "sections": sections,
            "resources": resources, "links": links}


def _short_duration(seconds):
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{max(minutes, 1)} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


def build_snapshot_data():
    """Pure/side-effect-free like build_status_data(), but deliberately minimal - just
    enough for a short, instantaneous reply: which services are currently down, and
    the full detail (title, description, status, service(s), started-at, and every
    update posted so far) of each currently open incident, plus whether any
    maintenance window is in progress. Unlike /status, this is a one-shot reply,
    never tracked/edited afterward."""
    down = [s["name"] for s in db.list_services() if s["status"] == "down"]
    open_incidents = [i for i in db.list_incidents(limit=20) if i["status"] != "resolved"]
    updates_by_incident = db.list_incident_updates_for_incidents([i["id"] for i in open_incidents])
    incidents = [
        {
            "title": i["title"],
            "description": i["description"],
            "status": i["status"],
            "service_names": i.get("service_names") or "",
            "started_at": i["started_at"],
            "updates": updates_by_incident[i["id"]],
        }
        for i in open_incidents
    ]
    # list_public_maintenance_windows() already excludes ended ones, but a window
    # that's merely scheduled (not yet applied) isn't happening right now.
    active_maintenance = [w for w in db.list_public_maintenance_windows() if w["applied"]]
    return {"down": down, "incidents": incidents, "maintenance_count": len(active_maintenance)}


def build_snapshot_text(data):
    """Uses Discord's own markdown (bold title line, blockquote for everything
    underneath it) to give each incident the same visual hierarchy as the public
    page's incident cards - consecutive '>' lines render as one continuous quoted
    block with a left bar in every Discord client, so an incident's detail reads
    as clearly nested under its own title instead of blending into a flat wall of
    text. A blank line between incidents keeps multiple open ones from running
    together."""
    if not data["down"] and not data["incidents"] and not data["maintenance_count"]:
        return "✅ All services up. No open incidents or maintenance."
    parts = []
    if data["down"]:
        parts.append("🔴 **Down:** " + ", ".join(data["down"]))
        parts.append("")
    for i in data["incidents"]:
        title_line = f"🚨 **{i['title']}** — [{i['status']}]"
        if i["service_names"]:
            title_line += f" · {i['service_names']}"
        parts.append(title_line)
        parts.append(f"> Started {i['started_at'][:16].replace('T', ' ')} UTC")
        if i["description"]:
            parts.append(f"> {i['description']}")
        for u in i["updates"]:
            parts.append(f"> [{u['status']}] {u['message']} — {u['created_at'][:16].replace('T', ' ')} UTC")
        parts.append("")
    if data["maintenance_count"]:
        parts.append(f"🛠 {data['maintenance_count']} maintenance window(s) in progress")
    return _truncate("\n".join(parts).strip(), 1900)


def _truncate(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit - 1].rstrip() + "…"


# Discord's own limits: 25 fields, 256-char names, 1024-char values, 6000 in all.
_EMBED_TOTAL_LIMIT = 5800


def build_embeds(discord_module, data):
    """The only function in this module that touches discord.py's embed types -
    takes the already-imported module as a parameter (see _make_client_class) rather
    than importing it itself, so the rest of this file stays free of a hard
    dependency on the optional package.

    Two embeds: the status (coloured by the overall status) and, when any resource is
    switched on, the server's resources in a neutral grey one underneath."""
    color = getattr(discord_module.Color, _EMBED_COLOR_NAME.get(data["overall"], "green"))()
    description = " · ".join(p for p in (data["site_name"], data["summary"],
                                         f"updated <t:{data['updated']}:R>") if p)
    embed = discord_module.Embed(title=_truncate(data["headline"], 256),
                                 description=description, color=color)
    used = len(embed.title) + len(description)
    for heading, lines, inline in data["sections"][:24]:
        value = _truncate("\n".join(lines), 1024) or "\u200b"
        name = _truncate(heading, 256)
        if used + len(name) + len(value) > _EMBED_TOTAL_LIMIT:
            embed.add_field(name="…", value="More on the status page.", inline=False)
            break
        embed.add_field(name=name, value=value, inline=inline)
        used += len(name) + len(value)
    if not data["sections"]:
        embed.add_field(name="Nothing to show", value="Check what's included in /admin/discord-bot.", inline=False)
    embed.set_footer(text="Updated")
    embed.timestamp = discord_module.utils.utcnow()
    embeds = [embed]

    resources = data.get("resources")
    if resources:
        extra = discord_module.Embed(title=_truncate(resources["title"], 256),
                                     color=discord_module.Color.dark_grey())
        if resources.get("block"):
            extra.description = _truncate(resources["block"], 4000)
            if not extra.description.endswith("```"):
                extra.description = extra.description.rstrip("…") + "\n```"
        if resources.get("vms"):
            extra.add_field(name="VMs", value=_truncate(resources["vms"], 1024), inline=False)
        embeds.append(extra)
    return embeds


def build_embed(discord_module, data):
    """The status embed alone (first of build_embeds())."""
    return build_embeds(discord_module, data)[0]


def build_view(discord_module, data):
    """Link buttons under the message (status page, report a problem) - only when the
    public address is set. Link buttons need no interaction handling, so nothing has
    to survive a restart for them to keep working. None when there are none."""
    if not data.get("links"):
        return None
    view = discord_module.ui.View(timeout=None)
    for label, url in data["links"][:5]:
        view.add_item(discord_module.ui.Button(style=discord_module.ButtonStyle.link,
                                               label=label, url=url))
    return view


# ---------------------------------------------------------------------------
# Keeping the gateway heartbeat free
# ---------------------------------------------------------------------------
# Everything below the client class runs inside discord.py's own event loop, and
# that loop is what answers Discord's heartbeat. A synchronous call made directly
# from a coroutine blocks it for the whole duration - and the reads these commands
# need are not as cheap as they look: build_status_data() makes a dozen SQLite
# queries (which can wait on the health-check thread's writes up to the busy
# timeout) and, whenever any resource toggle is on, calls
# monitoring.get_resource_snapshot(), which falls back to a *blocking* 0.2s psutil
# CPU sample when its cache is stale and walks every mountpoint with
# psutil.disk_usage() - a call that can stall for seconds on a sleeping or
# disconnected drive.
#
# Miss enough heartbeats and Discord drops the session ("Shard ID None has stopped
# responding to the gateway" in the log), which is the leading suspect for the bot
# going quiet on its own. So every synchronous read is gathered in one plain
# function and handed to asyncio.to_thread(), leaving the loop free to keep
# answering. If you add another command, follow this pattern rather than calling
# db/monitoring straight from the coroutine.


async def _off_loop(fn, *args):
    """Runs a synchronous function on a worker thread so the gateway heartbeat
    keeps being answered while it works."""
    return await asyncio.to_thread(fn, *args)


def _status_payload():
    return build_status_data(include_settings())


def _snapshot_payload():
    return build_snapshot_text(build_snapshot_data())


def _command_gate():
    """The three settings _check_command_authorized() needs, read together."""
    return {
        "enabled": db.get_setting("discordbot_channel_command_enabled", "0") == "1",
        "channels": allowed_channel_ids(),
        "users": allowed_user_ids(),
    }


def _refresh_payload():
    """Everything one refresh tick reads, gathered in a single off-loop call."""
    return {
        "presence": db.get_setting("discordbot_update_presence", "0") == "1",
        "command_enabled": db.get_setting("discordbot_channel_command_enabled", "0") == "1",
        "status": build_status_data(include_settings()),
        "tracked": [(int(row["channel_id"]), int(row["message_id"]))
                    for row in db.list_discord_status_messages()],
    }


def _try_import_discord():
    try:
        import discord
        from discord import app_commands
        from discord.ext import tasks
        return discord, app_commands, tasks
    except ImportError:
        return None, None, None


def _make_client_class(discord, app_commands, tasks):
    """Built lazily, only once discord.py is confirmed importable."""

    class StatusBot(discord.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.tree = app_commands.CommandTree(self)
            self.refresh_loop = tasks.loop(seconds=config.DISCORD_BOT_REFRESH_SECONDS)(self._refresh)
            self._register_command()

        async def _check_command_authorized(self, interaction, command_name):
            """Shared authorization gate for every slash command this bot registers
            (currently /<command_name> and /snapshot) - one place for the
            enabled-toggle/user-allowlist/channel-whitelist checks rather than
            duplicated per command. Sends the appropriate ephemeral reply itself and
            returns False if not authorized; returns True (sending nothing) if the
            command should proceed."""
            gate = await _off_loop(_command_gate)
            if not gate["enabled"]:
                await interaction.response.send_message(
                    "This command is currently disabled in /admin/discord-bot.", ephemeral=True)
                return False
            allowed_channels = gate["channels"]
            if allowed_channels and str(interaction.channel_id) not in allowed_channels:
                _logger.warning("rejected /%s in unauthorized channel %s", command_name,
                                interaction.channel_id)
                await interaction.response.send_message(
                    "This command isn't allowed in this channel.", ephemeral=True)
                return False
            allowed = gate["users"]
            if allowed and str(interaction.user.id) not in allowed:
                _logger.warning("rejected /%s from unauthorized user %s (%s)",
                                command_name, interaction.user, interaction.user.id)
                await interaction.response.send_message(
                    "You're not authorized to use this command.", ephemeral=True)
                return False
            return True

        def _register_command(self):
            command_name = sanitize_command_name(db.get_setting("discordbot_command_name", "status"))
            if command_name == "snapshot":
                # "snapshot" is reserved for the fixed second command below - an admin
                # who typed it as their custom main-command name would otherwise crash
                # registration with a duplicate-command error.
                command_name = "status"

            @self.tree.command(name=command_name, description="Show the current status page summary")
            async def status_command(interaction):
                if not await self._check_command_authorized(interaction, command_name):
                    return
                data = await _off_loop(_status_payload)
                view = build_view(discord, data)
                kwargs = {"view": view} if view else {}
                await interaction.response.send_message(embeds=build_embeds(discord, data), **kwargs)
                sent = await interaction.original_response()
                await _off_loop(db.set_discord_status_message, interaction.channel_id, sent.id)

            @self.tree.command(name="snapshot",
                                description="Quick snapshot: down services and open incidents/maintenance")
            async def snapshot_command(interaction):
                if not await self._check_command_authorized(interaction, "snapshot"):
                    return
                await interaction.response.send_message(await _off_loop(_snapshot_payload))

        async def setup_hook(self):
            # Command registration is only picked up on (re)connect - changing the
            # command name or adding it later requires an app restart, same as any
            # other startup-time config in this app.
            guild_id = config.DISCORD_BOT_GUILD_ID
            if guild_id:
                guild = discord.Object(id=int(guild_id))
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
                _logger.info("slash command synced to guild %s", guild_id)
            else:
                await self.tree.sync()
                _logger.info("slash command synced globally (can take up to an hour to first "
                             "appear - set PORTAL_DISCORD_BOT_GUILD_ID for instant registration "
                             "on a single server)")

        async def _enforce_guild_whitelist(self, guild):
            """Leaves `guild` immediately if a server whitelist is configured and
            this guild isn't on it - the whitelist is a security control, so it's
            enforced by actually leaving, not just by refusing the slash command
            (an unwanted server could otherwise still see the bot's presence/status
            updates). An empty whitelist means unrestricted, same default-open
            convention as the user allowlist. Returns True if it left.

            The whitelist is a settings read, so it goes off the loop like every
            other read here - on_ready runs this once per server the bot is in."""
            whitelist = await _off_loop(allowed_guild_ids)
            if whitelist and str(guild.id) not in whitelist:
                _logger.info("leaving server '%s' (%s) - not in the configured server whitelist",
                             guild.name, guild.id)
                try:
                    await guild.leave()
                except Exception:
                    _logger.exception("failed to leave server %s", guild.id)
                return True
            return False

        def _snapshot_guilds(self):
            """Read-only snapshot of every server/channel the bot is currently in,
            straight from the gateway cache (self.guilds/guild.text_channels) - no
            extra API calls, so this is cheap enough to call on every lifecycle event
            and each _refresh() tick. Populates _state["guilds"] for the admin
            "manage servers" page to read, same read-the-cache pattern get_status()
            already uses for connection state."""
            _state["guilds"] = [
                {"id": str(guild.id), "name": guild.name,
                 "channels": [{"id": str(c.id), "name": c.name} for c in guild.text_channels]}
                for guild in self.guilds
            ]

        async def on_guild_join(self, guild):
            # Catches the whitelist at the moment the bot is invited to a new
            # server - the earliest point it can act, before anyone there gets a
            # chance to use the slash command.
            await self._enforce_guild_whitelist(guild)
            self._snapshot_guilds()

        async def on_guild_remove(self, guild):
            # Fires whether the bot left on its own (the whitelist above) or was
            # kicked/the server deleted the bot's access - either way, the admin page
            # shouldn't keep showing a server the bot is no longer actually in.
            self._snapshot_guilds()

        async def on_ready(self):
            _state["connected"] = True
            _state["user"] = str(self.user)
            _state["last_error"] = None
            _state["disconnected_since"] = None
            _logger.info("connected as %s", self.user)
            # Also re-checked on every (re)connect, not just on_guild_join - covers
            # a server the bot was already in before the whitelist was configured
            # or edited, so tightening it later actually takes effect.
            for guild in list(self.guilds):
                await self._enforce_guild_whitelist(guild)
            self._snapshot_guilds()
            if not self.refresh_loop.is_running():
                self.refresh_loop.start()

        async def on_disconnect(self):
            _state["connected"] = False
            # Only the *first* drop of a run stamps this - discord.py fires this event
            # for every retry while it reconnects, and resetting the clock on each one
            # would mean a bot stuck in a reconnect loop never looked overdue to the
            # watchdog below.
            if _state["disconnected_since"] is None:
                _state["disconnected_since"] = time.time()

        async def on_resumed(self):
            # discord.py fires on_disconnect() for any dropped gateway connection,
            # including an ordinary blip that gets resumed - but a resumed session
            # only fires on_resumed(), never on_ready() again (on_ready() is for a
            # fresh identify only). Without this handler, _state["connected"] stayed
            # stuck at False after the first disconnect+resume cycle even though the
            # bot kept dispatching events and working normally the whole time - this
            # was the actual cause of the admin panel showing "not connected" for a
            # bot that was demonstrably still responding and editing messages.
            _state["connected"] = True
            _state["last_error"] = None
            _state["disconnected_since"] = None
            _logger.info("session resumed")

        async def _fetch_channel(self, channel_id):
            # get_channel() is a cache lookup only - right after a restart the cache
            # may not be warm yet even though the channel is perfectly reachable, so
            # fetch_channel() (a real API call) is tried before giving up on it. A
            # cold cache alone must never look like "channel deleted" to the caller -
            # see _edit_tracked_status_message() below for what actually decides that.
            return self.get_channel(channel_id) or await self.fetch_channel(channel_id)

        async def _edit_tracked_status_message(self, channel_id, message_id, embeds, view=None):
            """Edits one tracked /status message, retrying a couple of times on a
            transient failure before giving up for this cycle - added 2026-08-10
            after a real reliability bug: any exception at all (a slow/timed-out
            Discord API call, a momentary network blip) used to be treated exactly
            like "the message was deleted", immediately forgetting it and forcing a
            brand new /status run to get it back. Only discord.NotFound (the
            channel or message genuinely doesn't exist anymore - HTTP 404) or
            discord.Forbidden (access permanently revoked) actually mean that;
            every other exception is retried a few times, and if still failing,
            logged and left alone - the tracked row stays, and the next scheduled
            refresh_loop tick (every DISCORD_BOT_REFRESH_SECONDS) naturally tries
            again on its own, without needing its own special-cased retry path."""
            last_error = None
            for attempt in range(REFRESH_RETRY_ATTEMPTS):
                try:
                    channel = await self._fetch_channel(channel_id)
                    msg = await channel.fetch_message(message_id)
                    # view=None on purpose when there are no links: it removes buttons
                    # left from before the public address was cleared.
                    await msg.edit(embeds=embeds, view=view)
                    return
                except (discord.NotFound, discord.Forbidden):
                    await _off_loop(db.delete_discord_status_message, channel_id)
                    return
                except Exception as e:
                    last_error = e
                    if attempt < REFRESH_RETRY_ATTEMPTS - 1:
                        await asyncio.sleep(REFRESH_RETRY_DELAY_SECONDS)
            _logger.warning("could not update tracked status message in channel %s after %d attempt(s): %s",
                             channel_id, REFRESH_RETRY_ATTEMPTS, last_error)

        async def _refresh(self):
            try:
                self._snapshot_guilds()  # in-memory gateway cache only, nothing to wait on
                payload = await _off_loop(_refresh_payload)
                if payload["presence"]:
                    await self.change_presence(activity=discord.Activity(
                        type=discord.ActivityType.watching,
                        name=PRESENCE_TEXT.get(payload["status"]["overall"],
                                                payload["status"]["overall"])))
                if payload["command_enabled"]:
                    embeds = build_embeds(discord, payload["status"])
                    view = build_view(discord, payload["status"])
                    for channel_id, message_id in payload["tracked"]:
                        await self._edit_tracked_status_message(channel_id, message_id, embeds, view)
            except Exception:
                _logger.exception("refresh loop error")

    return StatusBot


def start():
    """Starts the bot in a background daemon thread, if configured. Safe no-op
    otherwise - called unconditionally from app.py/serve_waitress.py, same as
    start_background_checker(). Also a no-op if the bot is already running (e.g. a
    stray extra call) rather than starting a second concurrent connection -
    restart() below relies on this by calling stop() first, which clears _runtime
    back to its "not running" state.

    Manages its own asyncio event loop explicitly (loop.run_until_complete(...))
    rather than the simpler client.run(...) convenience wrapper, specifically so
    the loop is captured in _runtime *before* the client starts connecting - that
    reference is what lets stop() below schedule client.close() onto this exact
    loop from a different thread."""
    with _lifecycle_lock:
        return _start_locked()


def _start_locked():
    if _runtime["client"] is not None:
        return False
    if not config.DISCORD_BOT_TOKEN:
        return False
    discord, app_commands, tasks = _try_import_discord()
    if discord is None:
        _logger.warning("PORTAL_DISCORD_BOT_TOKEN is set but discord.py isn't installed - "
                        "run `pip install discord.py` to enable this optional feature.")
        return False

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        intents = discord.Intents.default()  # slash commands need no privileged intents
        client_cls = _make_client_class(discord, app_commands, tasks)
        client = client_cls(intents=intents)
        _runtime["client"] = client
        _runtime["loop"] = loop

        async def runner():
            async with client:
                await client.start(config.DISCORD_BOT_TOKEN)

        try:
            loop.run_until_complete(runner())
        except Exception as e:
            _state["connected"] = False
            _state["last_error"] = str(e)
            _logger.exception("failed to start")
        finally:
            loop.close()
            _forget_runtime(client)

    thread = threading.Thread(target=_run, daemon=True, name="discord-bot")
    _runtime["thread"] = thread
    # Not connected yet, and the watchdog measures from here - so a bot that never
    # manages to connect at all is just as overdue as one that dropped later.
    _state["disconnected_since"] = time.time()
    thread.start()
    return True


def stop(timeout=10):
    """Cleanly stops the running bot connection, if any - safe no-op if the bot was
    never started. Schedules client.close() onto the bot's own event loop from
    whatever thread calls this (an admin route's request-handling thread, not the
    bot's own thread) via asyncio.run_coroutine_threadsafe, then waits for the
    bot's background thread to actually finish - so by the time this returns, the
    connection is genuinely closed, not just "asked nicely", and a following
    start() (see restart() below) can't race with the old one still shutting
    down.

    Returns True if the bot is genuinely stopped by the time this returns (or was
    never running), False if its thread refused to end and had to be abandoned.

    **This function must always leave _runtime in a state start() can act on**,
    which is the fix for a real bug: if the bot's event loop is wedged, the
    close() future times out, thread.join() returns with the thread still alive,
    and _runtime kept pointing at that dead-but-not-gone connection forever -
    because only _run()'s finally clears it, and _run() never finished. start()
    begins with "if _runtime['client'] is not None: return", so every subsequent
    restart silently did nothing and only a full process restart brought the bot
    back. That is exactly the symptom that was reported
    (docs/HISTORY.md -> "the Discord bot restart button that did nothing").

    Abandoning a wedged connection is not free - if it later unblocks it would be
    a second live connection on the same token - so loop.stop() is scheduled onto
    it first, which is what makes that thread tear itself down the moment it can
    breathe. A momentarily-duplicated connection that resolves itself beats a bot
    that stays dead until someone restarts the whole portal."""
    with _lifecycle_lock:
        return _stop_locked(timeout)


def _stop_locked(timeout):
    client = _runtime["client"]
    loop = _runtime["loop"]
    thread = _runtime["thread"]
    if client is None or loop is None:
        _state["connected"] = False
        return True
    try:
        asyncio.run_coroutine_threadsafe(client.close(), loop).result(timeout=timeout)
    except Exception:
        _logger.exception("error stopping discord bot")
    if thread is not None:
        thread.join(timeout)
    _state["connected"] = False
    stuck = thread is not None and thread.is_alive()
    # Unconditional, not just in the stuck case: a thread that died without running
    # its own finally would leave _runtime just as un-startable.
    _forget_runtime(client)
    if stuck:
        _logger.warning("the Discord bot's connection did not shut down within %ss - abandoning "
                        "it so a fresh one can be started; the old thread will exit on its own "
                        "once it unblocks", timeout)
        _state["last_error"] = ("the previous connection did not shut down when asked and was "
                                "abandoned - a fresh one was started in its place")
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:
            # Loop already closed, or closing - nothing left to ask it to do.
            pass
        return False
    return True


def _forget_runtime(client):
    """Clears _runtime, but only if it still describes `client`'s run.

    The identity check is load-bearing, not defensive tidiness. A run abandoned by
    stop() above can finish long after a replacement connection has been started;
    clearing unconditionally from its finally block would then blank out the *live*
    bot's runtime, leaving stop() with nothing to command and start() free to open
    a second concurrent connection."""
    if _runtime["client"] is client:
        _runtime["client"] = None
        _runtime["loop"] = None
        _runtime["thread"] = None


def restart():
    """Stops the current connection (if any) and starts a fresh one - e.g. after
    changing the bot token or another startup-time setting without restarting the
    whole app process.

    Returns False if the old connection had to be abandoned rather than shut down
    cleanly (see stop()); a new one is started either way. The caller reports that
    distinction to the admin rather than swallowing it, because "restarted" and
    "the old one is wedged and I started another" are different things to be told."""
    with _lifecycle_lock:
        clean = stop()
        start()
        return clean


# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------
WATCHDOG_TASK_NAME = "discord_bot_watchdog"

# How long the bot may be offline before this steps in. discord.py reconnects on
# its own, with backoff, and usually succeeds - restarting on top of a retry that
# was about to work would just delay it. This is for the case where that has
# clearly stopped working.
WATCHDOG_GRACE_SECONDS = 300


def watchdog():
    """Scheduled task: brings the bot back when it has gone quiet on its own.

    Deliberately a last resort, not the primary mechanism. It only acts on a state
    discord.py's own reconnection has already failed to fix, and it can restart at
    most once per grace period - because start() stamps disconnected_since, so a
    restart that doesn't connect starts a fresh grace period rather than a restart
    loop every tick.

    Note this is only useful *because* stop()/start() can now recover from a wedged
    connection: before that fix, a watchdog would have been calling a no-op."""
    if not config.DISCORD_BOT_TOKEN:
        raise scheduler.TaskSkipped("no bot token configured")
    if _state["connected"]:
        raise scheduler.TaskSkipped("bot is connected")

    thread = _runtime["thread"]
    if thread is None or not thread.is_alive():
        # Nothing is retrying - either it was never started in this process, or the
        # thread died. _forget_runtime clears anything a dead thread left behind, so
        # start() isn't blocked by a runtime describing a connection that is gone.
        _forget_runtime(_runtime["client"])
        if start():
            _logger.warning("watchdog: the Discord bot was not running - started it")
            return "bot was not running; started it"
        raise scheduler.TaskSkipped("bot is not running and could not be started "
                                    "(discord.py missing?)")

    since = _state["disconnected_since"]
    if since is None:
        # Thread alive, not connected, and nothing recorded when that started -
        # record it now so the grace period is measured from a known point.
        _state["disconnected_since"] = time.time()
        raise scheduler.TaskSkipped("bot is reconnecting")
    offline_for = time.time() - since
    if offline_for < WATCHDOG_GRACE_SECONDS:
        raise scheduler.TaskSkipped(f"offline for {_humanize_seconds(offline_for)}; "
                                    "discord.py is still retrying")
    _logger.warning("watchdog: the Discord bot has been offline for %s - restarting it",
                    _humanize_seconds(offline_for))
    clean = restart()
    return ("restarted the bot after %s offline" % _humanize_seconds(offline_for)
            + ("" if clean else " (the old connection had to be abandoned)"))


scheduler.register(
    WATCHDOG_TASK_NAME,
    "Discord bot watchdog",
    "Restarts the Discord bot if its connection has been down for several minutes. "
    "discord.py reconnects by itself, so this only steps in when that hasn't worked "
    "- which is what used to leave the bot silently offline until the whole portal "
    "was restarted.",
    watchdog,
    default_interval_minutes=5,
)
