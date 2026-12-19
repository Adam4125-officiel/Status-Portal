## Conventions that matter (don't relitigate these)

- **`db.py` has no ORM, no migration framework.** Schema changes to a table that
  isn't brand-new need a `_ensure_column()` call at the end of `init_db()` — a real
  user database (`instance/portal.db`) has existed since mid-project, and
  `CREATE TABLE IF NOT EXISTS` is a silent no-op on a table that already exists, so a
  forgotten `_ensure_column()` call means every write touching the new column throws
  `sqlite3.OperationalError: no such column` in production. Brand-new tables are fine
  with plain `CREATE TABLE IF NOT EXISTS`.
- **Never call slow/external I/O directly inside a Flask request handler.** Standard
  pattern: a background thread polls and writes to a module-level cache dict
  (`health._integration_status_cache`-style); request handlers only ever *read* the
  cache. The one sanctioned exception is an explicit one-shot admin action the user
  knows will be slow (the "Check now" button, `perform_update()`) — never something
  that fires automatically or on every page load. This rule exists because it already
  bit the project once, costing ~10s on every single page load
  (`docs/HISTORY.md` → "The synchronous integration check").
- **Config split**: secrets and things that behave like static deployment config
  (webhook URLs, bot tokens, check intervals) are env vars via `config.py` — nothing
  else should read `os.environ` directly, and changing them needs a restart. Routine
  admin-tunable toggles (site name, visibility checkboxes, command names) are DB
  `settings` rows, editable live from the browser, no restart needed. When adding a
  new setting, decide which bucket it belongs in based on that distinction, not
  convenience. **A new `PORTAL_*` env var means three files, not one**: `config.py`
  (read it), `.env.example` (document it), and `docker-compose.yml`'s `environment:`
  block — compose only auto-loads `.env` for substitution *into that file*, it does
  not inject it into the container, so anything missing from that list is silently
  ignored under Docker no matter how correctly the user set it.
- **Optional heavy dependencies are never imported at module level.** `nvidia-ml-py`
  (GPU stats) and `discord.py` (bot) both follow this: lazy-imported only inside the
  function that needs them, wrapped so a missing package degrades to "feature
  disabled, log why" rather than crashing the whole app on import. Neither is in
  `requirements.in` — `discord.py` is pinned separately in `requirements-discord.in`/`.txt`
  (added 2026-08-29, so the version is still reproducible for anyone who *does* want
  the bot without making it part of the base install); `nvidia-ml-py` has no such file
  yet since nothing else has needed a reproducible pin for it. If you add another
  optional integration, follow the same shape — a sibling `requirements-<name>.txt`
  if reproducibility matters, never a bare mention in a docstring.
- **This app is meant to survive its own restart cleanly.** State that needs to
  persist across a process restart (maintenance-window progress, the Discord bot's
  tracked live-message id) lives in SQLite, never only in memory.
