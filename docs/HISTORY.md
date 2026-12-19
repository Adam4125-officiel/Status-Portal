# Project history — resolved bugs, post-mortems and verification records

This is the archive half of `CLAUDE.md`. It holds the **narrative** behind decisions
that are already settled: how a bug actually presented, what the wrong version did,
what was tried, and what was confirmed working on real hardware and when.

`CLAUDE.md` holds the **rules**. If a past bug produced a standing invariant ("must
stay level-triggered", "always go through `asset_url()`"), that rule lives in
`CLAUDE.md` in imperative form and links back here for the story. Nothing in this
file is a rule you need to read before working — it's here so that when you *do*
need to know why a rule exists, or whether something was ever actually tested against
the real thing, the answer wasn't thrown away.

Read this when:

- You're about to change something `CLAUDE.md` warns you about, and you want to know
  what happens if you get it wrong.
- You're tempted to "simplify" something that looks over-engineered — it may have
  been simple once, and there may be four bugs' worth of reasons it isn't now.
- You need to know what has genuinely been verified against real Windows / a real
  Discord server / a real instance, versus only unit-tested here.

Rough chronological range: 2026-07-22 through 2026-09-24.

---

## Health checks and the incident lifecycle

### TCP port checks (added 2026-11-11)

A service can be checked by opening `host:port` instead of an HTTP request, for things
like SMB shares that previously had to be left unmonitored or forced by hand. Verified
here against local sockets and a throwaway server only; not against a real SMB share.

### TLS certificate expiry alert (added 2026-11-11)

A daily task warns once when an HTTPS service's certificate has fewer than N days
left. Verified against a local self-signed TLS server and mocked dates only; not
against a real expiring certificate or a real notification channel.

### The synchronous integration check that blocked every page load (fixed 2026-07-23)

The public page used to call the Jellyfin/*Arr status checker synchronously on every
single load. One unreachable integration added ~10 seconds to every page load,
including every 60-second auto-refresh. This is the bug that produced the standing
"never call slow/external I/O inside a request handler" rule and the
background-thread-plus-module-level-cache pattern (`app._integration_status_cache`)
that every later feature copied.

### `_handle_incident_lifecycle()` had to become level-triggered (fixed 2026-07-23)

The open side used to require `previous_status != "down"` before opening an incident —
i.e. it looked for a fresh transition into `down`.

Why that was wrong: `services.status` is written to `"down"` on every cycle regardless
of the startup grace period (only the *lifecycle call* is suppressed during grace, not
the status write). So a service whose downtime began inside its own grace window
already had `previous_status == "down"` the very first time the lifecycle function was
actually invoked. No "fresh transition" would ever be detected again, and the service
could stay down indefinitely with no incident ever opened.

Fixed by opening whenever `new_status == "down"`, full stop, and relying solely on the
pre-existing `get_open_auto_incident_for_service()` idempotency guard. The same fix was
applied to `_handle_integration_incident_lifecycle()`, which had the identical root
cause via `_integration_status_cache`.

**How it was caught matters**: live-testing against a real always-refusing HTTP server
with real `time.monotonic()` timing. Not by unit tests — every existing test called the
function with a hand-picked `previous_status="operational"` and never exercised the
grace-then-still-down sequence at all.

### Basic-auth services misread as degraded (fixed 2026-07-23)

Services that gate their entire UI behind HTTP Basic Auth (Bazarr being the concrete
case) answered their `check_url` with a non-2xx login prompt. The checker treated
non-2xx as degraded, so a completely healthy service showed as degraded permanently.

Fixed by redefining "reachable" as *got a response at all*, rather than *got a 2xx*.

### 502 split out from the rest of the 5xx bucket (added 2026-08-10)

`_check_status_for_response()` classifies a 502 as `down` rather than `degraded`.
Reasoning: a 500/503/504 means the service itself is up but erroring or overloaded,
whereas a 502 means whatever sits in front of it (reverse proxy, gateway) could not
reach it at all — functionally identical to a connection failure from a visitor's
point of view.

This composed for free with `retry_count` and `_handle_incident_lifecycle`, since both
were already keyed off `status == "down"` regardless of *why*. No separate code path
was needed.

---

### No automatic copy of the database (fixed 2026-11-11)

The only database copies were a manual download and the snapshot taken before a
restore, although the file holds every setting, integration key and the history. A
daily `db_backup` task now keeps seven copies in `instance/db_backups/`.

### Nothing watched the portal from outside (fixed 2026-11-11)

The status page lives on the machine it reports on, and a frozen check loop left it
green. `PORTAL_HEARTBEAT_URL` now gets a ping at the end of every cycle, so an external
monitor notices silence; `/admin/tasks` shows when the last cycle finished.

## Public page and templates

### The missed service-card timestamp (2026-07-23)

The first pass at client-side local-time conversion covered the obvious spots —
announcements, incidents and their updates, maintenance windows — and missed the
service card's compact "upd. HH:MM" last-checked time, which kept rendering as raw
UTC.

Caught by the user testing rc.2, not by review and not by tests. The lesson that
became a rule: when adding a timestamp to the public page, grep for `_at[`, `[:16]`
and `[11:16]` across *every* template rather than assuming the obvious spots are the
only ones.

### The `<select multiple>` service picker (fixed 2026-08-10)

`admin_maintenance_form.html` rendered its multi-service `<select>` options with:

```jinja
'selected' if s.id in selected_ids or not window
```

Normal operator precedence makes that `(s.id in selected_ids) or (not window)`. On the
"new" form `window` is `None`, so **every** option rendered pre-selected regardless of
`selected_ids`.

Combined with the field hint telling the admin to ctrl/cmd-click to select more than
one, an admin who ctrl-clicked the single service they actually wanted thereby
*deselected* it while leaving every other service selected — submitting "everything
except the one I picked". That was the literal bug report.

Fixed by replacing the `<select multiple>` in both the maintenance and incident forms
with a checkbox list (`.checkbox-list` / `.field-check` in `static/css/style.css`).
`request.form.getlist("service_id")` reads identically from repeated checkboxes as
from a multi-select, so this needed zero `app.py` changes — and a checkbox's `checked`
state cannot have this class of bug at all, because no `or not window`-style fallback
expression is needed in the first place.

### `/api/incidents/more` — four pagination bugs in sequence (2026-08-10 → 2026-08-11)

Every one of these was caught live by the user, none by the test suite. Read all four
before "simplifying" the `?seen=` design back into something that looks tidier.

**1. Re-applying `max_age_days` on "load more".** Makes anything past the cutoff
permanently unreachable: the initial page hides it, and then the button hides it
again. The entire purpose of the button is to reveal what the initial view hid.
`api_maintenance_history()` drops the filter for the same reason.

**2. A positional `OFFSET`.** Counted against the *age-filtered* initial query, an
offset doesn't line up with an *unfiltered* continuation of that query — so it skips
past exactly the items that were supposed to be revealed.

**3. An `id < cursor` cursor.** Cannot express "everything I'm not already showing"
against a filtered view:
- Seeding from the **oldest** shown id skips anything hidden in an id-space *gap* — a
  still-open old incident can sit at a lower id than a newer resolved-and-hidden one.
- Seeding from the **newest** shown id instead re-returned every already-visible item
  below it, which made the button re-append the entire visible list on every click.
  That's the symptom the user reported as "completely broken, it loads the same
  indefinitely."

**4. The empty state didn't distinguish "no incidents exist" from "all hidden by
`max_age_days`"** (fixed 2026-08-11). With a filtered list of zero incidents,
`sections/incidents.html`'s load-more button — the only route to items 1-3 above —
lived entirely inside `{% if incidents %}`, so it vanished at exactly the moment it
was most needed, and the page claimed "No incidents recorded. All clear." while
incidents did in fact exist.

Fixed by having `index()` compute a separate `incidents_hidden` flag
(`not incidents and bool(db.list_incidents(limit=1))` — an unfiltered existence check
that only runs once the filtered list is already empty, so it costs no query in the
common case), and giving the template a third branch: nothing to show, but a distinct
message plus the same load-more button.

**Why excluding the shown ids is the only correct formulation**: it is simultaneously
gap-free and duplicate-free, because it states the intent directly instead of
approximating it with a position.

**The fails-closed narrowing.** The endpoint returns empty when `seen` is missing from
the query string *entirely*, or is oversized. A missing key is the genuine
stale-client signal (an old cached `public_history.js` sending `?offset=` instead —
see the cache-busting bug below), and answering that with "page 1" is precisely what
turned the stale script into an infinite duplicator. A `seen` key that is *present but
empty* (`?seen=`) is a different case and, since fix 4 above, legitimate: it's exactly
what the real button sends when the "all hidden" empty state is showing and there's
nothing on the page yet to list. The original fix treated both cases identically as
fails-closed — correct until item 4 gave an empty-but-present `seen` a real meaning.
There is a regression test from 2026-08-10 asserting the original merged behavior;
don't re-merge the two checks without re-breaking case 4.

### Stale cached JS shadowing a shipped fix (2026-08-10)

The documented update process is "extract the release zip over your existing folder",
which changes a JS file's *contents* but never its *URL*. Browsers kept serving the
previous release's cached copy.

A shipped `public_history.js` change (the pagination parameter switch above) was
silently shadowed this way, leaving an old script talking to a new endpoint: the
server ignored the obsolete parameter and re-returned the same page forever. This is
what produced the project-wide `asset_url()` rule. (`static/uploads/` logo URLs
already carried their own `?v=`, which is where the pattern was borrowed from.)

### `.incident-bubble` didn't read as a card (tightened 2026-08-01)

The first version had the right background, border, radius and padding, but was
missing `.service-card`'s `display: flex; flex-direction: column; gap` and its hover
border-transition. Close enough in a diff review to look fine; the user reported it
back as "not reading as a card."

The nested `.incident-updates` status-update list got a left border and a per-row dot
for the same reason — a flat list under a card didn't communicate "these updates
belong to this incident" without an explicit hierarchy cue.

Process note that came out of this: for a visual bug report, render a quick preview
using the app's actual CSS tokens and confirm the fix looks right before pushing,
rather than reasoning about CSS in the abstract.

### An admin `<h1>` drifting from its `{% block title %}` (caught 2026-08-11)

`admin_incidents.html`'s `<title>` correctly said "Incidents — Admin", but its `<h1>`
still read "Incidents & maintenance", stale from before Maintenance was split out into
its own nav item and page. The `<h1>` is what the user actually saw and found
confusing; a `<title>` is invisible unless you're looking at the browser tab.

Every other `admin_*.html` page's `<h1>` / `block title` / nav label matched 3-for-3
when surveyed — this was the only mismatch, not a systemic problem.

---

## Security fixes

### VM-name XSS via an inline `onsubmit` handler (fixed 2026-08-01)

The Hyper-V VM-name confirmation dialog interpolated the VM name straight into an
inline `onsubmit="return confirm('...' + x + '...')"` attribute.

Jinja's HTML-attribute escaping does not protect a value that the browser
HTML-decodes and then hands to the JS engine a *second* time as code. A VM name
containing a `'` — Hyper-V doesn't forbid it, and whoever can create or rename a VM
on the host isn't necessarily the portal's own web admin — could break out and inject
script.

Fixed by moving the value into a plain `data-*` attribute and reading it from a JS
listener instead (`static/js/admin_vm_control.js`), where it is only ever used as a JS
*string value*, never re-inserted into HTML or re-evaluated as code.

Found by a `/code-review`-style security pass over the session's accumulated diff —
not by manual review and not by the existing test suite.

### 2FA enrollment `KeyError` on a POST with nothing pending (fixed 2026-08-01)

`/admin/2fa/enable` crashed with a bare `KeyError` if a POST arrived with no pending
secret in the session — e.g. the session expired between the GET and the POST, or a
direct POST. Fixed by unconditionally ensuring a pending secret exists before
rendering, rather than only doing so in the GET branch.

Caught by live testing, not by the unit tests, which only covered the happy path.

---

## Integrations

### Byparr's `/health` timeout (fixed 2026-08-11)

A real user hit `Read timed out (read timeout=5)` against a genuinely reachable Byparr
instance.

Checked against Byparr's own source (`src/endpoints.py`): `/health` doesn't just ping
the process — it makes Byparr navigate to google.com and solve a real Cloudflare
challenge before responding. There is no lighter endpoint documented anywhere to
switch to, so `/health` was already the correct and only choice. The bug was purely
that the shared `TIMEOUT = 5` constant, fine for every other fetcher's plain fast REST
call, was far too short for this one specifically slow endpoint.

### The combined wizard's missing field set (fixed 2026-08-11)

`/admin/new/combined` used to be a completely separate, much smaller form than
`admin_service_form.html`: it only rendered and submitted
`name`/`icon`/`description`/`url`/`group_name` plus the integration fields.

Consequence: the `service_default_*` settings were never reachable from the wizard at
all, so `db.create_service()` silently fell back to its own hardcoded literals
(`0`, `5`, `"off"`…) instead of what the admin had actually configured. Anyone who
wanted retry/threshold/grace/API-health-mode set had to create the service through the
wizard and then immediately go and edit it.

Fixed by giving `admin_new_combined.html` every field `admin_service_form.html` has
(minus the extra-links repeater, which isn't on the plain "New service" form either —
not a wizard-specific gap), and updating `admin_new_combined()`'s POST handler to build
the same kind of `data` dict `admin_service_new()` does before calling
`db.create_service()`.

---

## Discord bot

### The prefix-command → slash-command rewrite (2026-07-22)

An earlier version matched a literal `!status` in `on_message`. It worked, but needed
Discord's privileged **Message Content** intent. Switched to slash commands on request,
backed by web research confirming Discord's own current guidance: prefix-command
convenience is not accepted as a justification for that intent, and slash commands need
no privileged intent at all. Setup no longer requires anything toggled in the Developer
Portal beyond inviting the bot.

### `build_snapshot_text()` was too vague to be useful (changed 2026-08-01)

The original rendered only an incident *count* ("3 open incident(s)"). User feedback
was that this was useless — changed to full per-incident detail: title, description,
status, affected service(s), start time, and every update.

The formatting choices were also specifically requested, not incidental: a bold title
line per incident, everything else as a `>` blockquote (consecutive `>` lines render as
one continuous left-barred block in every Discord client, giving the same "nested
detail under a title" hierarchy the public page's `.incident-bubble` gives visually),
and a blank line between separate incidents so multiple open ones don't run together.

### `stop()`/`restart()` — closing the fire-and-forget gap (added 2026-08-10)

The module was entirely fire-and-forget before this: `start()`'s `_run()` closure
discarded both the `threading.Thread` and the `discord.Client` instance, so nothing
outside the module could ever command a running connection to shut down.

Fixed by having `_run()` manage its own `asyncio` event loop explicitly
(`loop.run_until_complete(runner())`, not the `client.run(...)` convenience wrapper)
and stashing `client`/`loop`/`thread` in a module-level `_runtime` dict *before* the
client starts connecting. That is what lets `stop()` call
`asyncio.run_coroutine_threadsafe(client.close(), loop)` from a *different* thread (an
admin route's request-handling thread) and then `thread.join(timeout)` to know the
connection genuinely closed rather than merely being asked nicely.

### `_edit_tracked_status_message()` — a bare `except` that forgot live messages (fixed 2026-08-10)

`_refresh()`'s loop over tracked `/status` messages used to wrap
`fetch_message()`/`msg.edit()` in a bare `except Exception:
db.delete_discord_status_message(...)`.

That treated *any* failure — a timed-out API call, a momentary network blip, anything
at all — exactly like "the message was deleted by someone": immediately forgetting it
and forcing a brand-new `/status` run to get it back, even though the message was
still perfectly fine. This was a real reliability bug the user hit.

Fixed by extracting the edit into its own method that only forgets the tracked row on
`discord.NotFound` (genuinely gone) or `discord.Forbidden` (access revoked).

### `on_resumed()` — the permanently stuck "not connected" panel (fixed 2026-08-11)

`on_disconnect()` sets `_state["connected"] = False` and fires for *any* dropped
gateway connection, including an ordinary blip that discord.py resumes on its own
without a fresh login.

The catch: a resumed session fires only `on_resumed()`, never `on_ready()` again
(`on_ready()` is for a fresh identify only). With no `on_resumed()` handler, nothing
ever set `connected` back to `True` after the first disconnect-and-resume cycle — so
the admin panel insisted the bot was offline while it kept answering the slash command
and editing its tracked `/status` message the entire time. Confirmed by the user.

### The restart button that did nothing, and the loop that couldn't answer (fixed 2026-09-03)

**Reported as one bug, and it was two.** The bot would go offline on its own after
running for a while; restarting it from `/admin/system` did nothing at all, and only
restarting the whole process brought it back.

**The half with a definite cause.** `stop()` schedules `client.close()` onto the bot's
own event loop and waits on the future, then joins the thread. Both of those have
timeouts, and both were being allowed to expire quietly: the `.result(timeout=…)` raise
was caught and logged, `thread.join(timeout)` simply returned with the thread still
alive, and `_runtime` was left pointing at the connection that never went away —
because the only place clearing it is `_run()`'s `finally`, and `_run()` had not
finished. `start()`, called immediately afterwards by `restart()`, begins with
`if _runtime["client"] is not None: return`. So the button ran, flashed "Discord bot
restarted", and did nothing, for as long as the process lived. Every ingredient of that
was visible in the code; nothing in the test suite covered a `stop()` whose thread
refuses to end, because the fake runtime the existing tests used always stopped when
asked.

The fix is that `stop()` must leave `_runtime` in a state `start()` can act on, always
— it now reports whether the connection genuinely ended, abandons a wedged one, and
schedules `loop.stop()` onto it so the abandoned thread tears itself down the moment it
unblocks. `_forget_runtime()` carries the identity check that makes abandonment safe: a
late-finishing abandoned run must not clear the runtime of the connection that replaced
it, or `stop()` would have nothing to command and `start()` would be free to open a
second connection on the same token.

**The half that is still a suspect, not a conclusion.** Why it dropped in the first
place is unproven. The leading candidate is that `_refresh()` did all its reading
synchronously inside a coroutine — a dozen SQLite queries, and (whenever any resource
toggle is on) `monitoring.get_resource_snapshot()`, which falls back to a *blocking*
0.2s psutil CPU sample when its cache is stale and walks every mountpoint with
`psutil.disk_usage()`, a call that can stall for seconds on a sleeping or disconnected
drive. That runs on the same event loop that answers Discord's heartbeat. All of it now
goes through `asyncio.to_thread()`, which is right regardless of whether it was the
cause. **What would confirm it** is `instance/logs/app.log` containing discord.py's own
`heartbeat blocked` or `Shard ID None has stopped responding to the gateway` warnings —
logging is configured globally, so if it happened, those lines are already there.

**Not reproducible here**: this sandbox has no Discord gateway. What *was* exercised
live, against a real running portal with a deliberately invalid token (so the bot
thread dies on its own), is the whole failure-visibility path — the System page
correctly reading "Its connection thread isn't running (offline for 24s) — nothing is
currently retrying. Last error: Improper token has been passed.", the watchdog task
detecting the dead thread and reporting "bot was not running; started it", and the
restart button returning a clean success. The wedged-loop case itself is covered by a
test that fails on the previous implementation, not by a live repro.

### Verification record — the bot fixes, real Discord server, 2026-09-03

The user ran v1.8.3-rc.1 against their own portal and their own Discord bot and
reported it working end to end, specifically calling out the watchdog. That covers
the parts this sandbox cannot: a real gateway connection, the watchdog acting on a
real bot, and the restart path against a connection that genuinely exists.

**What that does and does not settle.** It settles the restart path and the watchdog.
It does *not* settle why the bot was dropping in the first place — the heartbeat
starvation theory (see above) predicts exactly this outcome, but so would several
other things, and "it stopped happening" is not a cause. The theory is deliberately
kept written down rather than closed out, with the two log lines that would confirm
it, because the cheapest moment to test it is the next time it recurs; there is a
matching entry in `ROADMAP.md` → "Known issues to investigate" so it isn't only
recorded in an archive nobody reads until something breaks.

---

## Self-update

### `update.py rollback --emergency` exists because of a live-testing find (2026-08-10)

The first version of `update.py` imported `updater` at module level. A real end-to-end
test — updating a throwaway install to an actual release whose `config.py` predated
`APP_ROOT` — left a tree where `updater.py` no longer imported. The designated recovery
tool was itself broken by the update it existed to undo.

Fixed by making every `update.py` import lazy and adding a self-contained emergency
path that reads only the `manifest.json` `updater.py` already wrote. Found by live
testing, not by review.

### Files a release dropped stayed installed (fixed 2026-11-11)

An update wrote the archive's files and nothing else, so a page, template or script
removed upstream (the "Clear this browser's cache" page and its scripts, the old
public `vms`/`activity`/`resources` templates) stayed on disk, importable and served.
Updates now keep `instance/installed_files.json` and remove what the next release
dropped. The update *to* this version is run by the old code, and the first list is
written from the archive after it, so neither would ever name these six files:
`updater.RETIRED_FILES` names them. Checked in a sandbox by updating a `git archive`
of `main` to one of the branch, with and without a list: all six removed, then put
back by a rollback. Not yet run on Windows.

### The em-dash `UnicodeEncodeError` (2026-08-10)

An em dash in `update.py`'s header line raised `UnicodeEncodeError` on a Windows
console using codepage 437. Found while writing the user's test instructions, before it
ever shipped. This is the recovery tool — it must not be able to fail on a decorative
character.

### `_prune_backups()` and default-argument binding (2026-08-10)

`_prune_backups()` reads the `KEEP_BACKUPS` module constant *inside* the function
rather than as a default argument value. A default arg binds at `def` time, which
silently ignores a monkeypatched constant — and made the pruning test pass for the
wrong reason until it was fixed.

### Verification record — sandbox, 2026-08-10

In the Linux sandbox: real end-to-end updates against the actual GitHub API and real
release zips, in throwaway installs. Real SHA-256 verification, 83/90 files replaced,
`instance/portal.db` / `.env` / `static/uploads/` confirmed byte-identical afterwards, a
real rollback, a real `--emergency` rollback, and a re-run correctly no-opping as "up
to date". The About page, the channel form, "Check now", the step-up-2FA refusal and
the kill-switch refusal were all exercised live against a running server.

Also confirmed live that day: GitHub *does* publish a `digest` field on release assets,
so the SHA-256 path is the one that actually runs, not the size-only fallback.

### Verification record — real Windows, 2026-08-10

The user updated an installed `v1.5.0-rc.2` to `v1.5.0-rc.3` **entirely through the
admin panel's button**, with waitress serving and the Discord bot connected at the
time, then rolled back with the CLI. Specifically confirmed:

- **`os.execv` in-place restart works on Windows.** The process came back ~2s later,
  re-bound port 5000, and the Discord bot reconnected on its own. This was the single
  biggest unknown in the whole feature.
- **`write_pending_marker()`/`check_pending_marker()` work end to end**: the restarted
  process logged "Update to 1.5.0-rc.3 completed - the app restarted successfully on
  the new version" and cleared the marker.
- **No Windows file-locking failure occurred** while replacing 90 files with the server
  live. Corollary: `REPLACE_RETRY_ATTEMPTS` and the retry-then-roll-back path remain
  **unexercised in the wild** — they didn't need to fire, which is not the same as
  having been proven to work.
- **The browser-side typed-confirmation JS works** — reaching the update at all
  required typing `UPDATE` to enable the submit button.
- `python update.py rollback` restored all 90 files on Windows.

**Still unverified** as of that date: relaunch under Task Scheduler after `os.execv`
(the user ran `python serve_waitress.py` from PowerShell directly, so a supervisor's
reaction to the in-place restart is unknown); the Windows file-lock retry/rollback
path; and `pip install` actually running during an update, since no release so far has
changed `requirements.txt`.

---

## Monitoring

### CPU and disk temperature on real hardware (confirmed 2026-07-23)

CPU temp via the ACPI thermal zone WMI namespace returns nothing at all on the user's
desktop. This is common rather than a bug: that WMI class is really meant for
laptops and OEM systems with ACPI-exposed thermal zones, not enthusiast desktop boards
that read sensors via the Super I/O / EC chip (which is what tools like HWiNFO do
instead).

`Get-StorageReliabilityCounter` also returned a literal `0` — not null — for one drive.
`_query_windows_disk_details()` now treats `0` the same as "no reading", since a real
drive is never 0°C, rather than displaying it as a genuine reading.

Neither of these swapped in a better data source. See `ROADMAP.md` → "More reliable
CPU/disk temperature via HWiNFO" for the two options considered and why neither was
built. Don't assume this area is fully fixed just because the obviously-wrong `0°C`
display is gone.

---

## Sessions and performance (v1.6.1, 2026-08-19)

### The random-logout / never-logout pair

Two separate reports that turned out to be two different bugs wearing one description
("session handling is inconsistent"):

**"A refresh sometimes logs me out mid-session."** `config.SECRET_KEY` fell back to
`"change-me-in-prod-" + os.urandom(8).hex()` whenever `PORTAL_SECRET_KEY` was unset —
a *different key every process start*. Flask signs the session cookie with it, so
every restart silently invalidated every logged-in session, and the next request
looked like a spontaneous logout. What made it feel random rather than
restart-shaped is how many things restart this app without the user thinking of it as
a restart: the in-app updater `os.execv`s itself, `/admin/system` has a restart
button, and a systemd/Task Scheduler unit restarts on failure. `.env.example` had
even documented the symptom ("without this, every restart logs you out of /admin") —
it was treated as expected behavior rather than a bug, which is why it survived this
long.

**"On other devices a single login lasts forever."** Nothing ever set
`session.permanent`, so Flask emitted a *browser-session* cookie: no `Max-Age`, so it
dies when the browser process exits. On a desktop that means being logged out
whenever the browser is closed; on a phone, whose browser is essentially never
closed, it means staying logged in indefinitely. Same code, opposite behavior, purely
by device habit — and no expiry anywhere on the server side to bound either.

The fix for the pair: persist a generated key to `instance/secret_key`, mark sessions
permanent with an explicit `Max-Age`, and add a server-side sliding idle timeout
(`session["last_seen"]`, default 12h, admin-configurable). Verified live: logged in,
killed and restarted `python app.py`, reused the same cookie jar — `200`, still signed
in, and `instance/secret_key` unchanged across both runs. The cookie jar showed a
30-day expiry instead of the previous `0` (session cookie).

### Refresh slowness: the suspected cause wasn't the cause

The report was "the client-side refresh cycle feels excessively slow", suspected to be
each refresh re-pinging every service synchronously. It wasn't: service checks have
always run in the background health-check thread, and `index()` only ever reads
`services.status` out of the database. Worth stating because it's the kind of guess
that's easy to "confirm" by finding *something* slow nearby and stopping there.

The measured cause was `db.get_uptime_percentage()`. It ran **once per service on
every public page load**, and each call was a full table scan of `status_history` —
a table with **no indexes at all** anywhere in the schema, which gains a row per
service per check *forever* and was never pruned. Benchmarked against a synthetic 90
days of history for 17 services (1.1M rows, 64 MB): **1042 ms per page load**, growing
without bound. On the user's real hardware (spinning disks, a loaded host) that is
comfortably seconds.

Three changes, each measured: one grouped `GROUP BY service_id` aggregate instead of N
queries materializing every row into Python; a **covering** index
`(service_id, checked_at, status)` — the `status` column is what lets SQLite answer
without touching the table at all, 131 ms → 43 ms, and a plain two-column index drops
straight back to a table scan; and a 60s TTL cache, since a 30-day uptime percentage
cannot meaningfully change between two page loads 60 seconds apart. Public page load
went from ~1 s to 13–45 ms locally.

Two smaller things found in the same pass: `psutil.cpu_percent(interval=0.2)` *sleeps*
0.2 s and was being called from inside request handlers (moved to the background
thread, which until then had been a no-op on non-Windows entirely), and
`GetVolumeInformationW` — which can block until a spun-down Windows drive spins up —
ran per disk per page load rather than once per device.

### `CLAUDE.md` said Playwright was pre-installed. It wasn't.

`CLAUDE.md` had instructed sessions to use a "pre-installed Playwright/Chromium
browser" and explicitly *not* to run `playwright install`. On 2026-08-19 neither
existed in the sandbox — no `playwright` module, no `ms-playwright` cache, no
chromium on `PATH` — so the browser-verification step documented as mandatory was
quietly skipped for a whole release instead.

Worth recording because of the shape of the mistake rather than the mistake itself: a
note about the *environment* went stale in a file whose staleness checks are all
aimed at the *code*. The corrected instruction is simply to install it
(`pip install playwright && python -m playwright install --with-deps chromium`, about
a minute) rather than to trust a claim about what's already there.

### "The portal stops responding when the host is loaded"

Raised as a separate, root-cause-unknown symptom. Two structural contributors were
confirmed by inspection, on top of the page-load cost above:

1. **SQLite was in `delete` (rollback journal) mode**, where readers and writers block
   each other database-wide. The background health-check thread writes every cycle
   (two writes per service), so any request touching the database waits on that lock —
   up to the 5 s busy timeout, then fails outright with "database is locked". Now WAL.
2. **waitress runs 4 request threads by default.** With requests that could each take
   a second or more, four concurrent visitors (or four auto-refreshing tabs) is
   enough to leave the portal answering nothing at all. Now `PORTAL_WAITRESS_THREADS`,
   default 12.

Neither was reproduced under real load — this is a diagnosis from the code, not a
confirmed fix. If it recurs, that's the thing to say: the remaining candidate is
simply the host being CPU-starved, which no amount of application tuning fixes.

---

## Scheduled tasks and Jellyfin user accounts (v1.7.0, 2026-08-21)

### The two silent no-op writes

Both bugs the test suite caught while the scheduler framework was being written were
the same shape, and neither would have raised anything. `record_task_run()` and
`update_task_schedule()` are `UPDATE` statements; a task whose row had never been
materialised (because nobody had opened its settings page yet) simply had nothing
updated. So "Run now" ran the task correctly, reported success, and recorded no
result at all — and saving a schedule appeared to save and changed nothing.

Both now go through `scheduler.run_task()` / `scheduler.save_schedule()`, which
ensure the row exists first. The lesson worth keeping: in a schema where rows are
created lazily, every `UPDATE` needs to know who guarantees the row.

### A convention test that fired on the comment explaining the convention

`test_the_visitor_session_helper_never_touches_admin_session_keys` checks that
`_end_user_session()` doesn't call `session.clear()`. Its first version searched the
unparsed function — including the docstring, which says *"Never session.clear() —
an admin who is also signed in..."*. The test failed on the sentence explaining why
it must not happen.

Fixed by stripping the docstring before inspecting. This is exactly the false
positive `CLAUDE.md` warns about: a check that fires on correct code teaches people
to ignore the file it lives in.

### What "fall back to the cached user list" could and couldn't mean

The original brief asked for authentication to "fall back to the cached user list"
when Jellyfin is unreachable. That turned out not to be implementable as stated, and
the reasoning is worth keeping because it will come up again:

Jellyfin does not expose password hashes over its API (and must not), so the cached
list contains no material to verify a password against. "Falling back" to it could
only mean accepting any username that appears in it — which is not degraded
authentication, it is none.

What was built instead: sign-in always requires a live answer from Jellyfin, and an
outage refuses *new* sign-ins while leaving every *existing* session working
(validated against the cache, never against Jellyfin). Nobody new gets in, everybody
already in stays in.

The awkward consequence, flagged rather than hidden: with `/report` gated behind
sign-in, a visitor who has never signed in cannot report an outage *during* that
outage. Hence `report_requires_login` being a setting an admin can turn off, and the
admin page saying so explicitly.

### First real-Jellyfin feedback on rc.1 (2026-08-21)

The integration itself worked first time against Adam's real Jellyfin — the part
that could only be guessed at in this sandbox (the `/Users` and
`/Users/AuthenticateByName` response shapes) turned out to be right. Three things
came back from actually using it:

**The sign-in link was invisible.** It was a plain text hyperlink in the topbar, in
the same faint monospace as "next refresh in 60s", and it scrolled away. Replaced
with a solid pill button in a fixed cluster shared with the theme toggle.

That change then produced a bug that only a browser could show: the fixed cluster
rendered *on top of* the topbar's right-hand text. Every route-level test passed,
because the HTML was perfectly correct — the elements just occupied the same
pixels. Fixed by reserving padding on `.topbar`, and verified with a scripted
bounding-rect overlap check at both desktop and phone widths rather than by
squinting at a screenshot. Worth remembering as the general shape: **route tests
cannot see layout at all**, and "it renders" is not "it's readable".

**"Report with the username" was already built.** Verified live before writing any
code — a signed-in user's report stored and displayed their Jellyfin username
correctly. It just wasn't obvious in a seven-column table. The genuine gap was
next door: "create incident from this report" dropped the reporter entirely, so the
one action an admin takes on a report was the one place the attribution vanished.

**Per-user blocking** was a new request, and its one real trap is worth recording
because it would have been silent: `replace_jellyfin_users()` is a full
delete-and-reinsert, so an admin-set flag that isn't explicitly carried across the
sync gets wiped on the next run — blocking someone, then finding them able to sign
in again an hour later, with nothing in any log to explain it.

### The account page, and two bugs only a screenshot could find (2026-08-21)

Adam's feedback after end-to-end testing rc.2 was that a report went into a black
hole — no way to see whether anyone had looked at it, what came of it, or to hear
anything back. Hence `/account`.

Almost all of it surfaces facts that already existed in the database. Worth
recording because it's a recurring shape in this project: the feature that felt
missing wasn't missing data, it was missing *visibility* of data the admin could
already see.

**The theme preference was the genuinely hard part**, and not for any reason visible
in the requirement. It has three inputs (this browser's `localStorage`, the account
preference, the OS) and — because of the anti-flash script — *two* independent
implementations of the precedence order. The failure modes are all quiet:

- If the inline script and `theme.js` disagree, the page loads in one colour and
  switches a moment later.
- If `localStorage` outranks the account preference (which it must — it's the more
  recent deliberate action on that device), then saving "Light" on the account page
  changes every other device and visibly *not* the one you're sitting at. That is
  the most confusing possible outcome, and it's the default behaviour unless
  something explicitly syncs the local value after a save.
- If "Auto" doesn't *remove* the local override, it keeps whatever was last toggled
  on that device forever, which is not what "auto" means.

All three were driven through a real browser across seven scenarios rather than
reasoned about.

**Two bugs a screenshot caught and the test suite could not**, both in the same
render: the admin reply textarea kept the browser's default white background,
unreadable in dark mode, because the shared input styling is scoped to `.field` —
a block-level form row, the wrong shape for a control sitting in a table cell. And
the reports table's timestamp was raw UTC, never having used the `local-time`
conversion every other timestamp in the app goes through. Both had passed every
route-level test, which asserts on content and cannot see colour or layout at all.

### One column, then a table: the report reply (2026-08-21)

The reply shipped in rc.3 as a single `admin_reply` column, which was exactly right
for what was asked ("let the admin answer") and exactly wrong the moment the next
request arrived ("let the user reply back"). Replacing it with a `report_messages`
thread was the obvious fix; two details were not:

- **The old column had to be backfilled, not abandoned.** rc.2 and rc.3 were running
  on a real server with real replies in that column. Dropping it would have silently
  deleted somebody's conversation on update. It's seeded into the thread by an
  idempotent one-time insert in `init_db()`, the same shape as the two
  multi-service backfills that predate it, and the column is left in place unread.
- **The admin needed an unread signal too.** The single-reply version only ever had
  one direction to notify, so only the user had a badge. Making it two-way without
  adding the admin's half would have produced a conversation where the admin never
  learns anyone answered — which is worse than no reply feature at all, because the
  user reasonably assumes their message was received.

Also worth noting for its own sake: editing was dropped in the move. The single
column allowed rewriting a reply in place, which meant the other side could be
looking at text that no longer existed. Append-only is the correct shape for a
conversation; a correction is just another message.

### Verification record — sandbox, 2026-08-21

Exercised against a **stand-in Jellyfin** — a small HTTP server implementing
`/Users`, `/Users/AuthenticateByName` and `/Sessions/Logout` from Jellyfin's
documented response shapes — because no real Jellyfin exists in this sandbox:

- user sync populating the cache (3 users, including a disabled one);
- sign-in with a correct password, a wrong password, and a disabled account;
- the short-lived access token being revoked immediately (observed arriving at the
  stand-in server's `/Sessions/Logout`);
- a signed-in visitor refused on `/admin`, `/admin/services`, `/admin/settings`,
  `/admin/users`, `/admin/tasks`, `/admin/resources`;
- authenticated reporting, with the reporter's Jellyfin username recorded on the row;
- **Jellyfin taken down mid-session**: the signed-in session survived repeated
  requests, a new sign-in was refused with the "can't reach Jellyfin" message rather
  than a password error, and a sync attempt during the outage failed while leaving
  all 3 cached users intact;
- a user removed from Jellyfin losing their session on the next request after a sync;
- **a real process restart** against the same database: the signed-in session and the
  task's schedule and last-run history both survived.

Also driven through a real Chromium (Playwright), which is what confirmed
`static/js/csrf.js` actually injects the token into the two new forms — `/login` is
CSRF-protected, so had it not, nobody could have signed in from a browser at all
while every curl-based test still passed. No console errors on any new page.

**Not verified**: any real Jellyfin instance. The response shapes of `/Users` and
`/Users/AuthenticateByName` come from Jellyfin's API documentation, not from
observing a running server, and the `Authorization` / `X-Emby-Authorization` header
pair is belt-and-braces for older builds rather than something confirmed necessary.

## Database restore, and the restart that never came back (v1.8.0, 2026-08-21)

### The restart that never came back

Found while live-testing the new database restore, which ends by re-executing the
process. The restore itself worked perfectly - the right data came back, the safety
snapshot was written - and then the portal simply did not return. No process, nothing
listening on 5000, and nothing in the app log. The only trace was two lines at the very
bottom of the console output:

```
 * Serving Flask app 'app'
Address already in use
Port 5000 is in use by another program.
```

The cause is a deliberate Werkzeug behaviour meeting a deliberate one of ours.
`werkzeug.serving.run_simple()` calls `srv.socket.set_inheritable(True)` and exports
the descriptor as `WERKZEUG_SERVER_FD`, so that its auto-reloader can hand the same
bound port to a child process. Marking the socket inheritable is exactly what stops
`os.execv` from closing it. But the re-executed process only *adopts* that descriptor
when the reloader is active (`WERKZEUG_RUN_MAIN`), which it never is here - the app
runs `debug=False`. So the new image tried to bind a port its own previous image was
still holding, failed, and exited.

Three things about this are worth remembering:

- **It was never a restore bug.** `_restart_process()` is used by `/admin/system`'s
  restart button and by the self-updater, both of which shipped long before this. Any
  install run as `python app.py` - which is what the README's Quick start tells you to
  do - has had a restart button that killed the portal, and a self-updater that
  installed the update and then took the portal down for good.
- **Production was never affected**, which is why nobody noticed. `serve_waitress.py`
  is the documented production entry point and waitress never marks its socket
  inheritable, so there the descriptor is closed at exec and the rebind succeeds.
- **The mocked tests could not have found it.** They assert that the route *called*
  `_restart_process()`, which was true and remained true throughout. Nothing short of
  actually restarting a real process and asking whether it came back would have caught
  this - and CLAUDE.md at the time said not to do that. That rule has been amended:
  `control_host()` (reboots the machine) stays never-live; `_restart_process()` (re-
  execs this app) now has to be exercised live at least once when restart behaviour
  changes.

The fix is `app._release_dev_server_socket()`: pop `WERKZEUG_SERVER_FD` from the
environment and close that descriptor immediately before `os.execv`. It is a no-op
under waitress, and any failure is swallowed - not being able to close a socket must
never be the reason a restart doesn't happen. Verified two ways: an isolated probe
that binds a port the way `run_simple` does, execs itself, and reports whether the
rebind succeeded (fails without the fix, succeeds with it), and a real end-to-end
restore showing the same PID answering HTTP 200 two seconds later.

### What the restore was tested against

A real backup produced by the existing "Download a backup" button, on a live server:
a service added *after* the backup was taken vanished on restore and one present in
the backup came back, proving the file was genuinely replaced rather than merged. The
refusal paths were exercised live too - a text file, and a valid SQLite database
containing an unrelated `movies` table - and in both cases the live database was
byte-unchanged and no safety snapshot was written.

Not tested against: a database large enough to approach the 64 MB cap, a genuinely
corrupt-but-openable database (the corruption test mangles bytes and SQLite rejects it
at open time rather than at `integrity_check`), and Windows, where `os.replace` over a
file another process holds open behaves differently than it does here.

### The extraction cap that couldn't benefit from zip compression (fixed 2026-08-30)

The gap flagged above ("not tested against: a database large enough to approach the
64 MB cap") turned out to hide a real bug, found live-testing a restore on the user's
actual database: a 140 MB `portal.db`, zipped by the existing "Download a backup"
button down to 30 MB - comfortably under the 64 MB upload cap - was refused at
restore with `"The database inside that zip is too large (140 MB)"`.

The cause: `MAX_EXTRACTED_DB_BYTES` (the cap on the database's own size once
extracted from the zip - the actual zip-bomb guard, checked against bytes genuinely
read during extraction, never the zip's declared size) had been set to the exact same
value as `DB_RESTORE_MAX_BYTES` (the cap on the raw upload). That's backwards from
what accepting a zip is *for*: the whole point of zipping the backup at all is to let
a database larger than the upload cap through via compression, and a real SQLite
database compresses well - `status_history` especially, being mostly repeated status
strings and near-identical timestamps. Reusing the same number for both caps meant
compression could never actually buy anything; a database whose *uncompressed* size
exceeded 64 MB was refused regardless of how small the upload itself was.

This was pre-existing since the restore feature shipped in v1.8.0 - not introduced by
whatever change was being tested when it was found - confirmed by checking the same
line out on `main` before any other changes that session.

Fixed by making the two genuinely independent: `DB_RESTORE_MAX_BYTES` (upload cap)
raised to 128 MB for headroom, `MAX_EXTRACTED_DB_BYTES` (uncompressed-size cap) set
independently to 512 MB. Verified with a synthetic zip mirroring the real case (a
highly-compressible ~140 MB payload, compressing to well under 1 MB) now succeeding,
and a 600 MB declared inner size still correctly refused - the zip-bomb guard
mechanism itself was never the problem, only the cap value.

### The restore that couldn't replace its own open file (fixed 2026-08-30)

Reported from a real Windows install, immediately after the extraction-cap fix above
let a restore actually reach the replace step for the first time:

```
Restore failed: [WinError 5] Access is denied:
'...\instance\restore-88857qr6.db' -> '...\instance\portal.db'
```

Running as administrator, which ruled out a plain permissions problem and pointed at
file locking instead. The cause was a second bug in the same v1.8.2 performance
batch: `db.get_db()` had just been changed (a few commits earlier, same session) to
return one pooled connection per request instead of a fresh connection per call (see
CLAUDE.md's "Sessions, caching and DB performance" section for the full mechanism).
That pooled connection is opened at the very start of the request by `app.py`'s first
`before_request` hook and stays open for the request's entire duration - including
through `admin_restore_db()`'s own call into `db.restore_from_file()`, which ends
with `os.replace(staged, DB_PATH)`.

On POSIX, a rename succeeds regardless of who has the destination file open - the old
inode just stays valid for whoever already had it open. Windows has no equivalent
guarantee: `os.replace()` (via `MoveFileExW`) can fail with `ERROR_ACCESS_DENIED` if
*anything* still holds the destination open without `FILE_SHARE_DELETE`, and nothing
about SQLite's default Windows VFS guarantees that flag is set. The pooled
connection - opened by this same thread, for this same request, specifically because
of the change that had just shipped - was exactly such a handle. This sandbox is
Linux-only, so the full pytest suite and every manual restore test that session
passed cleanly; the failure mode structurally cannot reproduce outside Windows.

Fixed by having `db.restore_from_file()` call `db.end_request_scope()`
unconditionally before doing anything else - releasing the calling thread's pooled
connection (a safe no-op if there wasn't one, e.g. called from the `update.py` CLI)
before the checkpoint-then-replace sequence runs. Verified two ways, since the actual
Windows failure can't be reproduced here: a direct test asserting `db.get_db()`
returns a different (i.e. genuinely released, not the stale closed one) connection
after `restore_from_file()` runs inside a request scope, and confirming that test
fails without the fix and passes with it - proving it actually catches the class of
bug being fixed, not just that the code executes.

**Lesson worth remembering**: this shipped in the very same batch that introduced
`get_db()`'s pooling in the first place, and the original review of that change did
consider the database-restore route specifically (see its own commit message) - but
only reasoned about *other requests'* stale connections, not about the *current*
request's own pooled connection blocking its *own* replace. A change that holds a
resource open for a request's full duration needs checking against everything that
same request does before it ends, not just against what runs elsewhere.

## The log page, and keeping your place (v1.8.4, 2026-09-03)

### The save button that always scrolled you to the top

Reported while testing the new log page: "each time I click on apply it brings me to
the top of the page — and that's a bug not only with that apply button but anytime I
click on something like a save button".

The second half is what mattered. This was never a log-page bug: **every** admin form
POSTs and redirects back to the same page, and a browser starts a fresh page at the
top, so saving one field at the bottom of Settings meant scrolling all the way back
down. It had been true since the admin panel existed, and had simply never been named
— a good illustration of why "the user tests things and finds what you missed" is in
`CLAUDE.md` as a standing note rather than a compliment.

Two things came out of the fix that are easy to get wrong later:

- **`form.submit()` does not fire the `submit` event.** `admin_toggle.js` submitted
  that way, so a document-level listener never heard about it and flipping a switch
  far down a table would have kept jumping to the top while every other form behaved.
  `form.requestSubmit()` is the version that fires the event.
- **Restoring the scroll position hides the confirmation.** "Settings updated."
  renders at the top of the document; keep the reader at the bottom and they see
  nothing at all. The flash had to become a pinned message in the same change — the
  two are one feature, not a fix plus a decoration.

### The scroll compensation that ran twice

The live log tail trims old entries off the top as new ones arrive. Doing that shifts
everything below upward, so someone reading further up would watch the text slide out
from under them — the JS therefore measures the height it removed and subtracts it
from `scrollTop`.

In Chrome that made it *worse*: the browser implements scroll anchoring and had
already done exactly that adjustment, so the text slid **down** by the trimmed height
on every single update. Relying on the browser instead wasn't an option either —
Safari doesn't implement scroll anchoring at all, so the same code would have been
correct in one browser and broken in the other. The fix is `overflow-anchor: none` on
`.log-view` plus the explicit JS compensation: one mechanism, same behaviour
everywhere.

Only visible in a real browser, and only while scrolled up with entries arriving. The
unit tests could not have seen it, and neither could a screenshot.

### Two bad assertions, one real bug, in the same test run

Worth recording because the failures looked alike. A live-tail browser check came back
with four failures: two were the test's own fault — marker text reused from an earlier
run so `count() == 1` matched twice, and an assertion that `scrollTop` must not change
when trimming means it *should* — and one was the genuine scroll-anchoring bug above.
The lesson is not "distrust the tests", it's that a failing check needs reading before
it is either believed or dismissed; three of those four looked equally like real bugs
at first glance.

### Why the log rotates daily rather than per run

The log page opened on entries from a month earlier, because rotation was size-based
(2 MB x 3 files) and this portal is quiet enough that that spans months. Rotating on
every start was the obvious alternative and is the wrong one here: this app restarts
*itself* — the in-app updater re-execs, `/admin/system` has a button, systemd restarts
on failure — so a crash-restart loop would blow through every retained file and delete
precisely the history that explains the crash. Daily rotation with a retention count
(`PORTAL_LOG_RETENTION_DAYS`, default 7) is time-anchored instead, and a
"portal starting" banner keeps individual runs findable inside a day's file.

### Verification record — v1.8.4, 2026-09-03

The user tested the whole thing end to end on their own portal and confirmed it
stable: the log page, the live tail's scroll behaviour, the download, and the
panel-wide scroll-position fix. In this sandbox the same behaviours were driven in
Chromium against a running portal at 320-1440px, appending to a real log file — but
"stable" here rests on their run, not that one.

## Kiosk mode (v1.8.5, 2026-09-04)

### Why it polls a fragment instead of reusing the page reload

The public page has refreshed itself with `window.location.reload()` since the
beginning, and the obvious way to build a rotating kiosk display was to leave that
alone and rotate on top of it. It doesn't work. A reload restarts the page, so the
rotation restarts with it — at the default 60s refresh and a 20s rotation, views three
and four are reached exactly never, and every view that *is* reached arrives with a
white flash, on a television, forever.

So `/kiosk/views` returns the rotating views as a server-rendered HTML fragment and
`kiosk.js` swaps it in without navigating, restoring the view that was on screen
before the swap. That is the same shape `/api/incidents/more` and `/admin/logs/tail`
already use, so it needed no new convention — only the discipline of having the page's
own first render `include` the *same* partial, so a polled view cannot drift from one
that was there at switch-on.

Confirmed in Chromium against a live server: the data underneath the display changed
(a service renamed directly in the database), the change appeared on screen, the
rotation stayed exactly where it was, and `performance.getEntriesByType('navigation')`
stayed at 1 — the page never reloaded.

### A test that reported a bug it had caused itself

The first version of that refresh check forced a later view on screen by toggling the
`kiosk-view--on` class from JavaScript, then asserted the view survived a poll. It
didn't: the display snapped back to Services, which looked exactly like the bug the
whole design existed to avoid.

It wasn't one. Toggling the class reaches the DOM but not `kiosk.js`'s own rotation
index, so the module still believed it was on view 1 and restored view 1 — correctly.
Rewritten to let the rotation advance on its own, the assertion passed. Worth recording
next to the log-page entry above, which makes the same point from the other side: a
failing check has to be read before it is either believed or dismissed.

### Two gates per view, because one would have been a way around a setting

`/kiosk` is public, and a wall display showing Hyper-V VM names is a different
disclosure from a status page showing service names. Gating the VMs view on its kiosk
checkbox alone would have meant an admin who had deliberately switched `show_public_vms`
off could publish exactly that data by ticking a box on a different page — the same
class of mistake the public sub-pages already guard against by putting the visibility
rule in one shared builder. So `vms` and `resources` hand `KIOSK_VIEWS` the *same*
predicates `/vms` and `/resources` use, and the settings form says out loud when a
ticked view is being held back by one of them.

### The small screen that showed the top third of a list (fixed 2026-09-04)

Reported against rc.1: "for small screens it should scroll down and up automatically
during these 20s". Correct — a view too tall for the screen just sat there showing its
first few rows, and on a 7" tablet that is most of them.

Each view now travels to the bottom and back within its own rotation slot, on fractions
that sum to 1 so it is back at the top when the rotation next reaches it. Two details
worth keeping:

- **It has no breakpoint and doesn't need one.** The trigger is whether
  `scrollHeight - clientHeight` actually exceeds a threshold, so "small screen" is
  measured rather than guessed — a television with six services never moves, the same
  page on a tablet does, and a television with forty services scrolls too, which a
  media query would have got wrong.
- **A manual scroll hands control over for the rest of the slot.** The naive version of
  that check switched the animation off on its own first frame, because assigning
  `scrollTop` fires a `scroll` event exactly like a human does. It compares against the
  position the animation last wrote instead.

### The one-second rotation tick that made "20 seconds" mean 20-to-21

Adding the auto-scroll meant tracking elapsed time as a timestamp rather than a seconds
counter, since a scroll that moves once a second reads as a fault. That immediately
exposed something the counter had been hiding: rotation was checked on a 1s
`setInterval`, which can only notice that 20 seconds have passed at the first tick
*after* they have. Every slot ran 20 to 21 seconds.

Small, and nobody would have filed it — but it surfaced as a test failure that looked
much worse than it was. A sampler sleeping for exactly the rotation interval drifted
against the slightly-longer real slots and reported a view appearing twice in a row,
which reads as a broken rotation. Rotation, the progress bar and the auto-scroll now
share one `requestAnimationFrame` loop and one clock; measured slots are 5.98-6.04s
against a 6s setting.

That test needed two corrections of its own before it was measuring anything, and both
are the same mistake in different clothes: sampling at a guessed cadence rather than
watching for transitions, and then treating the very first interval — which starts at
the test's first poll, not at the display's own slot start — as if it were a slot.
Third entry in this file about a check that had to be read carefully before being
believed or dismissed.

### Verification record — v1.8.5, 2026-09-04

Driven in a real Chromium against a live portal on a scratch database: rotation through
all five views and wrapping back round with slots measured at 5.98-6.04s against a 6s
setting, the auto-scroll travelling a 518px overflow and returning to the top inside one
20s slot at 800x480 while a 1920x1080 view that fits stayed still, the polling refresh
keeping both its place and its scroll position while bringing in changed data with zero
navigations, the "reconnecting" banner raising after two failed polls and clearing on
recovery, cursor hiding after idle, and no page overflow in either axis at 1920x1080,
1024x768 or 800x480, in both themes. Plus the full pytest
suite and `curl` against every new route.

**The VMs view was rendered from injected fake VM data.** This sandbox is Linux with no
Hyper-V, so `monitoring.get_cached_vm_snapshot()` returns an empty list and the view
would otherwise skip itself. What that screenshot proves is the template and the
two-level gating; it says nothing about VM detection, which remains Windows-only and
unverifiable here.

**The user then tested the whole feature end to end on their own portal and confirmed
it stable**, which is what promoted it from `-rc.2` to the `v1.8.5` release. That run
is the only evidence about real hardware in this entry: everything above it happened in
a Linux sandbox against a stand-in.

Two things remain reasoned about rather than observed even so. `prefers-reduced-motion`
on a television browser was never exercised — the discrete-cut fallback is written from
the spec, not from watching one do it. And the VMs view's *detection* half still has no
evidence behind it; if VM rows ever fail to appear on a real Hyper-V host, that path has
never actually run here.

The header of this file says the range stops at 2026-08-21; it now runs to 2026-09-04.

## Notifications, and the day one event became twenty emails (v1.8.6, 2026-09-05)

Reported by the user in one sentence: "when a scheduled maintenance starts, it will send
one e-mail per concerned service, so if i check 5 services, it will send 5 e-mails in a
row instead of one containing the 5 of them." They then asked whether Discord had the
same problem, and later confirmed ntfy did too. All three did, from one cause.

### One notification per service instead of one per window (fixed 2026-09-05)

`db.process_maintenance_windows()` returns one event **per service**, which is right:
that is the granularity the status flip and the per-service `pre_status` snapshot
operate on. `app._process_maintenance_and_notify()` looped straight over those events
and sent a full notification for each one.

So a window covering five services produced five `notifications.notify()` calls - and
`notify()` fans out to the Discord webhook, ntfy *and* email from the same call, which
is why one root cause presented on all three channels at once. It also queued five
per-user rows, each of which delivers both an email and a Discord DM, so an opted-in
visitor got five of each as well. Five ticked services, twenty-odd messages.

The fix groups the events back up by `(window id, transition)` before anything is sent.
The multi-service *incident* notification had been joining its service names since
multi-service support was added; maintenance simply never was.

Measured live afterwards, against a real server with a webhook receiver and a real SMTP
sink: a five-service window's start and end produced **four emails in total** (one admin
alert and one per-user copy, per transition) where the old code would have produced
twenty, plus exactly one Discord webhook post and one ntfy push per transition, each
naming all five services.

### "I didn't turn maintenance email on and got one anyway" - two email systems, no sign saying so

Reported in the same session. It turned out not to be a gating bug at all, and the
empirical check is worth recording because the conclusion was not the obvious one.

Set up on a live server with a real SMTP sink: a user whose `/account` page said
maintenance email was **off**, whose per-user queue was consequently **empty** - and who
still received "Maintenance started". The reason is that this app has two entirely
separate email paths and nothing anywhere said so:

- `notifications.notify()` -> `send_email()` goes to the **admin alert list**
  (`smtp_recipients`, Notifications -> Email). It sends every incident, maintenance and
  low-disk alert to everyone on that list and **ignores per-user preferences entirely**,
  by design - an alert list individual people could silence would not be an alert list.
- `user_notify.deliver()` is the per-user path, and is what the account page's
  checkboxes gate.

The user had put their own address on the admin list, which is the obvious thing to do
on a personal portal. Nothing in either page hinted that the checkbox did not govern it.
Both pages now say it plainly. The behaviour itself was left alone.

### The same event arriving twice (fixed 2026-09-05)

Following on from that, the user asked: "just check if i turn on both of them it doesn't
spam me twice (we never know)." It did. Verified live - one address, both paths on, two
emails seconds apart:

```
to=me@example.com  Subject: Maintenance started
to=me@example.com  Subject: Maintenance started: Jellyfin, Alpha
```

`deliver()` now skips the per-user **email** when that address is already on the admin
alert list and the event is one the admin channel covers (`ADMIN_ALERTED_EVENTS`, which
is deliberately just `maintenance`). The admin alert wins because it is the copy that
cannot be switched off per-person. Scoped narrowly on purpose: the admin channel sends
no report replies, announcements or "your request arrived", so those must still reach an
admin like anybody else, and a Discord DM is never suppressed - the admin webhook posts
to a *channel* while a DM goes to a *person*, so those two are different destinations
rather than duplicates.

### Two more bugs the audit turned up, both silent (fixed 2026-09-05)

Neither was reported; both were found by auditing the whole path after the above, and
both were confirmed empirically against a live database before being fixed.

**Unconfigured users were shown a promise nobody kept.** `get_user_preferences()`
reports the admin's configured defaults for a user with no `user_preferences` row - so
that user's own account page renders the box **ticked**. `users_opted_into()`, which is
what actually queues a broadcast, read only the `user_preferences` table, so such a user
was never queued. `notify_email_announcements` ships **on** by default, so in practice
announcement emails silently reached nobody who had never opened their account page.
The two functions now agree.

**The test button worked and real notifications didn't.** `deliver()` read
`notify_email`/`notify_discord_id` straight off the preferences row, while
`send_direct()` (the admin's per-user "Send test email" button) and
`needs_contact_details()` both resolve through `contact_for()`, which also knows about
the details Seerr holds. So someone whose address Seerr knew, but who had never typed it
into this portal, had every automated notification dropped as "no contact details" while
the admin's test message reached them without trouble. That combination is close to
undiagnosable from outside: the test says it works, and nothing ever arrives.

### What was and wasn't verified (2026-09-05)

Verified live, driving a real Chromium against a running server with a real SMTP sink
(`aiosmtpd`) and an HTTP receiver standing in for the Discord webhook and ntfy:

- Five services ticked on one window through the actual admin form -> one Discord post,
  one ntfy push, one admin email and one per-user email per transition, each naming all
  five services.
- The full preference matrix, by observing what the SMTP sink actually received: opted
  out -> never queued; Discord-only -> queued but no email; on both lists -> the
  duplicate suppressed; no preferences row -> follows the admin default.
- The reported "email despite the box being off" scenario, reproduced exactly and then
  explained.
- Both changed pages rendered in Chromium with no console, page or request errors.

Not verified: no real Discord gateway, so the per-user **DM** half of the fan-out is
still mocked-only, as it has always been in this sandbox. No real Jellyfin either, so
the signed-in visitor's own `/account` page was exercised through
`/admin/users/<id>/account`, which renders the same template through the same save path.

## Two ways a misbehaving external service looked like a portal bug (2026-09-05)

Both reported from the user's own `instance/logs/app.log`, on the same evening, shortly
after v1.8.6 went on. Neither was visible from the UI at all - the log was the only
place either showed up, which is a decent argument for the log page existing.

### The username that was posted as an email address (fixed 2026-09-05)

```
WARNING [notifications] Email to 1 recipient(s) failed: {'zellowz_': (553, b'5.1.3 The
recipient address <zellowz_> is not a valid RFC 5321 address...')}
WARNING [notifications] Email to 1 recipient(s) failed: {'saint boboniolo': (553, ...
```

Seerr fills a user's `email` field with their **username** when it imports a Jellyfin
account that has no email of its own. `fetch_seerr_users()` copied that verbatim into
`seerr_contacts`, `adopt_seerr_contact()` promoted it into `user_preferences` on the
person's first account-page visit, and delivery then handed a bare username to Gmail.
Once per notification, per affected user, indefinitely.

Worth noting for the record that **v1.8.6 made this more visible**: before it,
`deliver()` read the preferences row directly, so only a value that had been adopted or
typed was used. Fixing that to go through `contact_for()` (correctly - it was dropping
real notifications) also meant the Seerr-cached value became reachable. The underlying
bad data predates it either way.

Guarded at four layers, because each is reachable without the others: the source
(`fetch_seerr_users()` no longer caches a non-address), `save_contact()` (which now
validates for *every* user - the existing check lived in `push_seerr_contact()`, which
only ever runs for users with a Seerr link), `contact_for()` (a stored non-address reads
as no address, so nothing has to wait for a restart) and `send_email()` (which also
covers the admin recipient list - free text nobody was validating).

**The check is deliberately permissive**, and the near-miss is the interesting part. The
first draft required a dot in the domain, matching `integrations._EMAIL_RE`. That draft
would have *deleted* a working `admin@nas` or `root@localhost` during the startup
cleanup - perfectly deliverable on the kind of home LAN this portal runs on, where a
relay on the same machine is normal. Caught because three existing tests using dot-less
addresses went red. The rule now only has to catch what it exists to catch: bare
usernames, which have no `@` at all. `integrations._EMAIL_RE` stays strict and separate
because it answers a different question ("will Seerr accept this") where a refusal costs
nothing.

Already-stored values self-heal: `_clean_non_email_contacts()` runs on every startup,
blanks what isn't an address, logs what it cleared and by design becomes a no-op
afterwards. Verified against a database seeded with the exact reported values - cleared
on the next `init_db()`, a real address beside them untouched, second restart silent.

### A 502 that read like a crash (fixed 2026-09-05)

```
ERROR [scheduler] Scheduled task 'seerr_approvals' failed
Traceback (most recent call last):
  ...
requests.exceptions.HTTPError: 502 Server Error: Bad Gateway for url: https://...:5055/...
During handling of the above exception, another exception occurred:
  ...
RuntimeError: Could not read pending requests: 502 Server Error: Bad Gateway
```

Seerr, behind a Tailscale tunnel, answered 502 for a moment. The task did exactly the
right thing - refused to overwrite a real pending count with 0, and raised so the run
was recorded as failed - but `run_task()` logged it with `.exception()`, so a transient
hiccup at the other end produced a two-deep chained traceback. The user reported it as
an error they couldn't explain, having noticed nothing wrong as a user. They were right:
nothing was wrong, and the log said otherwise.

`scheduler.TaskUnavailable` now covers this. The run is **still recorded as failed** -
the work didn't happen and `/admin/tasks` must say so - and only the logging changes, to
one warning line carrying the reason. `run_task()` additionally walks the exception
chain for a `requests` error, so the tasks that simply let one propagate (the Jellyfin
and Seerr contact syncs) get the same treatment without each needing to know this
exists. **A genuine bug in a task still gets its full traceback**, which is the half
with a test on it, because it is the half that would quietly rot.

Verified by reproducing the exact reported call, with the same URL, and reading the
resulting log line.

## Expiring announcements, and two bugs found building them (v1.8.7, 2026-09-05)

### The window times that were an hour out (caught before shipping)

The admin list renders an announcement's window through the usual `.local-time` span,
and in this sandbox it looked perfect. It was wrong.

A `datetime-local` field submits `2099-01-01T00:00` - no offset - and that form is
parsed by JavaScript as **local** time, not UTC. So `local_time.js` was shifting every
window time by the viewer's own offset. Invisible here, because this sandbox's browser
and clock are both UTC, which is the whole reason it nearly shipped: the check that
found it was re-running the page in a Chromium context set to `Europe/Paris`, where
00:00 UTC has to render as 01:00 GMT+1 and was rendering as 00:00.

Fixed by appending an explicit `Z` to `data-utc`. Worth noting that the *maintenance*
list sidesteps this by not converting at all - it prints raw UTC text - so it was never
a model to copy, and any future timestamp sourced from a `datetime-local` field has the
same trap.

### The stray `</div>` (fixed 2026-09-05)

Found while building the settings filter, not by looking for it. The filter groups
fields by the `.form-panel` they sit in, and it kept finding seven of them out of
twenty-seven. Searching "timeout" - a setting that plainly exists - matched nothing.

`admin_settings.html` had one `</div>` too many, which closed the `<form>` element
early: from "Public page layout" downwards, every field was parsed as a child of
`<body>`.

It had presumably been there a long while and was completely invisible, because an
input's **form owner is fixed at parse time**. The fields still submitted, still saved,
and the page still looked right; only something reasoning about DOM *structure* could
see it.

The test for it is instructive. The first attempt used `html.parser` to track `<form>`
depth and check no input fell outside - and it **passed with the fault reintroduced**,
because `html.parser` tokenises rather than implementing HTML5 tree construction, so a
stray `</div>` doesn't affect its idea of form depth at all. What works is counting
`<div>` against `</div>` on the *rendered* page (Jinja conditionals make a
template-level count give false positives) across every admin page - all sixteen
balance at zero, so it's a real invariant rather than a number that happened to fit.

### The feature itself

Asked for as "an expiring system such as incidents and maintenance for announcements".
Two optional fields; blank means no bound, so an announcement with neither behaves
exactly as one did before - pinned by a test, because that is the property the whole
thing has to preserve on an existing install.

The design choice worth keeping is that **expiry is evaluated at read time**, not by a
scheduled job flipping a stored flag. Nothing can fall out of sync, a window that opened
or closed during downtime needs no catching up, and extending an expired announcement
brings it straight back rather than needing the admin to switch it on again - with a
flag, "expired" would also be indistinguishable from "an admin turned this off".

Sending a notification for an announcement that isn't currently showing is refused in
all three send paths: it would point people at something they can't see, in both
directions.

### The settings filter, and what it became

The first cut was an in-page filter box on `/admin/settings` alone. The user's response
was that it should be a bubble floating on every admin page, searching the whole panel -
which is the right shape, and the reason is that "which page is that setting on" is the
actual question. It was replaced rather than kept alongside: two search UIs on one page
is worse than either.

The property that needed verifying in a browser rather than reasoned about, while the
in-page filter existed: **hiding was visual only**, so saving while filtered saved the
whole form. Confirmed by ticking a checkbox, filtering it off screen, saving, and
checking it held - because the alternative failure mode silently resets every setting
not currently visible.

### The panel-wide search, and the index that can't drift

The design decision worth keeping is that **the index is derived from the admin
templates**, not hand-written. A hand-maintained list of several hundred settings would
be wrong within two sessions and wrong *invisibly*: a missing entry looks exactly like a
setting that doesn't exist. Deriving it means adding a setting adds it to the search.

The tempting alternative - render each admin page and read the DOM - is worse than it
looks. Rendering `/admin/reports` marks messages as read and `/admin/logs` reads files
off disk, so an index built that way would give a search box side effects. Templates are
inert.

The one hand-maintained part is `PAGES`, one row per page. Two tests keep it honest, and
the second earned its place immediately: `test_every_registered_endpoint_actually_
resolves` failed on the first run with `Could not build url for endpoint
'admin_clear_browser_cache'` - the real name is `admin_system_clear_browser_cache`.
Without that test the typo surfaces as a `BuildError` in front of the user, on a search.

One ranking problem worth recording because the fix is non-obvious: searching "2fa"
originally returned the four step-up code prompts dotted around the panel and *not* the
Two-factor auth page, because those prompts' labels literally say "2FA code" while the
page's own label says "Two-factor auth". Fixed by giving only the page-level entry a set
of aliases drawn from its template and endpoint names, scored just below a title match.
Giving every entry aliases would have boosted every control on that page equally and
lost the distinction.

### What was and wasn't verified (2026-09-05)

Verified live, driving a real Chromium against a running server with a real SMTP sink
(`aiosmtpd`) and an HTTP receiver standing in for the Discord webhook and ntfy:

- Five services ticked on one window through the actual admin form -> one Discord post,
  one ntfy push, one admin email and one per-user email per transition, each naming all
  five services.
- The full preference matrix, by observing what the SMTP sink actually received: opted
  out -> never queued; Discord-only -> queued but no email; on both lists -> the
  duplicate suppressed; no preferences row -> follows the admin default.
- The reported "email despite the box being off" scenario, reproduced exactly and then
  explained.
- Both changed pages rendered in Chromium with no console, page or request errors.

Not verified: no real Discord gateway, so the per-user **DM** half of the fan-out is
still mocked-only, as it has always been in this sandbox. No real Jellyfin either, so
the signed-in visitor's own `/account` page was exercised through
`/admin/users/<id>/account`, which renders the same template through the same save path.

## Two ways a misbehaving external service looked like a portal bug (2026-09-05)

Both reported from the user's own `instance/logs/app.log`, on the same evening, shortly
after v1.8.6 went on. Neither was visible from the UI at all - the log was the only
place either showed up, which is a decent argument for the log page existing.

### The username that was posted as an email address (fixed 2026-09-05)

```
WARNING [notifications] Email to 1 recipient(s) failed: {'zellowz_': (553, b'5.1.3 The
recipient address <zellowz_> is not a valid RFC 5321 address...')}
WARNING [notifications] Email to 1 recipient(s) failed: {'saint boboniolo': (553, ...
```

Seerr fills a user's `email` field with their **username** when it imports a Jellyfin
account that has no email of its own. `fetch_seerr_users()` copied that verbatim into
`seerr_contacts`, `adopt_seerr_contact()` promoted it into `user_preferences` on the
person's first account-page visit, and delivery then handed a bare username to Gmail.
Once per notification, per affected user, indefinitely.

Worth noting for the record that **v1.8.6 made this more visible**: before it,
`deliver()` read the preferences row directly, so only a value that had been adopted or
typed was used. Fixing that to go through `contact_for()` (correctly - it was dropping
real notifications) also meant the Seerr-cached value became reachable. The underlying
bad data predates it either way.

Guarded at four layers, because each is reachable without the others: the source
(`fetch_seerr_users()` no longer caches a non-address), `save_contact()` (which now
validates for *every* user - the existing check lived in `push_seerr_contact()`, which
only ever runs for users with a Seerr link), `contact_for()` (a stored non-address reads
as no address, so nothing has to wait for a restart) and `send_email()` (which also
covers the admin recipient list - free text nobody was validating).

**The check is deliberately permissive**, and the near-miss is the interesting part. The
first draft required a dot in the domain, matching `integrations._EMAIL_RE`. That draft
would have *deleted* a working `admin@nas` or `root@localhost` during the startup
cleanup - perfectly deliverable on the kind of home LAN this portal runs on, where a
relay on the same machine is normal. Caught because three existing tests using dot-less
addresses went red. The rule now only has to catch what it exists to catch: bare
usernames, which have no `@` at all. `integrations._EMAIL_RE` stays strict and separate
because it answers a different question ("will Seerr accept this") where a refusal costs
nothing.

Already-stored values self-heal: `_clean_non_email_contacts()` runs on every startup,
blanks what isn't an address, logs what it cleared and by design becomes a no-op
afterwards. Verified against a database seeded with the exact reported values - cleared
on the next `init_db()`, a real address beside them untouched, second restart silent.

### A 502 that read like a crash (fixed 2026-09-05)

```
ERROR [scheduler] Scheduled task 'seerr_approvals' failed
Traceback (most recent call last):
  ...
requests.exceptions.HTTPError: 502 Server Error: Bad Gateway for url: https://...:5055/...
During handling of the above exception, another exception occurred:
  ...
RuntimeError: Could not read pending requests: 502 Server Error: Bad Gateway
```

Seerr, behind a Tailscale tunnel, answered 502 for a moment. The task did exactly the
right thing - refused to overwrite a real pending count with 0, and raised so the run
was recorded as failed - but `run_task()` logged it with `.exception()`, so a transient
hiccup at the other end produced a two-deep chained traceback. The user reported it as
an error they couldn't explain, having noticed nothing wrong as a user. They were right:
nothing was wrong, and the log said otherwise.

`scheduler.TaskUnavailable` now covers this. The run is **still recorded as failed** -
the work didn't happen and `/admin/tasks` must say so - and only the logging changes, to
one warning line carrying the reason. `run_task()` additionally walks the exception
chain for a `requests` error, so the tasks that simply let one propagate (the Jellyfin
and Seerr contact syncs) get the same treatment without each needing to know this
exists. **A genuine bug in a task still gets its full traceback**, which is the half
with a test on it, because it is the half that would quietly rot.

Verified by reproducing the exact reported call, with the same URL, and reading the
resulting log line.

## Expiring announcements, and two bugs found building them (v1.8.7, 2026-09-05)

### The window times that were an hour out (caught before shipping)

The admin list renders an announcement's window through the usual `.local-time` span,
and in this sandbox it looked perfect. It was wrong.

A `datetime-local` field submits `2099-01-01T00:00` - no offset - and that form is
parsed by JavaScript as **local** time, not UTC. So `local_time.js` was shifting every
window time by the viewer's own offset. Invisible here, because this sandbox's browser
and clock are both UTC, which is the whole reason it nearly shipped: the check that
found it was re-running the page in a Chromium context set to `Europe/Paris`, where
00:00 UTC has to render as 01:00 GMT+1 and was rendering as 00:00.

Fixed by appending an explicit `Z` to `data-utc`. Worth noting that the *maintenance*
list sidesteps this by not converting at all - it prints raw UTC text - so it was never
a model to copy, and any future timestamp sourced from a `datetime-local` field has the
same trap.

### The stray `</div>` (fixed 2026-09-05)

Found while building the settings filter, not by looking for it. The filter groups
fields by the `.form-panel` they sit in, and it kept finding seven of them out of
twenty-seven. Searching "timeout" - a setting that plainly exists - matched nothing.

`admin_settings.html` had one `</div>` too many, which closed the `<form>` element
early: from "Public page layout" downwards, every field was parsed as a child of
`<body>`.

It had presumably been there a long while and was completely invisible, because an
input's **form owner is fixed at parse time**. The fields still submitted, still saved,
and the page still looked right; only something reasoning about DOM *structure* could
see it.

The test for it is instructive. The first attempt used `html.parser` to track `<form>`
depth and check no input fell outside - and it **passed with the fault reintroduced**,
because `html.parser` tokenises rather than implementing HTML5 tree construction, so a
stray `</div>` doesn't affect its idea of form depth at all. What works is counting
`<div>` against `</div>` on the *rendered* page (Jinja conditionals make a
template-level count give false positives) across every admin page - all sixteen
balance at zero, so it's a real invariant rather than a number that happened to fit.

### The feature itself

Asked for as "an expiring system such as incidents and maintenance for announcements".
Two optional fields; blank means no bound, so an announcement with neither behaves
exactly as one did before - pinned by a test, because that is the property the whole
thing has to preserve on an existing install.

The design choice worth keeping is that **expiry is evaluated at read time**, not by a
scheduled job flipping a stored flag. Nothing can fall out of sync, a window that opened
or closed during downtime needs no catching up, and extending an expired announcement
brings it straight back rather than needing the admin to switch it on again - with a
flag, "expired" would also be indistinguishable from "an admin turned this off".

Sending a notification for an announcement that isn't currently showing is refused in
all three send paths: it would point people at something they can't see, in both
directions.

### The settings filter

`/admin/settings` is ~27 settings across three forms. The filter matches labels, hints,
checkbox text *and* field names, so `show_public_gpu` copied out of a log line finds its
setting without knowing what it's called in English.

The property that needed verifying in a real browser rather than reasoned about:
**hiding is visual only**, so saving while filtered saves the whole form. Confirmed by
ticking a checkbox, filtering it off screen, saving, and checking it held - because the
alternative failure mode silently resets every setting not currently visible.

### Showing the end date publicly (added 2026-09-05)

The last change before the stable release, asked for after the rest was confirmed
working: the public card showed only the posted date, so a visitor had no way to tell a
notice was temporary. Now shows "until ..." underneath, and only when an end is actually
set - "until (nothing)" is worse than no second line.

Same `Z` suffix as the admin list, for the same reason, and confirmed the same way: the
card was read in a browser set to Europe/Paris as well as UTC, where 00:00 UTC correctly
renders as 01:00 GMT+1.

### What was and wasn't verified (2026-09-05)

Driven in real Chromium against a live server: all four announcement window states
through the actual admin form (none / scheduled / expired / open), the public page
showing exactly the right two, the backwards-window refusal keeping what was typed and
still reading as "New announcement", the Clear button, and the timezone rendering in
both UTC and Europe/Paris. For the filter: every search term above, the empty state,
Escape restoring the page, and the save-while-filtered case. No console, page or request
errors on any of it.

For the panel-wide search, driven in real Chromium: the bubble present on pages far
from Settings, "/" and Ctrl+K opening it, a search run from `/admin/logs` for a setting
that lives on `/admin/settings`, arrow-key navigation, Enter navigating cross-page, and
the arriving page scrolling to the right control, focusing it and flashing it. Also at
380px wide, where the bubble collapses to an icon and the page has no horizontal
overflow.

Not verified: the Discord embed and kiosk filtering are covered by tests only, since
there is no real Discord gateway here and the kiosk view was not driven in a browser
this time.

## The requests that were never made (2026-09-06)

### What was reported

Adam's Seerr profile page threw a generic error for one specific user. Another agent
found the cause in Seerr's own SQLite database: two `media_request` rows of type `tv`
with **`mediaId` NULL** while their `season_request` children were still there - seasons
selected, parent request attached to no media at all. Seerr's frontend crashed rendering
that user's request list. Those two rows were deleted by hand in Seerr; what was left was
to find whether this portal had caused them.

The handoff pointed at the **"Send details to Seerr"** button on a user's account page.

### That button was innocent, and ruling it out mattered

`integrations.push_seerr_contact()` makes exactly four calls, a GET and a POST against
`/api/v1/user/{id}/settings/main` and the same pair against
`/api/v1/user/{id}/settings/notifications`. It never touches `/api/v1/request`, `/media`,
or anything that could create a request row. It is structurally incapable of the
reported symptom, and no amount of hardening it would have helped.

Worth recording because the obvious next move - "harden the thing that was reported" -
would have produced a plausible-looking commit against code that was already correct,
and left the actual path untouched. The feature that *does* create requests is the
search page's "Request this" button, which was not what was reported.

### What was actually wrong, from Seerr's own source

Read out of `seerr-team/seerr` (`server/entity/MediaRequest.ts`,
`server/routes/request.ts`, `server/index.ts`) rather than guessed at:

**1. The portal never sent `is4k`, which disabled Seerr's duplicate protection.** It is
optional in Seerr's API. `MediaRequest.request()` dedupes against the *incoming* value
in two places - `.where('request.is4k = :is4k', ...)` for the "already requested" check,
and `request.is4k === requestBody.is4k` when working out which seasons an earlier request
already covers - while the row it writes gets `false` from the column default. So the
portal sent `undefined` and Seerr stored `false`, and **every request the portal made was
invisible to the dedupe of the next one**. Asking for the same series twice produced two
overlapping request rows with duplicate `season_request` children instead of a 409. Adam's
two broken rows were both `tv`.

**2. Seerr's "no seasons available" answer is HTTP 202, and 202 is a success code.**
`NoSeasonsAvailableError` is mapped to `next({status: 202, ...})` and rendered by the
express error middleware as `{"message": "No seasons available to request"}`. Nothing is
created. `raise_for_status()` does not raise on 202, so the portal flashed *"Requested.
You'll be notified when it arrives."* for a request that did not exist and never would -
and `seerr_alerts.track_request_progress()` then had nothing to notify anyone about.

**3. Unticking every season sent `seasons: []`.** `request_via_seerr()` tested
`seasons is not None` rather than truthiness, so an empty selection was forwarded as a
request asking for nothing - which is case 2's 202, reported as success.

**4. The response was never looked at.** `request_via_seerr()` returned `r.json()` and
`media_search.request()` discarded it. Nothing confirmed Seerr had attached a media object
to the request it said it created.

**5. `search_request()` filtered instead of validating.** Seasons were built with
`[int(s) for s in ... if s.isdigit()]`, so a mangled submission became a *partial* one -
a series quietly requested with some of its seasons and nothing anywhere saying so.

### What can and cannot be claimed

`media_request.mediaId` is nullable in Seerr's schema (its `@ManyToOne(() => Media, ...)`
declares `onDelete: 'CASCADE'` but never `nullable: false`), so the orphan is representable
server-side. **It has not been proven that a payload from this portal wrote the NULL** -
that happens inside Seerr's persistence layer, which is not observable from here. What is
proven is that this portal removed every guard that would have stopped repeated and
malformed TV submissions, and reported Seerr's own failures as success. Say it that way
rather than claiming the root cause was found and eliminated.

The one thing the portal can now do about the orphan itself: a 201 describing a request
with no media attached is logged at ERROR with the request id and reported as a failure,
so the next one is findable the day it happens instead of weeks later when it breaks a
profile page.

### Three layers against a duplicate, because one is not enough

- `static/js/search_request_submit.js` disables the submit button. The only layer that can
  stop a double-click's second POST ever being sent - both are in flight before the server
  has written anything either could be checked against.
- `app._request_recently_submitted()`, a short per-session window keyed on
  `media_type:tmdb_id:seasons`. Covers a refresh or a back-and-resubmit minutes later,
  which the button cannot. A *different* season selection still goes through, and a failed
  submission is forgotten immediately so a Seerr that was down for one press doesn't lock
  a title out.
- `is4k`, which restores Seerr's own 409 - the only layer that reaches another device.

### Verified

Against a live `python app.py` (a throwaway copy of the tree, so the developer's own
`instance/portal.db` was never touched) with stand-in Jellyfin and Seerr servers built
from their documented shapes, the Seerr stub recording every POST body it received:

- A normal two-season request put `"is4k": false` on the wire, attributed to the linked
  Seerr user, and flashed success. **The wire payload was asserted, not a mocked call.**
- The identical submission again: refused, and Seerr received exactly one request. A
  different season selection for the same series still went through.
- Seerr answering 202 "No seasons available to request": reported as an error carrying
  Seerr's own words, where it previously said "Requested."
- Seerr answering 201 with `media: null`: reported as an error, and logged as
  `Seerr created request 77 ... it is an orphaned request row and should be deleted in
  Seerr`.
- No seasons ticked: refused with "Pick at least one season to request", and **zero**
  calls reached Seerr.
- Real Chromium: three rapid clicks on Request produced one POST. Isolated separately
  (cancelling navigation from a capture-phase listener so the page stayed put) the button
  went `disabled` with the label "Requesting…" after the first click, a forced second
  click produced no second submit event, and a simulated back/forward restore re-enabled
  it. No console or page errors.
- All six new tests were confirmed to fail with their fix reverted, one at a time.

**Not verified**: no real Seerr instance exists in this sandbox, so the 202 body shape,
the media-less 201, and the `is4k` dedupe behaviour come from reading `seerr-team/seerr`'s
source and OpenAPI spec, not from observing a running server. The `is4k` claim is the one
worth re-checking against the real thing - it is the fix most likely to change how Seerr
answers a repeat request (it should now be a 409 rather than a second row).

## The Jellyfin 12.0 authorization migration (2026-09-10)

### How it came up

Not from a bug report - the user mentioned Jellyfin had released 12.0 with "a complete
db rewrite" and asked for the API changes to be checked before they tested the pending
release. Worth recording as a workflow note: this was found by *reading release notes
for a dependency*, and it would otherwise have surfaced as "Jellyfin sign-in stopped
working" the day they upgraded.

The version number is genuinely 12.0, released 2026-09-08 - the project went from the
10.11.x line straight to 12.0 after seven release candidates, so "10.12" and "11" do
not exist as releases.

### What actually breaks

Jellyfin 12.0 disables **legacy authorization** by default, and ships a migration that
turns it off on existing installs as well - so upgrading an existing server is enough
to trigger this, no configuration change required. The mechanisms it stops reading are
listed in `jellyfin/jellyfin` PR #13306, which introduced the switch:

> The only method we'll allow is the `Authorization` header with `MediaBrowser` scheme
> and the `ApiKey` query parameter. The other headers (`X-Emby-Authorization`,
> `X-Emby-Token`, `X-MediaBrowser-Token`), query parameter (`api_key`) and
> authorization scheme (`Emby`) are all deprecated.

This portal authenticated every single Jellyfin call with `X-Emby-Token`. Seven call
sites across three modules, all of which would have answered 401:

- `jellyfin_auth.fetch_users` (`/Users`) and the sign-in token revocation
  (`/Sessions/Logout`)
- `integrations.fetch_jellyfin_status` (`/System/Info` + `/System/ActivityLog/Entries`),
  `search_jellyfin` (`/Items`), `fetch_jellyfin_sessions` (`/Sessions`),
  `fetch_jellyfin_running_tasks` (`/ScheduledTasks`)
- `version_checks._fetch_direct_version` (`/System/Info`)

`_auth_header()` already sent a correct-looking `Authorization: MediaBrowser Client=...`
header, which is why this was easy to miss on a skim - but it carried
Client/Device/DeviceId/Version and **no `Token=`**. The credential was only ever in the
legacy header. The one call that kept working is `/Users/AuthenticateByName`, because it
authenticates nobody and only needs the client identity fields.

### Why there is no fallback and no version sniffing

The tempting shape is "send both, let the server pick". Reading Jellyfin's own
`Jellyfin.Server.Implementations/Security/AuthorizationContext.cs` at v10.6.4, v10.7.7,
v10.8.13, v10.10.7, v10.11.11 and v12.0, the resolution order is the same in all of
them and `auth.TryGetValue("Token", out token)` - the `Authorization` header - is the
**first** branch. The legacy headers are only consulted when that came back empty, and
in 12.0 only when `EnableLegacyAuthorization` is true:

```
1. Token= inside `Authorization: MediaBrowser ...`   always
2. X-Emby-Token header                               legacy only
3. X-MediaBrowser-Token header                       legacy only
4. ApiKey query parameter                            always
5. api_key query parameter                           legacy only
```

So on every Jellyfin that has ever read `X-Emby-Token`, the header we moved to was
already winning. Sending both would have been pure cargo cult, and the legacy ones are
slated for removal outright in a later release. Note items 4 and 5: the two query
parameters differ only in case, and one of them still works.

### The call site that was missed on the first pass

Six of the seven were found by grepping `X-Emby-Token`. `version_checks.py` was found
only by re-running the grep across the whole tree afterwards - it builds its own header
inline (`header = "X-Emby-Token" if integration["kind"] == "jellyfin" else "X-Api-Key"`)
and lives in a module about *version* checking, not about Jellyfin.

That is the whole argument for `jellyfin_auth.auth_headers()` being the single builder,
and for the second convention test: **no module other than `jellyfin_auth.py` may
contain the string `MediaBrowser Client=`.** A hand-rolled correct header is invisible
to a grep for the *wrong* one. The first version of that test was a heuristic
("mentions a Jellyfin endpoint and doesn't mention `auth_headers`") and it silently
passed when the violation was introduced - it was rewritten as the exact string check
after the deliberate-failure step caught it being useless, which is precisely what that
step exists for.

### Verified

No Jellyfin exists in this sandbox, so a stand-in was built that reproduces
`AuthorizationContext.cs`'s token resolution with `EnableLegacyAuthorization = false`,
and it was made to prove itself first: a request carrying only `X-Emby-Token` - exactly
what the old code sent - gets **401**, and the `MediaBrowser` header gets 200.

Against that server, all six read paths and the full sign-in flow pass, and the server's
own log of what it received shows every authenticated call resolving its token from the
`Authorization` header with **no legacy header sent at all**. The sign-in flow
(`AuthenticateByName` with no token, then `Sessions/Logout` carrying the user's own
short-lived token) was exercised separately and revokes correctly.

All eight endpoints the portal uses were checked against the official
`jellyfin-openapi-stable.json`, which now reports `12.0.0`: all present, none
deprecated.

### Does it still work on older Jellyfin? (checked 2026-09-10)

The obvious follow-up question, and the fix would have been worth very little without an
answer: the user is not on 12.0 yet, so a change that only worked there would have
broken their portal today to protect it from a server they had not installed.

`AuthorizationContext.cs` was read at v10.0.0, v10.2.2, v10.3.7, v10.4.3, v10.5.5,
v10.6.4, v10.7.7, v10.8.13, v10.9.11, v10.10.7, v10.11.11 and v12.0. Three eras:

| Versions | `GetAuthorizationDictionary` reads |
|---|---|
| 10.0 - 10.10 | `X-Emby-Authorization` **first**, falling back to `Authorization` when empty |
| 10.11 | `Authorization` first; `X-Emby-Authorization` only when legacy is enabled (still the default there) |
| 12.0 | Same code, legacy off by default |

`MediaBrowser` is an accepted scheme name in all of them, and `Token=` inside that
header is read in all of them.

**The first row is the one that matters, and it turns a tidiness decision into a
correctness one.** On 10.0-10.10 the legacy header wins when present - so had
`X-Emby-Authorization` been left in place "as a harmless fallback", those versions would
have carried on parsing the legacy header and the new path would have been exercised
nowhere except 12.0. Dropping it is what makes every supported version take the same
code path.

Verified by driving the portal's real functions against a stand-in for each era - all
six read paths, the version check and the full sign-in flow, on all three - with a
counter-check that the pre-fix `X-Emby-Token`-only request is *accepted* by eras A and B
and **401s** on era C. Without that counter-check the stand-ins could have been passing
everything.

Endpoint availability for the older range comes from Jellyfin's own controller source at
10.8.13 and 10.10.7 (all eight routes present); no historical OpenAPI documents are
published, only `stable` and `unstable`. That is why `README.md` claims **10.8 - 12.0**
rather than 10.0: authorization is verified further back than the endpoints are.

**What this does not prove**: anything about a real Jellyfin 12.0 install. The stand-in
validates the header format and that every call site reaches it. The database rewrite,
the required post-upgrade library scan, and 12.0's `GetItems` behaviour change are all
things only the user's own server can confirm. `search_jellyfin()` already sends
`Recursive=true` alongside `IncludeItemTypes`, which is the condition that change is
scoped to, so it should be unaffected - but that is reasoning from release notes, not
an observation.

## The 1.9.1 security and performance audit (2026-09-24)

An audit of `main` at `62891f9` (v1.9.0 plus a docs commit) produced 18 security and
10 performance findings, each backed by a proof script against the Flask test client.
A subset was implemented on the `1.9.1-rc1` branch, one commit per finding. The rules
that came out of it are in `CLAUDE.md`; this is how the problems presented.

**Implemented:** SEC-01, 03, 04, 05, 06, 07, 09, 11, 12, 13, 15, 18 and PERF-01 to 10.
**Deliberately not touched:** SEC-02 (backup download step-up), SEC-08 (Jellyfin
sign-in throttling), SEC-10 (global login lockout), SEC-14 (CSP `unsafe-inline`),
SEC-16 (update signing), SEC-17 (Games Portal key scope), and incident retention.

### What a stolen admin cookie could do

Four findings combined badly. `/admin/2fa/enable` never checked whether 2FA was
already on, so a stolen session could enrol its own authenticator and pass every
step-up check from then on (SEC-01, proven: the stored secret was replaced).
`/admin/2fa/disable` accepted unlimited guesses: 50 wrong codes, counter still at 0
(SEC-03). A copied cookie survived logout *and* a password change, which is the
natural reaction to a suspected compromise (SEC-06, proven). And `/admin/login?next=`
redirected anywhere, including `//evil.example`, which sets up phishing for both the
password and a live TOTP code, replayable within its window (SEC-05).

Fixes: refuse re-enrolment while enabled; share `_login_state` on disable; an
`admin_session_epoch` that rotates on password change and 2FA enable/disable;
`_safe_next_url()` on both admin login paths. A TOTP replay guard (each 30s time step
accepted once) was also built, then removed before the release candidate at the
user's request: it meant a step-up straight after logging in needed the *next* code,
and codes working for their whole window was the preferred behaviour. Two details were only found while building the epoch. Clearing the
session at login would have dropped `login_next` before the TOTP step read it. And a
database restore would have brought back the backup's own epoch: that signs out the
admin doing the restore, and an older backup revives cookies revoked since. The
restore therefore carries the live epoch forward.

### Public data that shouldn't have been public

`/api/status` serialised whole `services` rows: every internal `check_url`
(`http://192.168.1.50:8096/health`) and raw `run_target` VM names for services that
never opted in, while the HTML page showed neither (SEC-04). The trim is exactly those
two keys, because external dashboards read the endpoint. Anonymous report text reached
the admin's Discord webhook with mentions live (SEC-09). And authenticated pages had
no `Cache-Control`, so the back button could show them after logout (SEC-15).

### Unauthenticated 500s from a digit that isn't one

`"²".isdigit()` is True and `int("²")` raises, and a 23-digit number passes
`isdigit()` and then overflows SQLite. (The same pattern in the search request's
season/profile/tag fields and the service form's `depends_on` was a 500 for a
signed-in visitor or the admin; those were converted in a follow-up commit.) `?seen=%C2%B2` and `?offset=<23 digits>` were
both unauthenticated 500s, each writing a multi-KB traceback into a log with no size
cap (SEC-11). A settings value of "²" (which the save handler's own `isdigit()` let
through) broke the public page for everyone. `db.parse_int()` replaced the pattern.
The log got a 20 MB daily cap, dropping rather than rotating early so the date-named
backups stay intact. The `/api/incidents/more` change went in its own commit, given
that endpoint's history (see "four pagination bugs in sequence").

### Smaller ones

A Jellyfin username went into an inline `onsubmit` (SEC-12): `O'Brien` rendered as
`O&#39;Brien`, which the browser decodes back to a quote before running it as
JavaScript. It's now a convention test. A passwordless database, from a fresh volume
or a restore, let whoever reached `/admin/login` first set the password (SEC-13).
First-run setup is now local-only, and a restore without `admin_password_hash` is
refused. One trap there: behind a Cloudflare tunnel on the same host, every visitor
arrives from 127.0.0.1, so a forwarding header without `BEHIND_PROXY` has to mean
"refuse". The visitor search limit lived in the session cookie, and replaying an older
cookie reset it: 160 searches against a limit of 40 (SEC-07). It is now server-side
with a concurrency cap.

### Performance

Measured before and after in the sandbox: `/` issued 37 SQL statements with 3
services and 61 with 15; it now issues 33 for both (PERF-07). A health-check body is no
longer downloaded (PERF-09). Integration statuses are fetched in parallel (PERF-04):
three 1s endpoints took about 3s of the cycle and now take about 1s. Search asks
Jellyfin and Seerr at once (PERF-03). The account pages' Seerr lookup used to be 31
calls for 30 linked users, inside the request; now it is none for anyone the hourly
mirror knows and at most 2 otherwise (PERF-02). On Windows, the three PowerShell
queries moved off the CPU sampler's thread onto 60s and 12-minute cadences (PERF-01),
and throughput rates are computed once per loop tick rather than by every caller
(PERF-08).

### Verification record — sandbox, 2026-09-24

- Full suite after every commit (1213 at the start, 1350 at the end), all passing.
- Every new test that guards a fix was also run against the code before it, and failed
  there.
- A live `python app.py` run of the auth and public-endpoint fixes (27 checks), and a
  Chromium sweep of all 38 parameterless GET pages: no 5xx, no JavaScript errors.
- The SEC-12 confirm dialog was driven in real Chromium against a stand-in Seerr
  recording every request: the same dialog text, with the quote intact; Cancel posts
  nothing; OK writes through.
- **Not verified:** PERF-01 and PERF-08 on real Windows (mocked `subprocess` only), and
  PERF-02 and the SEC-07 cap against a real Seerr or Jellyfin. The requests bump (SEC-18)
  raises the minimum Python to 3.10.
- Released as the `v1.9.1-rc.1` pre-release, then promoted to `v1.9.1` the same day on
  the user's "stable enough". No results from the Windows host were reported back
  during the session, so the Windows items above are still unconfirmed on real
  hardware. The checklist handed over for it: VMs, CPU temperature and per-disk
  temperatures and I/O present within ~15s of start; `powershell.exe` launching about
  twice a minute; the clear-caches button bringing disk data back within ~10s; steady
  rates while refreshing during a transfer.
- The rc's archive was run through `updater._archive_members()` before upload (183
  files accepted, version read as `1.9.1-rc.1`), and `updater.fetch_releases()` saw it
  as the newest on the unstable channel while stable stayed on 1.9.0.

## The display-device API (2026-10-06)

### What was asked, and the decisions that were not obvious

Status-ESP, a sibling firmware for a 240x240 ESP8266 display (~35 KB of free RAM, plain
HTTP only), had to show the kind of thing the kiosk shows: overall status and the services
that are down, open incidents and maintenance, server resources, active announcements. The
portal side is `GET /api/device/summary`. Rules are in `CLAUDE.md` -> *Display device API*;
what follows is why the choices went the way they did.

- **A new endpoint, not a diet `/api/status`.** `/api/status` is a published contract for
  external dashboards (a test pins its key set) and runs to tens of KB. Shrinking it would
  break them; extending it would not fit the device.
- **A key, and a key of its own.** The existing `/api/notify/*` mechanism (`X-Api-Key`,
  `compare_digest`, a settings row) was reused rather than inventing a scheme, but with a
  second secret: the notification key can make the portal post to Discord and send email, the
  display key can only read, and the device stores its key in flash and sends it in clear
  over the LAN. The key is header-only; a key in a URL ends up in logs.
- **Resources ignore the `show_public_*` switches.** This is the opposite of the kiosk rule
  and it was the one place a rule could have been applied by reflex. The kiosk is
  unauthenticated, so it must show nothing a visitor couldn't; this is keyed, so the key is the
  authorisation. What has to hold is that the numbers are unreachable without it, which is
  tested with every switch off.
- **Size is bounded by construction, not by hope.** Caps are on list lengths and on string
  *bytes*, and the worst-case test uses quotes and backslashes (each doubles in JSON), emoji
  (four bytes) and control characters. First estimate by arithmetic put the adversarial worst
  case at ~4.7 KB, over the 4 KB hard cap, so the caps were tightened until it measured 3.5 KB;
  a typical answer is 1.2-2 KB.
- **Open incidents are queried as open incidents.** The first thought, `list_incidents(limit)`
  then filter, would drop an old still-open incident behind newer resolved ones, which is the
  one a status display most needs. `list_incidents(open_only=True)` exists for that.
- **A switch on with no key is a 404, and the page generates a key on first enable.** An
  endpoint answering 401 to everyone still tells a stranger the feature exists.

### Verification record - sandbox, 2026-10-06

- Full suite 1350 passing before, 1428 after (78 new, mostly `tests/test_device_api.py`), plus
  the two new convention tests (GET-only and gate-first; `STATUS_RANK` in the `slow` check). The
  gate-first check was proven able to fail by swapping the statements and watching it go red.
- **Live, against the real waitress server** (`serve_waitress.py`, run from a throwaway copy of
  the tree so it had its own `instance/`; the real `instance/portal.db` was never opened):
  first-run setup, the real CSRF hook (enable without a token is a 400, with one a 302), key
  generation, then curl as the device would call it. No key, wrong key and a key in the query
  string were all 401; the full answer (6 services, 2 open incidents, 1 active and 1 upcoming
  window, an announcement, resources) was 1355 bytes with `Content-Length` and `no-store`;
  `?sections=` narrowed it; unknown-only sections was a 400; POST was a 405; a hand-written
  `HTTP/1.1` request with `Connection: close` and an ESP-style User-Agent worked; 30 sequential
  requests took 0.33 s. A scheduled announcement did not appear. Regenerating killed the old key
  at once, disabling gave a 404 and kept the key, re-enabling reconnected with it, and the
  notification key and the display key each got a 401 from the other's endpoint. The public
  `/resources` page was a 404 while the keyed endpoint returned resources.
- **Chromium**: `/admin/device` in light and dark at 320-1024 px with no horizontal overflow,
  the regenerate confirm dialog's text, the admin search finding the page and its controls, zero
  console errors, page errors or failed requests.
- **Seen live and worth knowing**: the throwaway portal's own health checker opened an
  auto-incident for the seeded default service before the test data replaced it, and the answer
  carried it correctly - an open incident the test had not created itself.
- **Not verified**: anything on a real device (how Status-ESP parses this in 35 KB of RAM is that
  repository's to check); the disk `name` on real Windows (a label wins over `D:\`; only Linux
  was exercised); behaviour through a reverse proxy or tunnel (the page says use the LAN address
  and port); the ~560 bytes of response headers, including a ~250-byte CSP line, against the ESP's
  header parser.

### Confirmed end to end (2026-10-06)

The owner tested v1.10.0-rc.1 end to end on the production portal with a real SmallTV-Ultra
running Status-ESP 0.4.0-rc.1 (key from System -> Display device, portal LAN address on the
device) and declared it stable; released as v1.10.0.

### 1.11.0: what the display asked for next (2026-10-07)

Status-ESP's Resources screen cut off what did not fit (CPU, RAM and four disks; the owner has six
disks, and a GPU), so 1.11.0 gave the device API three opt-in parameters, each leaving the default
answer byte-for-byte what 1.10.0 sent: `services=all` (every service, with `ms`, the last check's
latency, for the healthy and slow ones), `resources=all` (up to 8 disks, up to 4 GPUs with a load
severity added to the GPU snapshot) and `jellyfin=1` (transcodes and the names of the running
scheduled tasks, at the top level of the answer). The last one started inside the resources section
and moved to the header in rc.4: a display shows it above everything, so a device with only the
services switched on must get it too. The adversarial worst case with all three measures about
7.7 KB against an 8 KB ceiling (`test_the_largest_possible_answer_fits_its_ceiling`).

Verified in the sandbox: the full suite, and a real server with a faked `pynvml` (two GPUs, one
cut name) and a faked Jellyfin cache, queried with and without each parameter. Verified on the real
device: Status-ESP 0.4.0-rc.5 boots, keeps its link to a portal that does not know the new
parameters (it ignores them) and reads the old answer. **Not verified: the new data on a real
screen**, because the owner's portal was still on 1.11.0-rc.1 when the rc.4 fields were written, so
no real GPU, latency or Jellyfin activity ever reached the device. The owner declared 1.11.0 stable
on 2026-10-07.

## 1.11.1: admin and display-device polish (2026-10-08)

A batch the owner asked for in one go, worked on one branch (`1.11.1`), one commit per item.
Pairs with Status-ESP 1.1.0 (the VM screen and the hourly forecast), which is why the device API
gained a section in a patch-numbered release: the owner's call, since it edits an API that
already existed rather than adding a feature of its own.

### The confirmation panel that closed itself

Typing a 2FA code to start, stop or restart a VM, the "Start VM ... - type START below" panel
vanished mid-code. Cause: `main.js` reloads the page every `PORTAL_RESOURCE_REFRESH_SECONDS` and
the panel is opened by a script, so a fresh page starts with it closed and the field empty. Nothing
about the panel itself was wrong, which is why it passed every route test. Reproduced in a real
Chromium against a scratch server with a 4 s refresh (the old script: panel closed and typed text
gone within one period), then fixed by making the reload wait while a `data-holds-refresh` element
is visible or a text field is focused; the new script keeps the panel and the half-typed text across
more than two refresh periods, the countdown shows "paused", and the reload resumes after Cancel.

### Groups you had to retype

`services.group_name` was a free-text box, and the public page groups services by exact string
comparison, so "Media" and "media" (or one stray trailing space) made two headings and the owner had
to remember the exact spelling every time. The form now offers the existing groups in a list with a
"New group..." entry, in the service form and the wizard from one partial; and the server maps a typed
name onto an existing group's spelling ignoring case, so the old box (no-JS, or a pasted name) cannot
recreate the problem. Driven in a real Chromium against a scratch server: choosing a group fills the
field, "New group..." shows a focused required box (an empty one blocks the submit instead of saving
the service ungrouped), a new group appears in the list afterwards, "NETWORK" joins "Network", the edit
form pre-selects the service's own group, and with JavaScript off only the text box shows.

### The word typed on top of the 2FA code

Every step-up panel asked for a word (START, STOP, RESTART, SHUTDOWN, UPDATE, REPLACE) as well as the
six-digit code, and the owner had to be quick: type the word, then the code, inside the code's thirty
seconds - and the panel itself used to vanish on the page's auto-refresh (above). The word was never
sent to the server; `_require_totp()` is the only check, so removing it loses nothing the server
enforced. All five panels (VM control, host, app/bot restart, update, database restore) now open with
the 2FA field focused and enable Confirm at six digits; with 2FA off, Confirm is enabled immediately.
Driven in a real Chromium against two scratch servers, 2FA on and off: VM start with a wrong code is
refused by the server ("Incorrect or missing 2FA code"), with a right code it reaches the action (which
is Windows-only, so on this Linux sandbox it answers "only available on Windows" - the safe stop). The
host, system and restore panels were opened and cancelled but never submitted; the update panel is not
rendered in a git checkout, so it is covered by a route test only. **Not exercised for real: a host
restart, an app restart, an update or a restore actually going through.**

### The device API learns about VMs

Status-ESP 1.1.0 gets a VM screen, so `GET /api/device/summary?sections=vms` returns the Hyper-V VMs
the portal already lists on `/vms` (name, state, uptime) from the same background cache. It is the
first *section* (not modifier) added the opt-in way: an absent `sections=` still means the original
five, and only a request that names `vms` gets it, so firmware 1.0.0 is never handed a bigger body.
The adversarial worst case with every section, all three modifiers and `vms` measures 8.9 KB, so the
ceiling for that request is 9 KB (`MAX_BYTES_ALL_WITH_VMS`), and the firmware's body cap follows it.
The owner asked for this to ship in a *patch* number (1.11.1) because it edits an API that already
existed rather than adding one; the CLAUDE.md policy would have said 1.12.0, and that call was
theirs. Checked here against a real server: the default answer has no `vms`, `sections=vms` returns
the two VMs of a faked cache in 329 bytes, a wrong or missing key is a 401, a typo is a 400 that lists
`vms`. **Not seen: real Hyper-V data** - this sandbox is Linux, so the VM list comes from a fake.

### How 1.11.1 shipped, and what was and was not verified

Published as `v1.11.1-rc.1` the day it was written, installed and tried by the owner, and promoted to
`v1.11.1` the same day with **no change to the code** (PR #28 merged with a merge commit, a `VERSION` bump on
`main`, the branch deleted). Status-ESP 1.1.0 followed it, stable, on its own branch and its own CI.

Verified here: the full suite (1,472 tests); the auto-refresh, the group picker and the five confirmation panels
in a real Chromium against scratch servers with 2FA on and off; the device API on a real server (default answer
unchanged, `sections=vms`, 401/400/405) plus a trace of every SQL statement of a full call (15, none a write) to
answer "is it read-only". **Never exercised**: Hyper-V data from a real Windows host; a host restart, an app
restart, an update or a database restore actually going through the new panels (the host, system and restore
panels were opened and cancelled, never submitted - `control_host()` stays mocked-only by rule); the update panel
in a browser (it is not rendered in a git checkout, so it has a route test only).

The Stop hook's script (`.claude/check_conventions.sh`) was found with an uncommitted edit of the owner's that
contains a typo (`"$py" -"$output"` for `"$py" - "$output"`). It was reported twice and deliberately left alone: it
is their working-tree change, not part of any release.

## 1.12.0: detail=full for the Jelly Portal plugin (2026-10-13)

A second kind of consumer for the display-device endpoint: the Jelly Portal Jellyfin plugin (its own
repository), which shows the portal's status to Jellyfin users from a server, not a 240x240 screen. The
compact answer is wrong for it in three ways: strings cut to 24-80 bytes, lists of 3-6 items, and the
services of an incident or window as one 32-byte string in which a service name containing a comma is
ambiguous and a long one is simply cut. `?detail=full` is the answer to that, built the way every earlier
extension was: opt-in, with the default untouched.

What it does: the site name and the services, incidents, maintenance and announcements sections are
shaped with a second set of limits (`device_api.FULL`; the numbers are in CLAUDE.md's "Display device
API"), the header gains `"detail":"full"` right after `overall` so a caller can tell a portal that honoured
the parameter from an older one that ignored it, and incidents and windows gain `service_names` (a JSON
array of exact names) while windows also gain `description`. `resources`, `vms` and `jellyfin` are not
shaped by it - the plugin must never ask for them, since they describe the machine. The caps travel as a
`NamedTuple` (`device_api.Limits`, `COMPACT` built from the original constants) so the shaping functions
gained one argument instead of a dozen, and the compact path calls `text()` with the very values it always
did. The name arrays come from the `services` lists `db.py` already attaches to every incident and window
with its grouped queries: no new statement (the test compares the shape of every statement of a full
request with the default's), and a name in an array is cut like `services.items[].name`, so the two compare
equal.

**The golden test came first.** `tests/test_device_api_golden.py` was committed before any code changed:
it holds the compact answer for a deliberately hostile set of rows (long and non-ASCII names, quotes,
every list past its cap, every modifier), generated from the unmodified 1.11.1 `device_api.py`, so the one
requirement that matters - no byte changes for a request that does not opt in - had something to be
measured against from the start. It stayed green throughout and was never regenerated. A second test pins
the same thing through the route on a seeded database for 44 combinations of base query and `detail` value
(`bogus`, `ful`, `fullx`, empty, `1`, `true`, ...).

Size: this consumer is a server, so the ceilings are in tens of kilobytes - but they are ceilings, asserted
against the adversarial worst case like every other. The plugin's exact request, with 110 services, 12
incidents and 25 windows (each covering more services than a name array holds) and every string made of
quotes and backslashes, measures **112,785 bytes** (`MAX_BYTES_FULL_SECTIONS` = 112 KB); the largest answer
the endpoint can give (every section, every modifier, `vms` and `detail=full`) measures **115,576**
(`MAX_BYTES_FULL` = 116 KB). That is bigger than the first estimate of "tens of KB": the maintenance list
alone is 62 KB of it (20 windows x title, string, 400-byte description and a 16-name array), incidents 26,
services 17, announcements 7. A realistic answer (30 services, 3 incidents, 5 windows, 3 announcements) is
about 4 KB. The caps are the ones proposed for the plugin and were kept; if the worst case is ever judged
too large, windows are the lever.

Verified here: the full suite (1,589 tests; the 1.11.1 record says 1,472), the convention tests, `ruff` (nothing new).
Mutation checks - each temporarily breaking the code and watching a test go red, then restoring: every
`FULL_*` cap by one (also with the literal contract test deselected, so the behaviour tests are shown to
catch it on their own), a compact limit by one (golden and the compact-limits test), `parse_detail`
accepting everything / a prefix / only lower case / no trimming, the marker always present or after
`jellyfin`, the new keys leaking into the compact answer, name arrays built by splitting the joined string
or cut at 32 bytes or with the cap off by one or keeping empty names, `incident_limit` ignoring the mode,
the ignore rule dropped in full mode only, all announcements instead of active ones, an extra SQL
statement in the full path, `detail=full` widening `resources`, a lookup placed above the key check, a cap
raised past a ceiling (the ceiling tests fail), a ceiling shrunk or not a multiple of 4 KB. All 31 went red.
A real server was run from a launcher outside the repository against scratch databases: the realistic
scenario (12 services in 3 groups, a muted one, an in-progress window really applied by
`process_maintenance_windows()`, a window in two hours covering a comma-named service, one in three days, a
scheduled announcement that must not appear) answered the plugin's query as expected; the same database,
backed up with SQLite's own API, served by the real 1.11.1 code (`git archive 39566d9`) returned **the same
bytes** as the new code for the query without `detail` and with `detail=bogus`, `detail=` and `detail=ful`
(apart from `now`; a request with no parameters differs only by the live resource readings) - which is also
what an older portal answers to the plugin's own query. Wrong key and no key are the JSON 401 (also with
the key only in the query string), a disabled API is a 404, a POST is a 405, a typo in `sections` is a 400,
and the live worst case measured 112,785 bytes, the same number the test asserts. The Display device page
was opened in a real Chromium at 320, 390, 768 and 1280 px with no horizontal overflow.

**Not verified**: the consumer. The plugin lives in another repository and has never parsed these bytes; the
samples handed to its author (a realistic answer, what an older portal returns, the worst case) were
produced here from a scratch database. The Status-ESP firmware was not re-run on the device against this
build: its answer is pinned byte for byte by the golden test and was compared against the real 1.11.1 code
on a live server, but no display was pointed at it. No real Jellyfin, no Windows host and no real Hyper-V
data were involved; everything above ran on a Linux sandbox with stand-in data. The admin page was checked
for layout, not read by a human, and one console 404 seen during the four-width Chromium run did not
reproduce in a single re-run (no failing URL was captured, so it is unexplained). Prepared as
`1.12.0-rc.1` for the owner to tag; nothing was tagged or released from the sandbox.

### What happened next: the plugin read the real portal, and 1.12.0 went stable (2026-10-14)

The owner then asked for the RC to be cut: `v1.12.0-rc.1` was tagged on `725e87a` and published as a
pre-release with its zip, and he installed it on his own portal through the updater (unstable channel). The Jelly
Portal plugin (`0.1.0-rc.1`, its own repository) was pointed at that real portal, which closes the "not verified:
the consumer" item above for the plugin's own request: its "Test connection" button answered "success, 9
services", the summary was `ok` with the services in the portal's own order, and the bubble matched the portal's
public page in the four layouts (Modern and Legacy, desktop and phone). The key reached no response body the page
received. The real answer also carried what the scratch databases had not shown together: `ms` on the measured
services and none on one that was not, a service that was `slow` at that moment (the plugin treats `slow` as
fine, by design, while the portal's headline said "responding slowly"), and **two services the owner had excluded
from the overall status absent from the list** (one of them down at the time, so the plugin said everything was
fine while the portal's page showed it red). That absence is the documented `ignore_in_overall_status` rule and not
a defect, but it is worth knowing: a consumer of this endpoint cannot show a muted service, because it never
receives it.

The owner reported the portal stable and asked for `v1.12.0`. Nothing was changed in the code between the RC and
the stable tag but `VERSION`: the merge of PR #29 was a plain merge commit of `725e87a` onto an unmoved `main`,
checked as an empty diff against the RC tag apart from `VERSION` and this note. The full suite and the
convention tests were run again on that tree before it was tagged. **Still not verified**: the Status-ESP firmware
against this build (the default answer is pinned byte for byte and was compared with real 1.11.1 code, but no
display was pointed at it), anything on Windows or Hyper-V from the sandbox, and the one unexplained console 404
noted above.

## 1.12.2: the NVRM kernel-pool leak (2026-11-06)

### `nvmlInit()`/`nvmlShutdown()` on every GPU poll leaked kernel memory

**What was observed on the production host** (Windows, GTX 1660 SUPER, driver 621.01,
Python 3.14, nvidia-ml-py): the nonpaged pool tag `NVRM` (NVIDIA resource manager) grew
linearly at ~2.6 MB/h for 2+ days and never came back. A kernel pool ETW trace attributed
100% of the net NVRM growth to the portal process (`python serve_waitress.py`, port 5000):
every ~9-10 s an identical set of about 6.7 KB of NVRM allocations that were never freed.
FanControl and other GPU pollers were balanced (everything freed).

**Cause:** `monitoring._get_gpu_snapshot()` called `pynvml.nvmlInit()` and
`nvmlShutdown()` on every call. The background refresh runs it every
`PORTAL_RESOURCE_REFRESH_SECONDS` (10 s), and request paths can reach it through
`get_resource_snapshot()`. On this driver each init/shutdown cycle leaks ~7 KB of NVRM,
reclaimed only when the process exits.

**Repro** (one long-lived process, 300 iterations of the portal's exact calls: GetCount,
GetHandleByIndex, GetName, GetUtilizationRates, GetMemoryInfo, GetTemperature):
init/shutdown per iteration gave NVRM +2.1 MB while the process was alive, back to
baseline after exit; init once and query 300 times gave +0.0 MB. An earlier "ruled out"
test missed it because it measured *after* its process had exited.

**Fix:** NVML is initialised once, lazily, under a lock, and never shut down per call. An
NVML error drops the "initialised" flag (best-effort `nvmlShutdown`) so the next call
re-inits instead of returning `[]` forever. `clear_caches()` deliberately leaves it alone.
Tests mock `pynvml` via `sys.modules` and assert exactly one init and zero shutdowns over
many calls, recovery after an error, and `[]` without pynvml; the new tests were run
against the old code and fail there.

**Verification record:** the fix was **NOT verified on real Windows/NVIDIA hardware**.
It was written and unit-tested in a sandbox with no NVIDIA driver, against a mocked
`pynvml`. The numbers above come from the owner's host and the pre-fix code. To confirm:
run 1.12.2-rc.1 for a few hours and watch the `NVRM` tag (poolmon) stay flat.

**Verified on the real host, 2026-11-06** (the production machine above, running
1.12.2-rc.1): restarting the portal on the patched build dropped `NVRM` from ~170 MB to
52.5 MB, and it stayed flat at 52.5 MB for 6+ minutes, where before the fix it had risen
about 0.1 MB every 2 minutes. The GPU card on the resources page still shows, so the
long-lived NVML session reads correctly. Promoted to stable as `v1.12.2` the same day.
Still unexercised for real: the error-recovery path (an NVML error dropping the session
and the next poll re-initialising), which only the mocked tests cover.

### The 2-second localhost (2026-11-06)

The Games Portal service always showed ~2000 ms and "slow" on the status page while
everything else checked on the same host answered in milliseconds. Nothing was wrong in
Status Portal: Games Portal listened on IPv4 only, and on Windows a request to
`localhost` tries `::1` first and waits about 2 seconds before falling back to IPv4, so
the portal was measuring a real delay. Found by a separate session working only in the
Games Portal repo; fixed there in Games Portal `v1.3.1-rc.1` (its PR #11, which makes
it listen on IPv6 too). No Status Portal change. The rule this left is in `CLAUDE.md`
next to the health-check reachability bullet: any other IPv4-only service on a
`localhost` check URL will show the same 2 s, and `127.0.0.1` sidesteps it.

## Release history notes

### `v1.1.0` shipped as a full release despite unverified pieces (2026-07-23)

The second tagged release went out as a **full release, not an `-rc`**, by the user's
explicit call — despite the Windows-only monitoring pieces (CPU/disk temp, per-disk
I/O, VM detection), the Jellyfin `/Sessions` and `/ScheduledTasks` parsing, and the
Discord guild whitelist's `guild.leave()` call all still being unverified against the
real thing at release time.

That was a deliberate, informed tradeoff by the user, not an oversight. The general
lesson: don't read "it's a full release" as "everything in it was confirmed end to
end" — check the per-feature verification notes instead.

### Cosmetic wart, deliberately left

Backup folder names are UTC (`20260810-171829-...`) while the console and app log show
local time, so on a UTC+2 machine the same update reads as 19:18 in the log and 17:18
in the folder name. Consistent with everything else in this app storing UTC, and the
CLI's `list-backups`/`rollback` never require reading the timestamp by eye — but it
does look like a mismatch if you're picking a backup by hand.

## Admin password form throttled, 2FA-gated, with a host-level reset (2026-11)

The change-password form compared the current password with no counter, so a stolen
session cookie allowed unlimited online guessing (the same gap `/admin/2fa/disable` had).
It now shares the login lockout counter and, when 2FA is on, requires a current code via
`_require_totp()` (the user explicitly agreed to extend that helper to it). Since the
password had no recovery path, `instance/RESET_PASSWORD` was added next to `RESET_2FA`.
The minimum length stays at 6.

## SMTP certificate check, report-form timing, email subject (2026-11)

`starttls()` and `SMTP_SSL` ran without a context, so Python skipped certificate and
host-name verification; both now use a default context, with `PORTAL_SMTP_VERIFY_TLS=false`
as an explicit opt-out. `/report` treated a missing `report_form_rendered_at` as "rendered
long ago", so a cookie-less POST passed the minimum-fill-time check; it is now refused and
the value is cleared after an accepted report. A multi-line email subject raised
`ValueError` out of `notify()`; line breaks become spaces.

## Headers, uploads sandbox, /api/status allow-list (2026-11)

The CSP lacked `base-uri`, `form-action` and `object-src`, and there was no
`Permissions-Policy` or COOP; all are added. An uploaded SVG logo opened directly would run
script on the portal origin, so `/static/uploads/` is served with `CSP: sandbox`.
`/api/status` published every `services` column except two; it now uses an allow-list equal
to the keys published before, so new columns stay private until chosen.

## Contact validation and error leaks (2026-11)

`/account` stored any email or Discord ID as typed (a probe saved `abc; drop`) while
`save_contact()` validated; both now share `contact_errors()`. Bazarr's error text held the
API key (it travels in the URL), and the Seerr push messages showed the internal host;
both now use `describe_request_error()`.

## Sessions, logout and backup download (2026-11)

The admin idle expiry and `/admin/logout` called `session.clear()` and so also ended a
Jellyfin visitor sign-in in the same browser; they now drop only the admin keys.
`/logout` and `/admin/logout` were GET links, so a prefetch could sign someone out; they
are POST buttons. `awaiting_totp` had no date, leaving a password-verified session
replayable for the code step indefinitely; it now expires after 5 minutes. The database
backup download needed only a session although the file holds the TOTP seed and API keys;
it is a POST behind `_require_totp()`, like the restore.

## Visitor sign-in concurrency and listen address (2026-11)

`/login` called Jellyfin with no cap, and the lockout counter only moves after a reply,
so about a dozen simultaneous slow sign-ins could hold every waitress thread; it now
shares the search's bounded-semaphore pattern. The server bound `0.0.0.0` unconditionally
and `python app.py` ignored `PORTAL_PORT`; both now read `config.HOST` and `config.PORT`.

## Small cleanups (2026-11)

Two tests shared one name, so only the second ran; compose defaulted the search rate
limit to 20 while `config.py` says 40. Connections now use `synchronous=NORMAL` (safe
under WAL, one fsync fewer per commit), each check's state and history row share a
transaction, and check timing uses `time.perf_counter()`.

## Admin on a phone (2026-11)

At 390px the admin menu took about 1,070px before every page title and the Services table
broke words mid-letter ("operat/ional"). The menu now collapses to a one-line summary
under 720px, secondary Services columns are hidden there, and the Reports status select
submits through a script (`requestSubmit()`) instead of an inline `onchange`.

## Public home quick wins (2026-11)

With a service down, the banner only said "One or more services are down" and the
culprit could be the ninth card, about 1,800px down on a phone. The banner now lists
the affected services, each linked to its card; "Report a problem" moved to the topbar;
the kiosk link moved to its admin setting; and the footer version can be hidden.

## Fonts and the browser-cache page (2026-11)

The three font families came from Google, which sent every visitor's IP there and made
the page wait on a third-party host when the internet was down. They are now `woff2`
files in `static/fonts/` and the two CSP exceptions are gone. The "Clear this browser's
cache" page was removed (it only reached the browser that clicked it); the server-side
button, which changes every asset URL, remains.

## Hash-locked dependencies (2026-11)

`requirements.txt` was a hand-kept list of exact versions, with nothing pinning what
those pulled in. It is now generated by `pip-compile --generate-hashes` from
`requirements.in`, and dev and Discord have their own locked files because pip requires
hashes for every requirement once one has them. The lock is universal (`uv pip compile --universal`): a lock made by plain `pip-compile`
on one Linux Python left out `colorama` for Windows and the backports older Pythons need,
which makes pip refuse the install (and the self-update) there.

## Settings split in three forms (2026-11)

`/admin/settings` was one ~35-field form with a single Save button far down the page, and
every save rewrote every setting, unticking the boxes it did not contain. It is now three
forms (Public page, Monitoring, Security) with separate handlers that write only their own
keys. `/admin/settings/general` stays at its address and keeps the public-page keys.

## Security page (2026-11)

The password and session timeout sat in Settings, 2FA had its own menu entry, the two API keys
were on Channels and Display device, and nothing could sign out other sessions on demand (the
epoch rotated only as a side effect of a password or 2FA change). `/admin/security` gathers them,
adds the sign-out button and a checks panel; every old route still works.

## Admin menu and overview (2026-11)

The "System" group held seven unrelated pages, "About" hid the update and database-restore
controls, and `/admin` just redirected to Services. The menu is regrouped (Status, Public content,
Connections, Notifications, System), "About" is "Updates & backups", and `/admin` shows an
overview of failing services, open incidents, unread reports, pending approvals, updates, failed
tasks, a stale health-check cycle, unreachable integrations and failed notifications. No route moved.

## Admin confirmations (2026-11)

Nine admin forms used an inline `onsubmit="return confirm(...)"`, each needing an allow-list entry
in the inline-handler test. They now use the `data-confirm` pattern from the account page, shared in
`static/js/confirm.js`. Deleting a service warns that its maintenance windows go with it.

## One public shell (2026-11)

`/search`, `/report`, `/account`, sign-in and the error pages used to extend `base.html`
and each drew its own topbar, so clicking the Search tab landed on a page with no tabs
and no footer. They now extend `public_base.html`, and the nav data comes from a
context processor instead of every route.

## Four public tabs (2026-11)

The public nav had seven tabs (Status, resources, VMs, Jellyfin activity, media, info,
Search), wrapping to three lines on a phone, and the main page repeated five of them as
"More" cards. It is now Status, Server, Media and Info; the old addresses redirect to
their section of `/server`, and search sits at the head of Media for signed-in visitors.

## Silent refresh of public pages (2026-11)

Every open public tab reloaded itself each minute, losing its scroll position and whatever
"Load more" had unfolded, and the header counted down ("next refresh in 57s") instead of saying
how fresh the data was. The pages now re-fetch their live region as a fragment with an ETag
(a 304 when nothing changed), show "Updated 12 s ago", and warn when the last health-check cycle
is more than three intervals old.

## Account page in sections (2026-11)

`/account` was one scroll with no navigation, two lists of five near-identical checkboxes
for notifications, and a free-text contact box that signed-in visitors no longer needed.
It is now Reports, Requests, Notifications and Preferences with anchor links; notifications
are a table (one row per event, Email and Discord columns, a dash where a channel does not
exist). Signed-in visitors lose the free-text contact box on `/account` and `/report`;
anonymous reports keep it. The Requests section was a placeholder until the visitor's Seerr
requests were listed.

## "Your requests" on the account page (2026-11)

The Requests section now lists the visitor's Seerr requests and their state, from the
`media_refresh` cache. The refresh keeps the last 100 requests (the public section still shows
20) and records Seerr's Jellyfin link for each requester; only that link attributes a request to
a visitor. Checked on a throwaway server: the visitor sees their own request and not another's.

## Cacheable public pages (2026-11)

`base.html` rendered the CSRF token on every page, and rendering it creates a session: every
anonymous reader of the status page, bots and uptime probes included, got a `Set-Cookie`, and
no cache could keep the page. The token now renders only for an existing session or a page with
a POST form, and an anonymous public page is sent `public, max-age=15`. Checked on a throwaway
server: `/` anonymous has no `Set-Cookie` and is `public`; with the admin's cookie it is
`private, no-cache`; `/admin/login` and `/report` are `no-store` and still carry the token.

## Daily uptime aggregates (2026-11)

`status_history` reached 161 MB for 15 services: one row per check, 90 days kept, and the
uptime query walked the whole index. Each check now also adds to a `status_daily` row (one per
service per UTC day, kept a year), filled once from the existing history on the first start.
The uptime figures read it, so new installs keep only 14 days of per-check rows; an existing
install that never saved the setting keeps its 90 days. A test compares the new figures with
the old per-check query. Checked on a throwaway server with 50 days of history: the backfill
gave 51 days and 200 checks, the setting was pinned to 90, and the page showed 74.6 % where the
old query gave 75.0 % - the gap is the partial 31st day the old rolling window included.

## Uptime strip on the public cards (2026-11)

The card's only history was a 4 px bar coloured by the current status, with the 30-day
figure in a tooltip nobody could read on a phone. It is now the figure as text plus 90 bars,
one per UTC day, from `status_daily`. Checked on a throwaway server at 390 px: gaps render
grey, a maintenance-only day takes the maintenance colour, and the bars stay distinct.
Not checked in a real browser: the touch drag and arrow-key reading (unit tests cover the
markup only).

## Health check moved out of `app.py` (2026-11)

`app.py` was over 6 000 lines, with the background health check in the middle of the routes.
The loop, the checks, the status merges, the incident lifecycle, the integration-status cache
and the TLS task moved unchanged to `health.py`, which never imports `app`; `_notify_async()`
became `notifications.notify_async()` so the loop could use it. No behaviour change: the
whole suite passes with the tests now patching `health`, `/admin/tasks` keeps its order, and a
throwaway server checked an HTTP and a TCP service, opened incidents for the unreachable ones
and recorded the end of the cycle. One visible difference: the loop's log lines now carry
`[health]` instead of `[app]`.

## Routes split out of `app.py` (2026-11)

After the health check left, `app.py` still held every route in about 5 500 lines. The
views moved, unchanged and one domain per commit, into `routes/` (public, account, search,
API, and five admin modules), each registering on the same `app` object; `app.py` keeps the
hooks, session helpers, shared constants and task registrations, and is down to about 2 100
lines. No route address or endpoint name changed: the URL map, the request hooks and the
task order were compared before and after and are identical. Running `python app.py`
directly needed one guard - the file aliases itself as `app` before importing `routes/`,
or the routes would land on a second copy of the Flask object. Checked on a throwaway
server started through `app.py`'s own `__main__`: first-run setup, every admin page and a
settings save answered as before.

## 2.0.0-rc.1 on a real Windows install (2026-11-11)

v2.0.0-rc.1 was installed on the owner's real Windows portal through the in-app updater,
from 1.12.2 on the unstable channel. The updater verified the archive (243 files, by size
and SHA-256), backed up 184 files, reinstalled the dependencies from the hash-locked
`requirements.txt`, and confirmed the restart on the new version; waitress was serving, the
Discord bot reconnected and a Jellyfin sign-in worked. The owner then went through the
public pages, the admin (login with 2FA, the split Settings, the Security page,
confirmations, the phone layout), the mail, Discord and ntfy test notifications, the account
page with "My requests" against a real Seerr, resources and Hyper-V VMs, a TCP check, and
the scheduled backup and TLS certificate tasks through "Run now". All of it worked. Two
findings came out of it: "My requests" listed every request (now the 10 most recent, the
rest folded), and the log gave no sign that the health-check loop had started (now one INFO
line at start).

Not exercised yet: that update was done by the 1.12.2 updater, so the removal of retired
files (`updater.RETIRED_FILES`) first runs for real on the update from rc.1 to the next
version.

## 2.0.0-rc.2 on the same install, then 2.0.0 (2026-11-11)

The owner updated the same Windows portal from rc.1 to rc.2 through the in-app updater.
This was the first real run of the retired-file removal: the log said `Removed 6 file(s)
the new release no longer ships.` (249 files backed up, 243 replaced), the portal restarted
on rc.2 in about four seconds, and the new `health-check loop started, interval 15 s` line
appeared. The owner reported the rest working and declared it stable; 2.0.0 is rc.2 with
only `VERSION` and this note changed.

One thing the rc.1 log showed, not fixed in 2.0.0: an ERROR with a full traceback,
`health check failed for service 'SMB'` / `sqlite3.IntegrityError: FOREIGN KEY constraint
failed` on the `status_history` insert in `db.record_check_result()`. It reads as a service
deleted while its check was in flight (the owner had been trying TCP checks, whose timeout
on a closed port is 5 s, which widens that window); this was not confirmed with the owner.
The transaction rolled back, nothing was written, and the loop carried on. The foreign key
was already enforced in 1.12.2, so the race is older than this release.

## Security and performance audit (2026-11-28, 2.0.1)

A read-only audit of 2.0.0 ranked findings as #S (security) and #P (performance); the
fixes below each landed as their own commit.

- **The restore route's pre-auth upload limit (#S3).** `_allow_large_upload_for_restore`
  raised the body limit to 128 MB for every POST to `/admin/about/restore-db`, signed in
  or not, and `_check_csrf` then parsed the whole multipart body (spooled to a temp file)
  before answering 400. Shown on a scratch copy: an anonymous 20 MB POST was read in full
  and refused with 400 after ~120 ms, while every other admin route answered 413 at once.
  The limit is now raised only for a signed-in admin, after the session hooks.
- **Unlinked Seerr requests ran as the admin (#S1).** A visitor with no Seerr link got
  their request sent without `userId` - "unattributed" - which Seerr treats as a request
  from the API key's owner, i.e. its admin: auto-approved, no quota. Any signed-in
  Jellyfin user who had never used Seerr could start downloads nobody approved. Such a
  request is now refused with a message saying how to get linked. Read from the code and
  Seerr's request handling; not reproduced against a real Seerr.
- **Anyone could lock the admin out (#S2).** The admin login lockout, the visitor
  sign-in lockout and the report-form limit were single process-wide counters. Five wrong
  passwords from a stranger (after one GET for a CSRF token) locked the admin's login for
  five minutes, repeatable forever - and because `_require_totp()` shared that counter,
  also every 2FA step-up (restart, update, backup) of an admin already signed in. Ten
  anonymous reports an hour silenced the report form for everybody. The counters were
  also unlocked, so a burst of parallel guesses could all pass the "locked?" check before
  any was counted. `throttle.py` now gives each client its own budget with a larger
  global backstop, and code guesses have their own step-up budget that only someone with
  the password or a session can reach. Per client only means per visitor with
  `PORTAL_BEHIND_PROXY=true` behind a tunnel; otherwise it behaves like the old counter.
- **2FA enrolment needed no password (#S4).** With 2FA off, a stolen admin cookie could
  enrol the thief's authenticator at `/admin/2fa/enable`; enabling rotates the session
  epoch and keeps only the caller's session, so the real admin was signed out and their
  password no longer got them back in. The form now asks for the current password.
  (With 2FA off, a cookie alone still reaches the step-up actions - `_require_totp()`
  lets them through by design; the Security page's "turn on 2FA" finding is the answer
  to that, not a password prompt on every action.)
- **Password floor and HSTS (#S9, #S11).** New admin passwords need 12 characters
  (was 6); an existing one keeps working. `Strict-Transport-Security` is now sent when
  `PORTAL_FORCE_HTTPS_COOKIES=true`, and only then.
- **Uptime strips rendered on every request (#P1).** At 27 services the 90-day strips
  were 2 430 `<span>`s rendered by Jinja on every page load and every silent refresh,
  each carrying its label twice (`title` and `data-label`): ~77% of the server time
  (16 ms of the page's, 3.7 ms without them) and ~88% of the HTML (323 KB). The bars
  are now built once per 60 s cache refresh and the duplicate attribute is gone:
  6.8 ms and 233 KB (11 KB gzipped) on the same seeded scratch database. Not checked in
  a real browser: the touch/keyboard readout now reads `title` instead of `data-label`.
- **A 28 MB index nothing read (#P2).** `idx_status_history_service_checked` backed the
  per-service uptime count until the daily aggregates took over; since then nothing read
  it, but every health check still updated it. On a seeded scratch database (14 days, 27
  services) it was 28 MB against a 15 MB table. It is now dropped at start-up, followed by
  one VACUUM: that database went from 59 MB to 28 MB, in 0.23 s here (expect seconds on a
  large file on a spinning disk). The start-up top-up of `status_daily` had been relying
  on it - its `substr()` filter can't use the date index - so it gained a plain
  `checked_at` bound and now reads by date instead of scanning.
- **Disk usage read inside the request (#P3).** `get_resource_snapshot()` called
  `psutil.disk_partitions()` and `disk_usage()` for every volume on every call, which
  includes the Server tab, the kiosk, the device API and the main page whenever the
  high-load badge is on. On Windows a spun-down disk or a mapped drive that went away
  can hold that for seconds. The loop now refreshes disks on its own thread each tick
  and requests read the result; a refresh that is stuck leaves callers on the last
  reading instead of waiting with it. Unit-tested with a deliberately slow fake; not
  checked against a real sleeping or disconnected drive.
- **Alerts sent from the check worker (#P4).** The incident, TLS and low-disk alerts
  called `notifications.notify()` on the health-check worker itself, so a slow webhook
  or SMTP relay (three channels in a row, 5-10 s timeouts each) held a check slot when
  many services fail together, which is when alerts come in bursts. They now use
  `notify_async()`, as maintenance already did. The tests for those paths patched
  `notify`; they now capture `notify_async` directly - one of them,
  `test_maintenance_events_fire_notifications`, had only been passing because the
  notification thread happened to finish before the assertion.
- **Static files paid for the database (#P4, second half).** Every CSS/JS/logo request
  went through `_open_scoped_db` (a SQLite connection) and, for a signed-in browser, the
  session-timeout hooks' settings reads. They skip static requests now.
- **waitress stripped the proxy headers (found while verifying #S2).** Driving the real
  server under waitress with `PORTAL_BEHIND_PROXY=true`, a stranger's five wrong
  passwords from one `X-Forwarded-For` address locked out a sign-in from another. In
  process (Flask's test client) the throttle keyed on the forwarded address correctly;
  under waitress it never saw it. waitress 3.x clears X-Forwarded-For/-Proto/-Host/-Port/
  -By and Forwarded unless a `trusted_proxy` is configured, so ProxyFix had nothing to
  read: `PORTAL_BEHIND_PROXY` had never worked under `serve_waitress.py`, every visitor
  behind a tunnel was 127.0.0.1, the Security page's "proxy headers arrived" finding
  could not fire, and first-run setup's local-only rule could be passed through a proxy
  that sends only X-Forwarded-For (a Cloudflare tunnel also sends `CF-Connecting-IP`,
  which waitress keeps, so it was still refused there). `serve_waitress.py` now starts
  waitress with `clear_untrusted_proxy_headers=False`; ProxyFix stays the only thing
  that trusts the headers, and only with `PORTAL_BEHIND_PROXY=true`.
- **The CPU sample that never got published (found while verifying #P1).** Measuring
  the real server right after a start, every request to a page that takes a resource
  snapshot (the main page with the high-load badge on, the Server tab, the kiosk) took
  ~212 ms, for as long as requests kept coming - 36 of 36 slow over 8 s, median 223 ms,
  reproduced on the untouched 2.0.0 code. The 0.2 s blocking fallback moved
  `_CPU_CACHE["sampled_at"]` each time, so the loop's next window was always shorter than
  the second it needs before it publishes, the cache stayed empty and the next request
  fell back again. With a loop running, the fallback now publishes its own reading: 793
  requests in the same 8 s, none slow, median 10 ms. After a restart this hit anyone with
  a kiosk or a few open tabs; with sparse traffic it cleared itself.
- **Inline scripts out of the CSP (rc.2, SEC-14 from the 1.9.1 audit).** `script-src`
  allowed `'unsafe-inline'` for four small inline scripts (the pre-paint theme switch,
  two `PORTAL_REFRESH_SECONDS` globals, `PORTAL_SIGNED_IN`) and three `onclick=
  "this.select()"` on the API-key fields. They became `theme_boot.js`, `data-*` attributes
  on the consuming script's tag, and `select_on_click.js`; `script-src` is now `'self'`.
  Checked in Chromium (Playwright) on every public page, all 32 admin GET pages, the
  visitor sign-in, `/account` and `/search`: no console error, no CSP violation, and each
  moved behaviour still works - the saved theme applies before paint, the toggle switches
  and syncs to the account only for a signed-in visitor, the public fragment polls (and
  not on an opted-out page), `/admin/resources` reloads on its interval, the key fields
  select on click. The same run finally exercised the uptime strip readout from #P1
  (keyboard and pointer both show the day from `title`). Proved the check can fail: an
  injected `<img onerror=...>` was blocked and reported as a `script-src-attr` violation.
- **The deleted-service traceback (rc.2, left over from 2.0.0).** The `FOREIGN KEY
  constraint failed` ERROR from the rc.1 Windows log is now recognised: when
  `record_check_result()` raises `IntegrityError` and the service no longer exists,
  `_check_and_record_service()` logs `service '...' was deleted during its check; result
  discarded` at INFO. Reproduced in a test by deleting the service inside a mocked check;
  any other `IntegrityError` still logs as an error.
- **Test runs creating files in `instance/` (rc.2).** Checking the repository after a run
  found an empty `instance/portal.db` and an `instance/secret_key`. The key was old
  behaviour (importing `config` writes one when `PORTAL_SECRET_KEY` is unset); the empty
  database came from #P4: alert threads from tests that don't stub notifications ran
  `notify()` after `isolated_db` had restored `db.DB_PATH` to the real default, and a
  settings read created the file. `conftest.py` now sets a key and a throwaway default
  path before importing anything; two full runs left no `instance/` behind.

## 2.0.1-rc.2 on the real install, then 2.0.1 (2026-11-28)

The owner skipped rc.1 and installed rc.2 on the real portal, then went through a test list
covering the update itself (the database compaction on the first start), the proxy
settings, the public page (uptime strip hover and tap readout, the silent refresh, the
theme), the admin pages with password and 2FA, a 2FA step-up, the test notification and a
Seerr request, and reported that everything works. 2.0.1 is rc.2 with only `VERSION` and
this note changed. Which of the optional checks (the per-client lockout from a phone on
mobile data, an unlinked Seerr user, an incident round trip) were run was not reported.


## 2.1.0 notifications and Markdown (2026-12-04)

### One alert per service when the whole server went down

Every auto-incident sent its own alert from the check worker that noticed it, so a
crash of the host (the owner's BSOD on SERV-1 was the real-world case) produced one
email, one Discord post and one ntfy push *per service*, all within the same few
seconds - a dozen of each for one event. The maintenance path had already been grouped
per window for the same reason ("One notification per service instead of one per
window"); incidents had not. They are now queued during the cycle
(`health._queue_incident_alert()`) and sent at the end of it
(`_flush_incident_alerts()`): at most one "down" and one "recovered" alert per cycle,
listing every service, with how long each recovery was down for. Verified with unit
tests and on the scratch server only; not yet against real channels.

### Retries that only covered half the check

Reported as a feeling ("the retry after some time doesn't work properly"), and two real
gaps were behind it:

- **A service's retry settings only applied to its web check.** The linked integration
  (the Jellyfin/*Arr API status) was fetched once per cycle with no retry. One timed-out
  API call - Jellyfin busy with a library scan is enough - opened an auto-incident and
  sent an alert via `_handle_integration_incident_lifecycle()`, or took the service
  straight to `down` through `api_health_mode = "down"`, while the web check beside it
  was retrying exactly as configured. `_fetch_integration_entry()` now retries an
  unreachable answer with the linked service's own `retry_count` /
  `retry_interval_seconds`.
- **The per-user notification queue gave up after about eight minutes.** A failed row
  was retried on every run of the 2-minute task and abandoned after 5 attempts, so any
  SMTP or Discord outage longer than that silently lost what was queued during it. Now
  each failure waits longer (`db.NOTIFICATION_RETRY_MINUTES`: 2, 4, 8, 15, 30, 60, 60)
  for up to 8 attempts, about three hours in all.

Not changed, and worth knowing: a service's retries all happen inside one cycle,
seconds apart. A restart that takes longer than `retry_count × retry_interval_seconds`
still opens an incident; that window is what the two fields are for.

### What 2.1.0-rc.1 was verified against (2026-12-04)

Here, in the Linux sandbox: the full test suite; the real server on a scratch database
driven in Chromium (public page with Markdown and alerts in both themes, the editor's
three previews, the notifications preview page, no console errors); real emails built
by `build_email()` rendered in Chromium in light and dark colour schemes. **Not**
verified: how those emails look in real Gmail/Outlook (no SMTP here), a real Discord
post or `/status` message (no gateway; the mobile two-column layout in particular is an
assumption about Discord's client), and a real ntfy push (the `Priority`/`Tags`/`Click`
headers follow ntfy's documentation).

### 2.1.0-rc.1 on the real install, then 2.1.0 (2026-12-04)

The owner installed rc.1 on the real Windows server and went through the test list:
the email previews page, a test notification read in Gmail on phone and PC, `/status`
on the Discord mobile app (including the two-column services layout, the part trusted
least beforehand), and an announcement with `> [!WARNING]` previewed and sent by email
and Discord. Everything worked first time, and rc.1 was promoted to 2.1.0 the same day.
Still unexercised for real: the alert grouping during an actual multi-service outage,
and the notification-queue backoff during a real SMTP/Discord outage.

## Maintenance that still opened an incident (2026-12-10, 2.1.1)

Reported by the owner as "one specific service opens an incident during its scheduled
maintenance, the others don't": Bazarr. On 2026-12-09 a window covered Bazarr, Bazarr
went down for the work at 06:32 UTC, and the public page showed "Bazarr is unreachable"
(investigating 06:32, resolved 06:35) right inside the window.

The incident text gave it away: "Automatic status check for 'Bazarr' could not reach
it" is `_handle_integration_incident_lifecycle()`'s message, not the web check's. A
maintenance window sets the service to `status='maintenance'` with
`manual_override=1`, and `_check_and_record_service()` skips any service under
`manual_override`, so the web check behaved. `_refresh_integration_cache()` only
checked the startup grace period before calling the integration lifecycle, never
maintenance, so a linked integration with its own `auto_incident` ticked opened the
incident anyway. Bazarr was the only service whose integration had that box ticked,
which is why it looked like a Bazarr-specific bug.

Fixed by holding back the integration's *open* side while the linked service is under
`manual_override`. The resolve side still runs: an incident already open when the
window starts has to resolve when the integration answers again, or it would never
see that edge and stay open for good. Both cases have a test against a genuinely
closed port and a real maintenance window; the first one fails on 2.1.0.

Found while looking: two maintenance windows that overlap on the same service leave
it stuck in `maintenance` with `manual_override=1` after both end. The second window
snapshots the first one's `maintenance` state as its `pre_status`, and restores it
last. Reproduced in the sandbox (2026-12-10).

2.1.1-rc.1 shipped the targeted integration fix. The owner skipped testing it and
asked for the real fix in rc.2, because both bugs had the same root: a window
*wrote* its state into the service (`status='maintenance'`, `manual_override=1`) and
put a snapshot back afterwards. Everything else then had to know that
`manual_override` sometimes meant "a window", and every snapshot had to be right. One
was wrong as soon as two windows overlapped.

**2.1.1-rc.2: maintenance derived at read time.** Decided with the owner (2026-12-10):
visitors see "Maintenance" only, and the admin sees the real status too; no incident
and no down alert from any source while a window covers the service, with the
incident opening on the next cycle if the service is still down after the window;
`manual_override` back to meaning only "set by hand", with existing installs cleaned
up once; a service is in maintenance while *any* window covers it.

- `db.list_services()`/`get_service()` overlay `status='maintenance'` for any service
  a window in progress covers (`applied=1 AND ended=0`, the same test as the window's
  own "In progress" badge), keeping the stored value as `checked_status`. Every
  external output (`/api/status`, the device API, badges, Discord) is unchanged by
  construction. `/api/status` keeps `manual_override: 1` during a window for
  compatibility.
- `process_maintenance_windows()` only sets the window's flags. Overlap stops being a
  case at all.
- Checks keep running during a window, single attempt, real result in the service
  row, `'maintenance'` in the history row, so uptime is unchanged. Visible side
  effect: before, no check ran during a window, so a day entirely inside one showed
  "no data" on the uptime strip. It now shows "planned maintenance".
- One guard, `health._holds_back_incidents()`, for the open side of both lifecycles.
  It replaces rc.1's `manual_override` test in `_refresh_integration_cache()`.
- A trap found while designing it: the loop's `previous_status` must come from
  `checked_status`. With the overlay it would read `'maintenance'`, and the resolve
  side (`previous_status == "down"`) could never fire during a window. Now checked in
  `tests/test_conventions.py`, along with "no SQL writes maintenance into a service".
- `_migrate_maintenance_off_services()` gives back, once, the rows the old mechanism
  left in `('maintenance', 1)`: those under a window still in progress, and those the
  overlap bug left stuck. It follows snapshots back through overlapping windows to
  the real state, and leaves a maintenance the admin forced by hand alone.

**Verified in the sandbox (2026-12-10), Linux, no real Bazarr:**
- Full suite (1921) and `test_conventions.py`. The new upgrade tests fail with the
  migration switched off.
- Databases produced by the **real 2.1.0 code** (a worktree of `main`), then opened by
  this branch. Two overlapping windows that both ended: stuck at `('maintenance', 1)`
  under 2.1.0, `('operational', 0)` after the upgrade. Two still in progress: real
  state restored underneath, still displayed as maintenance.
- The real `serve_waitress.py` on such a 2.1.0 database, 5 s cycle, with ntfy pointed
  at a local sink to capture the alerts actually sent. Bazarr (stuck) came back as
  operational. Sonarr was really down (closed port, `auto_incident`, retries 2) with
  a linked integration (closed port, `auto_incident`) and window W1 applied by 2.1.0.
  W2 was added through the admin form, overlapping W1. W1 was ended through the admin
  form, then W2. Throughout: `/api/status` said `maintenance` (with
  `manual_override: 1`), the admin list said "maintenance (checks: down)", the service
  form was prefilled with `down`, 13 history rows were recorded as `maintenance`, and
  there was no incident and no down alert. Alerts sent: "Maintenance started: Sonarr"
  (W2), "Maintenance ended: Sonarr" (W1, with Sonarr still under W2),
  "Maintenance ended: Sonarr" (W2), then on the next cycle "Sonarr is down" with
  exactly one incident, "Sonarr is unreachable". No ERROR in the server log.
- Not verified: a real Bazarr, the Windows install, the updater path to rc.2.

**2.1.1-rc.3: the cleanup survives a rollback.** rc.2's cleanup ran once, behind a
marker setting. The updater's rollback restores code, never `instance/`, so updating,
rolling back to 2.1.0, letting a window *start* there and updating again left the
service at `('maintenance', 1)` with its checks off: 2.1.0 had written into it again,
and the marker skipped the cleanup. Caught in review before anyone hit it. The cleanup
now keys on the snapshots (only 2.1.0 writes `pre_status`): it runs every start, acts
on windows that still carry one, then clears them. Verified with the real 2.1.0 code
on one database, 2.1.0 window → branch → 2.1.0 window → branch: the stored status came
back both times and no snapshot was left. Full suite: 1922.

**2.1.1 stable (2026-12-10).** The owner installed rc.3 on the real Windows install
through the updater (so the update path itself is confirmed) but could not take a
production service down to exercise the window scenarios there, and released it on the
strength of the sandbox runs above. So: the downtime behaviour (no incident during a
window, one after it, overlaps) is verified only in the sandbox, on the real server
code against real 2.1.0 databases - never against a real Bazarr. Left as it was, by
default, since the owner didn't pick: "Maintenance ended" is still sent per window, so
with overlapping windows it goes out when the first one ends while the service is still
covered by the other. The PR was merged locally with `git merge --no-ff` and pushed,
because the REST merge refuses a draft and the ready-for-review endpoint returned 404
from this session.

## 2.2.0 maintenance release (2026-12-19)

Machine-targeted windows, editing and extending a running window, progress updates,
one-click "Maintenance now", recurring schedules, and the "May be disrupted" note on
dependents (portal, `/api/status`, device API `impact=1` / `detail=full`).

- **Built by sub-agents, reviewed and merged by the orchestrating session**, one commit
  per item. The first `impact=1` design put `"imp":1` on each listed service; with 40
  services all impacted, Status-ESP's compact answer measured 9,233 bytes against its
  9,216-byte `MAX_BODY`. It became one section-level index list (`"imp":[...]`, worst case
  9,031). Rule kept in `docs/claude/device-api.md`: measure the adversarial worst case of
  every new compact field before the firmware codes against it.
- **Verified here (Linux, 2026-12-19):** full suite (2113) and conventions; the real
  `serve_waitress` on a throwaway database with Chromium (Playwright): public page (machine
  label, *Extended* badge and original end, progress update, the *May be disrupted* pill in
  its own colour), `/kiosk` (same pill), the admin list (+30m extend), the new/edit forms
  (*Include its VMs* only for the host, *(via machine)* tags, +1h duration button) and the
  recurring form rendered. No JS error on any of them.
- **Not verified:** real Hyper-V VM detection (mock only); the recurring task firing on its
  own schedule over days and across a DST change; Skip/Edit/Delete of a schedule clicked in
  a browser; the dark theme of the new pill by eye.
- **Owner's verification (2026-12-19):** 2.2.0-rc.1 on the real install, Status-ESP
  1.3.0-rc.1 on the SmallTV and Jelly Portal 0.2.0-rc.1 on the real Jellyfin all tested
  end to end by the owner and declared stable the same day; promoted to 2.2.0 / 1.3.0 /
  0.2.0.