- **Status values aren't just `operational`/`degraded`/`maintenance`/`down`.**
  `slow` is a purely cosmetic fifth tier (an otherwise-healthy response slower than a
  service's configured `slow_threshold_ms`) — it never opens/resolves an auto-incident
  on its own, and ranks between `maintenance` and `operational` in every
  overall-status precedence list. Any place one of the four original statuses is
  enumerated (badge colors, CSS class maps, Discord icon/label/presence-text tables,
  `compute_overall_status()` / `discord_bot._overall_status()`) needs a `slow` entry
  too — grep for `"degraded"` across the codebase before assuming you've found every
  status-aware spot.
- **A health-check response is "reachable" based on getting a response at all, not a
  2xx.** Only a 5xx (or a connection failure/timeout, which stays `down`) counts
  against a service — a 401/403 login prompt or a 404 still means the server answered.
  **502 is a carve-out within that 5xx bucket**: `_check_status_for_response()`
  classifies it as `down`, not `degraded`, because it means whatever's in front of the
  service couldn't reach it at all. Both decisions have real bug reports behind them
  (`docs/HISTORY.md` → "Basic-auth services misread as degraded", "502 split out").
  **Since only the status code matters, the check never reads the body**:
  `_run_single_check()` requests with `stream=True` and closes the response once the
  headers are in. So `elapsed_ms`, and the `slow_threshold_ms` comparison, measure
  time to the response headers, not to the last byte (before 1.9.1 it was the full
  download). A server that sends headers and then stalls its body is "reachable",
  consistent with the rule above.
- **The listen address is `config.HOST` (`PORTAL_HOST`, default `0.0.0.0`), the port
  `config.PORT`, in both `serve_waitress.py` and `python app.py`.** Never hard-code
  either. Set `127.0.0.1` when a tunnel on the same machine is the only way in; under
  docker leave `0.0.0.0` or the published port stops working.
- **A service stuck at ~2000 ms on a `localhost` check URL is almost always IPv4-only,
  not slow.** On Windows, `localhost` resolves to `::1` first, and a service listening
  only on `0.0.0.0` makes the connection wait ~2 s before falling back to `127.0.0.1`.
  The portal's measurement is correct - the delay is real - so don't "fix" it in the
  check code. The fix is in the service (listen on IPv6 too) or the check URL
  (`127.0.0.1` instead of `localhost`). Ask which before touching `_run_single_check()`
  (`docs/HISTORY.md` -> "The 2-second localhost").
- **The health check lives in `health.py`, and `health.py` never imports `app`.**
  Checks, status merges, the incident lifecycle, the integration-status cache, the
  low-disk alert and the TLS task are there; `app.py` reads `health.*` and calls
  `health.start_background_checker()`. A helper both need goes in a module both
  import (as `notifications.notify_async()` did), not in `app.py`. Tests patch these
  names on `health`, not on `app` - patching `app` no longer reaches the loop. The TLS
  task is registered by `health.register_tasks()`, called from `app.py` after
  `prune_status_history`, because `/admin/tasks` lists tasks in registration order.
- **Routes live in `routes/`, one module per domain; `app.py` keeps the shared
  plumbing.** `routes/public.py` (status page, sub-pages, kiosk, `/report`),
  `account.py` (visitor sign-in and account), `search.py`, `api.py` (`/api/*`, badges,
  feed), and `admin_home.py`, `admin_content.py`, `admin_integrations.py`,
  `admin_settings.py`, `admin_system.py`, `admin_users.py`. Each registers on the one
  Flask object with plain `@app.route` (no blueprint), so endpoint names are bare
  function names and `url_for("admin_logs")` keeps working - never add a blueprint
  prefix, it would rename every endpoint. `app.py` imports these modules at its end,
  so a route module may `from app import` any helper. Hooks, context processors,
  session and CSRF helpers, `login_required`, shared constants and every
  `scheduler.register()` stay in `app.py` (`/admin/tasks` lists tasks in registration
  order). A name the tests replace on `app` (`_restart_process`, `LOGO_UPLOAD_DIR`,
  `_report_login_required`, `_user_login_slots`...) is read as `portal.NAME` at call
  time (`import app as portal`), never from-imported - the copy would miss the patch.
  A new route goes in the module of its domain; the convention checks parse `app.py`
  and `routes/` together.
- **`startup_grace_seconds` (per service) suppresses auto-incidents, not checks.**
  `health._within_grace_period(service)` gates the call to
  `_handle_incident_lifecycle()`/`_handle_integration_incident_lifecycle()` only —
  status and response time are still recorded on every cycle regardless, so the
  public page reflects reality during the grace window, it just won't open an
  incident over it. Measured from `health._APP_START` (process start), not from
  anything service-specific — good enough since services are expected to boot
  around the same time as the portal itself, not something to over-engineer.
- **Maintenance is derived from the windows, never written into a service (2.1.1).**
  A service is in maintenance while at least one window in progress (`applied=1`,
  `ended=0`) covers it. `db.list_services()`/`get_service()` work that out on every
  read and hand back three keys: `status` (`'maintenance'` while covered — what every
  visitor-facing reader shows), `checked_status` (the stored value: the last check's
  result, or what the admin set by hand) and `in_maintenance`. Consequences:
  - Nothing writes `'maintenance'` or `manual_override=1` into a service from a
    window (`tests/test_conventions.py` checks the SQL). `process_maintenance_windows()`
    only sets `applied`/`ended` and returns events for the notifications; deleting a
    window in progress just deletes it. Overlapping windows need nothing special.
  - `manual_override` means "the admin set this status by hand" and nothing else.
    `/api/status` still publishes `manual_override: 1` during a window, because it did
    before and external dashboards read it — that is the only place.
  - Anything that compares or *writes back* a status reads `checked_status`: the
    health loop's `previous_status` (else the resolve side never fires during a
    window), and the admin service form's prefill (else one save writes
    `'maintenance'` into the row for good). The loop's dependency snapshot
    (`status_by_id`) reads `status` on purpose: a dependency down inside its own window
    doesn't degrade its dependents, as before.
  - Checks keep running during a window, with no retries. The service row gets the
    real result; the history row says `'maintenance'`, which uptime leaves out.
  - The `pre_status`/`pre_manual_override` columns are dead: only 2.1.0 and earlier
    write them. `db._migrate_maintenance_off_services()` runs on every start, gives
    back what a window with a snapshot overwrote, then clears the snapshots. Keyed on
    the snapshots, not a "done once" marker, because the updater's rollback restores
    code but never the database: a window started under 2.1.0 after a rollback writes
    into the service again. Don't revive the columns, and don't put a marker back.

  - **What a window covers is resolved at read time: named services ∪ its machine.**
    `maintenance_windows.target` is NULL (no machine), `'host'` or `'vm:<name>'` (the
    `services.run_target` vocabulary); `include_vms` only matters for `'host'`. The one
    definition is `db._WINDOW_COVERAGE_SQL` (via `_machine_match_sql()`), used by
    `_ACTIVE_MAINTENANCE_SQL`, `_window_coverage()` (so `window["services"]`/
    `service_names` everywhere are the resolved set) and `_legacy_service_id()`. Never
    write a second copy of that logic, and never snapshot the resolved services into the
    join table: a service mapped onto the VM later must be covered. A service with
    `run_target = ''` is never covered by a machine, and an empty target is stored as
    NULL, never `''`. `explicit_service_ids` is only the join-table rows (the form needs
    them to tell a ticked box from a machine-covered service).
  - `maintenance_windows.service_id` stays `NOT NULL` with its foreign key (an updater
    rollback runs old code on the new database; don't rebuild the table). It always
    holds a real service: the first named one, else the first the machine resolves to,
    so saving a window that would cover nothing raises `ValueError` (the routes flash
    it). `delete_service()` repoints it for machine windows so deleting that one service
    doesn't cascade the whole window away. The `init_db()` multi-service backfill skips
    windows with a target, or every start would turn the placeholder into a named
    service.
  - **A window is editable until it has ended** (services, machine, times). The edit
    route passes `service_ids`/`target` unless `ended`; only an ended window is locked
    (disabled fields submit nothing, so `None` = leave alone). An edit sends no
    notification: coverage is read-time, there are no mid-window events. Telling people
    is a *progress update* (`maintenance_updates`, `POST /admin/maintenance/<id>/updates`,
    attached as `window["updates"]` newest first by the same grouped call that attaches
    the services - never a query per window), notified through
    `health.notify_maintenance_progress()` with the started/ended wording. Anything
    else that announces something about a running window uses that one function.
  - **Extending** (`db.extend_maintenance_window()`, `POST /admin/maintenance/<id>/extend`,
    also an edit that moves `ends_at` later) is only for a window in progress.
    `original_ends_at` is written once, the first time, and never again; `extended` is
    derived (`original_ends_at` set and `ends_at` later), never stored. The new
    `ends_at` keeps the old one's string format (the form's `YYYY-MM-DDTHH:MM`, or full
    ISO) because every comparison with "now" is a string comparison. One notification
    per extension, through `notify_maintenance_progress()`; the edit form sends none.
  - **"Maintenance now"** (`POST /admin/maintenance/quick`: `target` or `service_id`,
    `minutes`, a local `next`) is the new-window route with a canned form: it goes
    through `db.create_maintenance_window()` and `_process_maintenance_and_notify()`, so
    "Nothing runs on ..." arrives as a flash and nothing is special-cased. The VM button
    on `/admin/resources` is hidden for a VM nothing is mapped to. The service checklist
    and machine select are the macros in `templates/_maintenance_fields.html`; the
    grouping is `_maintenance_service_groups()` (no query), and the "(via machine)" tags
    in `admin_maintenance_form.js` mirror `_machine_match_sql()` - change one, change both.
  - **"Impacted by maintenance" is display only** (`db._impacted_by_maintenance()`, keys
    `impacted_by_maintenance` / `impacted_by` on every `list_services()`/`get_service()`
    row): not in maintenance itself, and something it depends on - transitively, a BFS
    with a visited set so a cycle ends - is. It must never change `status`,
    `checked_status`, the overall status, an incident or anything in `health.py` (a test
    greps `health.py` for the key). The names follow `show_dependencies_public`:
    `app._enrich_services()` empties `impacted_by` for a service that doesn't publish its
    dependencies, the device API does the same per item. Its own colour (`--impacted`,
    both themes), never the maintenance purple. Device API fields are in
    `docs/claude/device-api.md`.
  - **Recurring windows are made ahead of time, not interpreted at read time**
    (`recurring_maintenance.py`, `docs/claude/scheduler.md`): a schedule row is a template,
    its occurrences are ordinary windows with `schedule_id`, unique on `(schedule_id,
    starts_at)`. Anything that reads windows needs no change for them; keep it that way, a
    "schedule-aware" read path would be a second definition of what a window is.
  - A window with a target is never auto-ended for covering nothing at its start;
    `process_maintenance_windows()` emits one event with `"service": None` for it
    (start or end), and `health._process_maintenance_and_notify()` handles that. Events
    are computed from the coverage at that moment, no events in the middle.

  (`docs/HISTORY.md` → "Maintenance that still opened an incident".)
- **Nothing opens an auto-incident or sends a down alert while a window covers the
  service, from any source.** `health._holds_back_incidents(service)` is the one
  guard, used by both the web check (`_handle_incident_lifecycle(..., may_open=...)`)
  and the integration (`_refresh_integration_cache()`): true while `in_maintenance`
  or `manual_override`. Only the open side: an incident already open before the
  window must still resolve on recovery, so never skip the whole lifecycle call. If
  the service is still down when the last window ends, the level-triggered open side
  catches it on the next cycle. A new source of auto-incidents goes through the same
  guard.
- **`retry_count`/`retry_interval_seconds` (per service) retry a 'down' result inline
  before it's ever recorded, not after.** `health._check_service_status()` wraps
  `health._run_single_check()` — only a `down` outcome is retried (degraded/slow/
  operational are never worth retrying, and only `down` ever opens an auto-incident),
  the first non-down result wins immediately, and this blocks the background
  health-check thread for up to `retry_count * retry_interval_seconds` seconds for
  that one service — an intentional tradeoff (background thread, not a request
  handler), not a bug. `retry_count=0` (the default, and the value every pre-existing
  service gets via `_ensure_column`) preserves the exact original single-attempt
  behavior.
- **`services.check_type` is `http` (default) or `tcp`; the probe is chosen inside
  `health._run_single_check()`, nowhere else.** `tcp` treats `check_url` as `host:port`
  and connects with a 5 s limit (`_run_tcp_check()`); a target that is not host:port
  is `down`. It returns the same `(status, elapsed_ms)` as HTTP, so retries, the merge
  with API/dependency health, `record_check_result()` and the incident lifecycle are
  shared and must stay so. `check_type` is, like `check_url`, **never published** by
  `/api/status`. It has no Settings default on purpose (it is per-target, not a
  habit). Any new probe kind is a branch in `_run_single_check()` plus an entry in
  `db.CHECK_TYPES`, not a second code path in the loop.
- **`_refresh_integration_cache()` fetches in parallel and decides sequentially.** The
  network calls go through a `HEALTH_CHECK_WORKERS`-bounded pool, like the service
  checks, because one after another a few down integrations (10s per *Arr, 30s per
  Byparr) pushed the cycle past `CHECK_INTERVAL_SECONDS`. The cache writes and every
  `_handle_integration_incident_lifecycle()` call then run on the loop thread, in list
  order, exactly as before. Keep that split: parallelising the lifecycle calls too
  would make incident handling depend on thread scheduling.
- **`_handle_incident_lifecycle()`'s open side must stay level-triggered, not
  edge-triggered.** Open whenever `new_status == "down"`, full stop, relying only on
  the `get_open_auto_incident_for_service()` idempotency guard — never on a
  `previous_status != "down"` transition check. Same for
  `_handle_integration_incident_lifecycle()`. This is the single easiest invariant in
  the codebase to "tidy" back into a bug: it already broke exactly that way once, and
  the failure mode is a service staying down forever with zero incident ever opened
  (`docs/HISTORY.md` → "must become level-triggered" for why the transition check
  cannot work). **If you touch either lifecycle function, add a live/real-timing test
  alongside the mocked unit tests, not instead of them** — the mocked tests are what
  missed it the first time.
- **Timestamps are rendered server-side as UTC, converted to the visitor's local time
  client-side.** Every public timestamp is wrapped as
  `<span class="local-time" data-utc="{iso}">{utc fallback text}</span>` (or
  `class="local-time-short"` for the compact service-card spot, which gets hour:minute
  only, or `class="local-date"` for something that happens on a *day* rather than at a
  moment — picking the wrong one of these is how a release calendar came to show
  "03:00" with no date); `static/js/local_time.js` overwrites the text with `Date.toLocaleString()` in
  the browser's own timezone. The UTC fallback text stays in the DOM for no-JS
  clients. The server has no idea what timezone a visitor is in — don't try to
  guess/convert server-side. **When adding another timestamp to the public page, grep
  for `_at[` / `[:16]` / `[11:16]` across every template** rather than trusting that
  the obvious spots are the only ones; a first pass already missed one this way
  (`docs/HISTORY.md` → "The missed service-card timestamp").
- **A many-to-many relationship (multi-service incidents/maintenance) gets a join
  table with its own per-row state, not a schema rewrite.**
  `maintenance_window_services`/`incident_services` are the source of truth for which
  service(s) a window/incident covers; the legacy single `service_id` column on
  `maintenance_windows`/`incidents` stays populated with the *first* selected service
  so every pre-existing single-service reader (auto-incident creation, RSS, the badge
  endpoints) keeps working with zero changes. A one-time backfill in `init_db()` seeds
  the join table for rows written before it existed (`WHERE id NOT IN (SELECT DISTINCT
  ... FROM <join_table>)` — idempotent, safe to re-run every startup). (The join table's
  `pre_status`/`pre_manual_override` columns were per-service restore points until
  2.1.1; maintenance is derived now and they're unused — see above.) If you add another
  one-to-many-turned-many-to-many relationship later, follow this same shape rather
  than dropping the legacy column.
- **Every admin POST is CSRF-protected via a before_request hook in `app.py`, not
  per-route.** A per-session token (`app._get_csrf_token()`, registered as the
  `csrf_token()` Jinja global) is injected into every `<form method="POST">` by
  `static/js/csrf.js` reading a `<meta name="csrf-token">` tag `base.html` renders —
  templates never hand-embed the token, deliberately: hand-adding it to the ~16
  templates with a POST form risked silently missing one. **The tag renders only for a
  visitor who already has a session, or on a page that sets
  `{% set has_post_form = true %}`** (rendering it creates a session, and an anonymous
  public page must stay cookieless to be cacheable). A new template with a POST form
  sets that flag, or extends one that does (`admin_base.html` does);
  `tests/test_conventions.py` fails otherwise. Any new admin route
  just needs to live under `/admin/` (the check is
  `request.path.startswith("/admin/")` + `method == "POST"`) — no per-route wiring.
  The check is bypassed when `app.testing` is set, since the test client posts raw
  form dicts and never runs the injection JS; to test the mechanism itself see
  `test_csrf_protection_rejects_missing_or_wrong_token` in `tests/test_app.py`.
- **Step-up 2FA goes through `app._require_totp(message, endpoint)`, never a
  hand-rolled copy.** It returns `None` when the caller may proceed and a
  ready-to-return redirect when it must not, so every call site reads
  `blocked = _require_totp(...); if blocked: return blocked`. Used by
  `admin_host_control`, `admin_system_restart`, `admin_update` and the password change
  in `admin_settings` — the actions where a stolen/replayed session cookie alone must
  not be enough. Adding a fourth
  destructive action means calling this helper, not re-inlining the check: three
  hand-maintained copies is three chances for one to quietly stop matching the
  others. (The login flow and `/admin/2fa` enable/disable are *not* step-up and
  correctly don't use it — those are primary auth and enrollment. `/admin/2fa/disable`
  does share `_require_totp()`'s step-up budget through `_step_up_locked()`/
  `_register_step_up_failure()`/`_register_step_up_success()`, though: without it the
  form was an unthrottled code-guessing loop for anyone holding a session cookie. See
  `auth-and-accounts.md` → "Sign-in throttling" for the three budgets.)
- **No inline JS at all in templates** - the CSP's `script-src 'self'` blocks it (see
  `sessions-caching-db.md`). The rule below predates that and still holds as the reason
  values never go *into* script text: put them in `data-*` attributes.
- **Never interpolate a value from outside the portal's own admin into an inline JS
  event-handler attribute** (e.g. `onsubmit="return confirm('...' + x + '...')"`).
  Jinja's HTML-attribute escaping does not protect a value the browser HTML-decodes
  and then hands to the JS engine a second time as code. Put it in a `data-*`
  attribute and read it from a JS listener instead (`static/js/admin_vm_control.js` is
  the reference implementation). This was a real XSS via Hyper-V VM names
  (`docs/HISTORY.md` → "VM-name XSS"). Every confirmation (admin delete
  buttons included) is a `data-confirm` attribute on the `<form>`, handled by
  `static/js/confirm.js` (loaded by `admin_base.html` and `account.html`); no inline
  `onsubmit` remains. **This is now a
  convention test** (`test_no_template_values_inside_inline_event_handlers`): any
  `{{ }}` inside an `on*=` attribute fails unless it's an explicit entry in
  `_INLINE_HANDLER_EXPRESSIONS_ALLOWED` (empty today). The second real instance was a Jellyfin
  username in `account.html`'s "Send these details to Seerr" confirm, now a
  `data-confirm` attribute.
- **A background thread that can shell out to run a real OS command (host
  restart/shutdown, VM control) must never be exercised for real in this sandbox, or
  against any environment you're not certain you're allowed to affect** — not even to
  see it "fail". `monitoring.control_host()`/`control_vm()` are unit-tested
  exclusively via a mocked `subprocess.run`; verify by reading the mocked call
  arguments, never by actually invoking the route live. `control_vm()` happens to
  safely no-op on non-Windows before reaching `subprocess` at all (its `os.name` guard
  is the very first line), so *that* one route is fine to hit live in this Linux
  sandbox — `control_host()` has no such guard (host restart/shutdown applies on both
  platforms on purpose) and must never be POSTed to outside of a mocked test.
- **`.incident-bubble` must fully match `.service-card`'s treatment, not just look
  similar** — including `display: flex; flex-direction: column; gap` and the hover
  border-transition, not only background/border/radius/padding. Keep them in sync on
  purpose (or add a shared class) rather than letting two independent-looking rulesets
  drift. The nested `.incident-updates` list keeps its left border + per-row dot for
  the same reason: a flat list under a card doesn't read as "these updates belong to
  this incident" without an explicit hierarchy cue. For a visual bug report, render a
  preview using the app's actual CSS tokens before shipping rather than reasoning
  about CSS in the abstract (`docs/HISTORY.md` → "didn't read as a card").
- **Use a checkbox list, never a native `<select multiple>`, for any
  service/entity picker.** `.checkbox-list`/`.field-check` in `static/css/style.css`
  are the shared styles; `request.form.getlist(...)` reads identically from repeated
  checkboxes as from a multi-select, so this costs no route changes. A `<select
  multiple>` here shipped a bug where an admin submitted "everything except the
  service they picked" (`docs/HISTORY.md` → "The `<select multiple>` service picker").
- **A "merge two status sources into one" feature (per-service `api_health_mode`) must
  still produce a single final status that feeds both the public display and
  `_handle_incident_lifecycle`, never two independent decisions.**
  `health._merge_api_health(status, api_health_mode, integration_reachable)` folds a
  linked integration's cached reachability into the web-check's own `status` *before*
  `db.update_service_status_from_check`/`_handle_incident_lifecycle` are called in
  `run_health_checks()`. This is what preserves the level-triggered invariant above,
  which already broke once from letting a status write and an incident-lifecycle
  decision see different values. Don't add a second "does the API health affect this?"
  branch anywhere else; extend the merge function instead.
- **An internal "load more" / pagination endpoint returns a server-rendered HTML
  fragment, not JSON** (`/api/incidents/more`, `/api/maintenance/history`). This app's
  only actual JSON API is `/api/status`, meant for external consumption; there's no
  client-side templating anywhere else, so an HTML-fragment endpoint
  (`render_template` on a partial like `sections/_incidents_fragment.html`, inserted
  via `insertAdjacentHTML('beforebegin', ...)` in `static/js/public_history.js`)
  matches the existing "server renders everything, small vanilla JS wires it up"
  convention. Newly-inserted timestamps need `window.applyLocalTimes(document)` re-run
  (see `static/js/local_time.js`) since they arrive after the page's load event fired.
- **`/api/incidents/more` paginates by the ids the client already has (`?seen=`),
  never by an offset or an id cursor, and never re-applies the initial view's
  `max_age_days` filter.** Excluding the shown ids is the only formulation that is
  simultaneously gap-free and duplicate-free, because it states the intent directly
  instead of approximating it with a position. Four separate bugs were shipped here in
  sequence, each caught live by the user rather than by the test suite — **read
  `docs/HISTORY.md` → "four pagination bugs in sequence" before touching this or
  "simplifying" it back.** Two invariants that are easy to break silently:
  - The endpoint **fails closed** (empty response) only when `seen` is missing from
    the query string *entirely*, or oversized. A `seen` key that is *present but
    empty* (`?seen=`) is legitimate — it's what the button sends from the "all hidden"
    empty state. Don't re-merge those two checks.
  - The "all hidden by `max_age_days`" empty state needs its own template branch with
    the load-more button still present (`index()`'s `incidents_hidden` flag). Putting
    the button inside `{% if incidents %}` hides it exactly when it's needed most.
- **Every CSS/JS reference in a template must go through `asset_url()` (`app.py`),
  never a bare `url_for('static', ...)`** — it appends a `?v=<mtime>` cache-buster.
  The documented update process is "extract the release zip over your existing
  folder", which changes a file's *contents* but never its *URL*, so without this the
  browser keeps serving the previous release's copy. This has already silently
  shadowed a shipped fix (`docs/HISTORY.md` → "Stale cached JS"); every future JS/CSS
  change has the same exposure, so this is a project-wide rule, not a one-off patch.
- **New integration kinds are just a new entry in `integrations.py`'s
  `fetch_integration_status()` dispatch dict plus a matching fetcher function** — no
  architectural change needed. Every fetcher returns the same
  `{"reachable", "version", "issues", "error"}` shape. Two existing quirks worth
  knowing: Bazarr expects its API key as a `?apikey=` query param, not an `X-Api-Key`
  header (confirmed against Bazarr's source, not a real instance); Tdarr and Byparr
  have no API key concept at all, so the shared `api_key` form field is simply unused
  by those two (left on the form only for a consistent UI).
- **A genuinely slow integration endpoint gets its own `config.py` env var, not a
  raise of the shared `TIMEOUT`.** `config.BYPARR_TIMEOUT_SECONDS`
  (`PORTAL_BYPARR_TIMEOUT_SECONDS`, default 30s) is the reference case: Byparr's
  `/health` solves a real Cloudflare challenge before responding, so the shared
  `TIMEOUT = 5` every other fetcher uses for a plain REST call timed out against a
  perfectly healthy instance (`docs/HISTORY.md` → "Byparr's `/health` timeout").
- **`service_default_*` settings (Settings → "Service defaults") are pre-fill-only,
  never live-cascading** — `app._service_defaults()` reads them and the `GET` handlers
  for both "New service" forms pass the result as an optional `defaults` context var
  (`service is None` is what triggers using `defaults` instead of hardcoded
  fallbacks). Changing a default later never retroactively touches a service that
  already exists; `run_health_checks()` and the schema are completely unaffected.
- **Any new per-service field needs to be checked against three places, not one:**
  the main form (`admin_service_form.html`), the combined wizard
  (`admin_new_combined.html`'s `<details>` "Advanced settings" block), and — if the
  field is the kind of thing that's usually the same across most services (a
  threshold, a mode, a boolean toggle; not a unique value like `name`/`url`) —
  `service_default_*` in Settings → Service defaults (`_service_defaults()` +
  `admin_settings_general()`'s POST handler + the "Service defaults" section of
  `admin_settings.html`). Missing the wizard was a real bug once already
  (`docs/HISTORY.md` → "The combined wizard's missing field set" — `service_default_*`
  settings silently unreachable, `create_service()` falling back to hardcoded
  literals) and **missing the same two spots happened again** the very next session,
  this time for `run_target`/`show_run_target_public`/`show_dependencies_public` —
  caught by the user re-testing, not by anything in this file, which is why this
  bullet now names all three places explicitly instead of just two. When adding a
  field, grep for an existing sibling field (e.g. `slow_threshold_ms` or
  `api_health_mode`) and touch every spot that name appears in — that's the fastest
  way to find all three without relying on memory. The wizard's extra fields live in
  a collapsed-by-default `<details>` block; **collapsed is a CSS/visual state
  only — the inputs are still in the DOM and still submit**, which is why
  server-side pre-filling is enough on its own and no "open the advanced section"
  JS handler is needed. Naming gotcha: the service's own `auto_incident` checkbox
  and the integration's *different* `auto_incident` concept can't share one HTML
  name on one form, so the integration's is deliberately `check_auto_incident` in
  the template and mapped explicitly in the route.
- **A service's group is picked from the groups that exist, not retyped.** The control is the
  shared partial `templates/_group_picker.html` (service form *and* combined wizard include it,
  so the two cannot drift): a list of the existing groups plus "New group...", with the text box
  `name="group_name"` still the field that is submitted - so the route and `create_service()` saw
  no change, and without JavaScript the box is simply always visible. The list comes from the
  Jinja global `service_groups()` (= `db.list_service_groups()`), which the partial calls itself;
  don't thread a `groups=` argument through the routes, that is the forgotten-render-site bug.
  A group is not a table: it exists while a service is in it. **`db._canonical_group_name()`**
  (used by `create_service()` and `update_service()`) makes a typed name that matches an existing
  group ignoring case and stray spaces take that group's spelling, because the public page
  groups by exact string and "media" next to "Media" was two headings. The edited service is
  left out of that lookup on purpose, or a group's capitals could never be corrected.
- **Numeric settings, query parameters and form fields go through `db.parse_int()`,
  never `int(raw) if raw.isdigit() else ...`.** `str.isdigit()` accepts "²" and other
  Unicode digits that `int()` then rejects, and any length at all, which overflows
  SQLite's INTEGER. Both were unauthenticated 500s (a hostile `?offset=`), and a
  stored "²" broke the public page for everyone. `parse_int()` takes ASCII digits
  only and clamps to `[minimum, maximum]` (at most `db.MAX_SQLITE_INT`). A setting
  where 0 means something different from "the minimum", like the history retention,
  checks for 0 itself instead of clamping. Settings writes use
  `app._setting_digits()`, the same parser in the stored-string form. Form fields keep
  their own error behaviour: the search request's seasons/profile/tags are *refused*
  with the usual "didn't make sense" flash, and the service form's `depends_on`
  *skips* anything that isn't an id - only the parser changed.
- **An admin page's on-page `<h1>`, its `{% block title %}` and its nav label must all
  match** — they drift independently, and the `<h1>` is the one the user actually
  sees. Check all three when a page's scope or nav label changes
  (`docs/HISTORY.md` → "An admin `<h1>` drifting").
