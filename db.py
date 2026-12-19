"""
db.py — The entire database layer (SQLite).
No ORM, just plain SQL to stay readable and easy to modify.
"""
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

_logger = logging.getLogger(__name__)

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "instance", "portal.db")

# See get_db()/begin_request_scope()/end_request_scope() below. Thread-local rather
# than a Flask g-object on purpose: this module deliberately imports no Flask
# anywhere (update.py's CLI, notifications.py and monitoring.py all rely on the same
# separation so they work without a running app), so the scoping mechanism has to be
# expressible in plain stdlib terms, with app.py the only thing that knows it's
# tied to a Flask request.
_scoped = threading.local()


class _PooledConnection:
    """A thin proxy around a real sqlite3.Connection whose close() is a no-op - so
    every one of this module's own "conn = get_db(); ...; conn.close()" call sites
    works completely unmodified whether get_db() handed back a brand-new connection
    or the one connection shared by every db.py call in the current request. The
    real connection is only ever closed for real by end_request_scope(), once, when
    the request ends.

    __getattr__ delegates everything else (execute, executemany, cursor, commit,
    row_factory, ...) straight to the wrapped connection. __enter__/__exit__ are
    defined explicitly rather than left to __getattr__: Python looks those up on the
    type for a `with` statement, not through instance attribute fallback, and two
    call sites in this file use `with conn:` for its commit-on-success/
    rollback-on-exception behavior."""
    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return self._conn.__exit__(exc_type, exc_val, exc_tb)


def _open_connection():
    """Every row-returning connection db.py opens comes from here. synchronous=NORMAL
    is safe under WAL (a power cut can lose the last commits, never corrupt the file)
    and skips an fsync per commit; it is per-connection, so it is set on each one."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def get_db():
    """Opens a connection to the database - or, inside a request scope (see
    begin_request_scope() below), returns the one connection already open for the
    calling thread instead of opening another.

    This exists because opening a fresh SQLite connection to this schema costs
    ~380us (SQLite re-parses the whole schema into the new connection's cache
    before it can prepare anything) versus ~3us to reuse one already open - and a
    single public page load makes over a hundred separate db.py calls, each
    previously its own connection. Background threads (the health-check loop, the
    scheduler, the Discord bot) never call begin_request_scope(), so they keep
    opening a fresh connection per call exactly as before this existed - only an
    actual Flask request benefits."""
    cached = getattr(_scoped, "conn", None)
    if cached is not None:
        return cached
    conn = _open_connection()
    return conn


def begin_request_scope():
    """Opens one connection and caches it, thread-local, for every get_db() call
    this thread makes until end_request_scope() is called - called from app.py's
    very first before_request hook, before anything else that might touch the
    database, so the whole request benefits."""
    conn = _open_connection()
    _scoped.raw = conn
    _scoped.conn = _PooledConnection(conn)


def end_request_scope():
    """Closes the real connection begin_request_scope() opened and clears the
    thread-local cache, so the next get_db() call - a background thread, or a later
    unrelated request whose turn it is on this same worker thread - opens (or
    scopes) its own connection again rather than reusing a stale one. Called from
    app.py's teardown_appcontext, which Flask guarantees runs once per request even
    if a before_request hook or the view itself raised."""
    raw = getattr(_scoped, "raw", None)
    if raw is not None:
        raw.close()
    _scoped.raw = None
    _scoped.conn = None


def backup_to_file(dest_path):
    """Writes a consistent snapshot of the live database to dest_path via SQLite's
    own online backup API - safe to call while the background health-check thread
    (or anything else) is actively writing. A plain file copy of DB_PATH could catch
    a torn/partial write mid-transaction; Connection.backup() can't."""
    source = sqlite3.connect(DB_PATH)
    source.execute("PRAGMA synchronous = NORMAL")
    dest = sqlite3.connect(dest_path)
    dest.execute("PRAGMA synchronous = NORMAL")
    with dest:
        source.backup(dest)
    source.close()
    dest.close()


# ---------------------------------------------------------------------------
# Restoring the database from a backup (see app.py's /admin/about/restore-db)
# ---------------------------------------------------------------------------
# Every SQLite file starts with this exact 16-byte string. Checked first because it
# rejects the overwhelmingly common mistake (a zip of the wrong thing, a text file
# renamed) instantly and without handing the bytes to SQLite at all.
SQLITE_HEADER = b"SQLite format 3\x00"

# Tables a file must contain before this app will accept it as *its own* backup. The
# header and an integrity check together only prove "a valid SQLite database" - which
# a Jellyfin library, a browser cookie store or an *Arr database all also are, and
# restoring one of those would silently wipe the portal and leave it unable to start.
RESTORE_REQUIRED_TABLES = ("services", "settings", "incidents", "maintenance_windows")


def validate_backup_file(path):
    """Returns None if `path` is a well-formed SQLite database that looks like this
    app's, otherwise a string explaining why not.

    Deliberately returns a reason rather than raising: the caller is a form handler
    whose entire job is to tell the admin what was wrong with their file, and the
    difference between "that isn't a database" and "that's a database, but not this
    app's" is exactly what they need to hear.

    Runs entirely against a *temporary copy*. Nothing here touches the live database,
    so a file that fails any check has cost nothing."""
    try:
        with open(path, "rb") as f:
            header = f.read(len(SQLITE_HEADER))
    except OSError as e:
        return f"Could not read the uploaded file: {e}"
    if header != SQLITE_HEADER:
        return "That file isn't a SQLite database (its header doesn't match)."

    conn = None
    try:
        # Read-only, and via a URI so SQLite cannot create or modify anything even if
        # the path is wrong - a validation step must never have side effects.
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        result = conn.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            detail = result[0] if result else "no result"
            return f"That database failed SQLite's integrity check ({detail})."
        names = {row[0] for row in
                 conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        password_row = None
        if "settings" in names:
            password_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'admin_password_hash'").fetchone()
    except sqlite3.DatabaseError as e:
        return f"That file couldn't be opened as a database: {e}"
    finally:
        if conn is not None:
            conn.close()

    missing = [t for t in RESTORE_REQUIRED_TABLES if t not in names]
    if missing:
        return ("That's a valid SQLite database, but it isn't a Status Portal backup - "
                f"it has no {', '.join(missing)} table(s).")
    # A database with no admin password is a portal in first-run state: whoever
    # reached the login page next would get to set one. Restoring that is handing the
    # admin account to a stranger, not a recovery.
    if not password_row or not password_row[0]:
        return ("That backup has no admin password in it. Restoring it would let whoever "
                "reaches the login page first set one, so it was refused.")
    return None


def restore_from_file(src_path):
    """Replaces the live database with `src_path`. Assumes it has already been
    validated - this function does the dangerous part, not the deciding.

    The WAL sidecars are the subtle bit. The database runs in WAL mode, so
    `portal.db-wal` holds committed pages belonging to the *old* database; leaving it
    in place next to a *new* main file would let SQLite replay one file's journal into
    another, which is a corrupt database rather than a failed restore. So: checkpoint
    the live database to fold its WAL back into the main file, replace the main file,
    then delete both sidecars.

    os.replace() is atomic on both platforms, so a crash mid-restore leaves either the
    old database or the new one - never half of either.

    end_request_scope() first, unconditionally: if this is running inside the
    request-scoped pooled connection (see get_db()/begin_request_scope()), that
    connection has been open against DB_PATH since the very start of this same
    request - and on Windows, os.replace() below can fail with "[WinError 5]
    Access is denied" if *anything* still holds the destination file open without
    delete-sharing, including a connection this same thread opened. POSIX doesn't
    have this failure mode (a rename succeeds regardless of who has the file open),
    which is why this was never seen testing on Linux. A safe no-op when there is
    no pooled connection to release (e.g. called from the update.py CLI, or from a
    background thread), since end_request_scope() already tolerates that."""
    end_request_scope()
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
    except sqlite3.DatabaseError:
        # A live database too broken to checkpoint is precisely when someone is
        # reaching for a restore. Pressing on is correct: the sidecars are removed
        # below either way, and the file is about to be replaced wholesale.
        _logger.warning("Could not checkpoint the database before restoring it", exc_info=True)

    os.replace(src_path, DB_PATH)
    for suffix in ("-wal", "-shm"):
        try:
            os.remove(DB_PATH + suffix)
        except FileNotFoundError:
            pass


def _ensure_column(conn, table, column, ddl):
    """Adds `column` to `table` if an existing database predates it - CREATE TABLE IF
    NOT EXISTS only helps for brand-new databases; a table that already exists never
    gets new columns added to it that way, which breaks every INSERT/UPDATE touching
    that column on any database created before that column was introduced. No real
    migration framework here, just enough to keep existing data intact as the schema
    grows - every column ever added to a pre-existing table must get an entry below."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


STATUS_DAILY_BACKFILLED_SETTING = "status_daily_backfilled"
HISTORY_RETENTION_SETTING = "status_history_retention_days"
# What an install that never saved the retention setting got before the daily
# aggregates existed (app.DEFAULT_HISTORY_RETENTION_DAYS is the new installs' value).
LEGACY_HISTORY_RETENTION_DAYS = 90


# Sums status_history into status_daily for every UTC day after the one given ('' = all
# of them). ON CONFLICT DO NOTHING: a day that already has its row is never recounted.
# The two parameters are that day and the day after it: `checked_at >= <day after>` says
# the same as the substr() test for an ISO timestamp, but unlike it can use
# idx_status_history_checked, so the top-up every start does reads a few rows instead of
# the whole table.
_STATUS_DAILY_FROM_HISTORY_SQL = """
    INSERT INTO status_daily (service_id, day, checks, down_checks, maintenance_checks,
                              avg_response_ms, response_samples)
    SELECT service_id, substr(checked_at, 1, 10), COUNT(*),
           SUM(CASE WHEN status = 'down' THEN 1 ELSE 0 END),
           SUM(CASE WHEN status = 'maintenance' THEN 1 ELSE 0 END),
           AVG(response_ms), COUNT(response_ms)
    FROM status_history
    WHERE service_id IN (SELECT id FROM services) AND substr(checked_at, 1, 10) > ?
          AND checked_at >= ?
    GROUP BY service_id, substr(checked_at, 1, 10)
    ON CONFLICT (service_id, day) DO NOTHING
"""


def _pre_window_state(window):
    return (window["pre_status"] or "operational", window["pre_manual_override"] or 0)


def _snapshot_before_overlap(window, windows):
    """Follows a window's pre-window snapshot back through overlapping windows. Before
    2.1.1, a window that started while another one already covered the service
    snapshotted that one's ('maintenance', 1) instead of the real state; the real
    state is in the snapshot of the window that was already in progress. Stops at a
    window nothing else was in progress for - that snapshot is what the service
    really was (possibly a 'maintenance' the admin had set by hand)."""
    seen = {window["id"]}
    while _pre_window_state(window) == ("maintenance", 1):
        earlier = [w for w in windows if w["id"] not in seen
                   and w["starts_at"] <= window["starts_at"] < w["ends_at"]]
        if not earlier:
            break
        window = min(earlier, key=lambda w: (w["starts_at"], w["id"]))
        seen.add(window["id"])
    return _pre_window_state(window)


def _migrate_maintenance_off_services(conn):
    """Gives back the services a maintenance window had written 'maintenance' +
    manual_override=1 into, up to 2.1.0. That is derived from the windows now (see
    list_services()), so a row still holding it would stay in maintenance with its
    checks switched off.

    Keyed on the snapshots themselves, not on a "done once" marker: only 2.1.0 and
    earlier write pre_status/pre_manual_override, and this clears them once it has
    used them. So it runs on every start and normally finds nothing, but it also
    catches an install rolled back to 2.1.0 and updated again - the updater's
    rollback restores the code, never the database, and a window that started under
    2.1.0 in between wrote into the service again. (2.1.1-rc.2 used a marker and
    would have missed that.) An old backup restored later is caught the same way.

    Only rows holding exactly ('maintenance', 1) are touched, and only when a window
    with a snapshot put them there:
      - such a window still in progress covers the service: its state goes back to
        what the last-started of those windows snapshotted (the service keeps
        reading 'maintenance' until the window ends, from the window itself);
      - or none is in progress but the last one to end put ('maintenance', 1) back:
        the overlapping-windows bug, which left services stuck for good.
    Either way the snapshot is followed back through overlapping windows to the real
    state (_snapshot_before_overlap). A 'maintenance' the admin set by hand with
    "Force" - before a window, or after one ended cleanly - is left alone."""
    windows_by_service = {}
    for row in conn.execute("""
        SELECT w.id, w.starts_at, w.ends_at, w.ended, mws.service_id,
               mws.pre_status, mws.pre_manual_override
        FROM maintenance_window_services mws JOIN maintenance_windows w ON w.id = mws.window_id
        WHERE w.applied = 1 AND mws.pre_status IS NOT NULL
    """).fetchall():
        windows_by_service.setdefault(row["service_id"], []).append(dict(row))
    has_legacy = conn.execute(
        "SELECT 1 FROM maintenance_windows WHERE pre_status IS NOT NULL LIMIT 1").fetchone()
    if not windows_by_service and not has_legacy:
        return
    with conn:
        stuck = conn.execute(
            "SELECT id FROM services WHERE status='maintenance' AND manual_override=1").fetchall()
        for (service_id,) in stuck:
            windows = windows_by_service.get(service_id)
            if not windows:
                continue
            in_progress = [w for w in windows if not w["ended"]]
            if in_progress:
                last = max(in_progress, key=lambda w: (w["starts_at"], w["id"]))
            else:
                last = max(windows, key=lambda w: (w["ends_at"], w["id"]))
                if _pre_window_state(last) != ("maintenance", 1):
                    continue  # that window put back something else: set by hand since
            status, manual_override = _snapshot_before_overlap(last, windows)
            if (status, manual_override) != ("maintenance", 1):
                conn.execute("UPDATE services SET status=?, manual_override=? WHERE id=?",
                             (status, manual_override, service_id))
        # Used up: from here on a ('maintenance', 1) row with no snapshot behind it is
        # the admin's own choice, and the next start must leave it alone.
        conn.execute("UPDATE maintenance_window_services SET pre_status=NULL, "
                     "pre_manual_override=NULL WHERE pre_status IS NOT NULL")
        conn.execute("UPDATE maintenance_windows SET pre_status=NULL, "
                     "pre_manual_override=NULL WHERE pre_status IS NOT NULL")


def _backfill_status_daily(conn, is_new_install=False):
    """Fills status_daily from status_history, once: on the first start of a version
    that has the table, so an upgraded install keeps the uptime it already had.

    Runs before the health-check loop starts, so the history it reads is complete, and
    the rows it writes plus the marker setting are one transaction: a crash leaves
    neither. From then on every check adds to its day directly, which is why the full
    pass must not run again - pruned history would recount a day as fewer checks than
    it had. ON CONFLICT DO NOTHING keeps an existing day as it is if it ever does (a
    restored file whose marker went missing).

    Once the marker exists, a start only fills days *after* the newest daily row. There
    are none unless a version without the table ran in between (an update rolled back
    for a few days, then applied again): it wrote history but no daily rows, and those
    days would otherwise stay "no data" and drop out of the uptime figure for good.

    The same one-time step keeps an existing install's per-check retention where it
    was: one that never saved the setting gets the old 90-day default written down, so
    only new installs start on the shorter default. A saved value is never touched."""
    if conn.execute("SELECT 1 FROM settings WHERE key=?",
                    (STATUS_DAILY_BACKFILLED_SETTING,)).fetchone():
        newest_day = conn.execute("SELECT MAX(day) FROM status_daily").fetchone()[0]
        if newest_day:
            day_after = (datetime.fromisoformat(newest_day) + timedelta(days=1)).date().isoformat()
            with conn:
                conn.execute(_STATUS_DAILY_FROM_HISTORY_SQL, (newest_day, day_after))
        return
    with conn:
        conn.execute(_STATUS_DAILY_FROM_HISTORY_SQL, ("", ""))
        if not is_new_install:
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING",
                         (HISTORY_RETENTION_SETTING, str(LEGACY_HISTORY_RETENTION_DAYS)))
        conn.execute("INSERT INTO settings (key, value) VALUES (?, '1') "
                     "ON CONFLICT(key) DO NOTHING", (STATUS_DAILY_BACKFILLED_SETTING,))


# Indexes an earlier version created and nothing reads any more. Each one still costs a
# write on every insert and pages in every backup, so init_db() drops them.
#
# idx_status_history_service_checked (service_id, checked_at, status) backed the per-
# service uptime count, which has read status_daily since the daily aggregates. It had
# become the biggest object in the file - 28 MB against a 15 MB table for 14 days of
# 27 services - and was updated on every health check (docs/HISTORY.md -> "A 28 MB
# index nothing read").
RETIRED_INDEXES = ("idx_status_history_service_checked",)


def _drop_retired_indexes(conn):
    """Drops RETIRED_INDEXES, then VACUUMs once if any was actually there.

    Dropping only moves the pages to SQLite's free list; the file (and every backup of
    it, the backup API copies free pages too) stays the same size until a VACUUM. That
    runs here, at start-up before any thread touches the database, and only on the
    start that removed something - never again after. It needs about the database's
    size in free disk space and takes a few seconds on a large file; if it fails, the
    database is untouched and simply stays its old size."""
    existing = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    dropped = [name for name in RETIRED_INDEXES if name in existing]
    if not dropped:
        return
    for name in dropped:
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.commit()
    try:
        conn.execute("VACUUM")
    except sqlite3.Error:
        _logger.exception("Dropped retired index(es) %s but could not VACUUM; the file "
                          "keeps its size until a later VACUUM", ", ".join(dropped))
        return
    _logger.info("Dropped retired index(es) %s and compacted the database", ", ".join(dropped))


def _clean_non_email_contacts(conn):
    """Blanks any stored "email" that isn't one, in both places one can be held.

    This exists because Seerr reports a Jellyfin-imported user's *username* in its
    `email` field when that account has no email of its own, and this portal mirrored
    that verbatim - so a bare username reached the SMTP server and came back "553 not a
    valid RFC 5321 address", once per notification, for as long as the row survived
    (docs/HISTORY.md -> "the username that was posted as an email address").

    Runs on every startup rather than once, and that is deliberate on both counts:
    - It is what makes the fix *self-healing*. The paths that could create one of these
      are all guarded now, so upgrading and restarting is the whole cleanup - nobody has
      to go and find the bad rows by hand.
    - It stays a no-op afterwards, because nothing can write a non-address any more.
      That is the property that makes re-running it free rather than merely safe.

    Blanking is the right repair, not a fallback to some other value: a username is not
    a lossy version of an address, it is a different thing entirely, and an empty field
    is what makes needs_contact_details() go back to asking the person for a real one.
    `seerr_contacts` is only a cache (replaced wholesale by the hourly sync, which now
    filters at the source) but is cleaned too, so the account page stops *displaying*
    the bad value immediately instead of an hour later."""
    cleaned = []
    for user_id, email in conn.execute(
            "SELECT user_id, notify_email FROM user_preferences WHERE notify_email != ''").fetchall():
        if not looks_like_email(email):
            conn.execute("UPDATE user_preferences SET notify_email='' WHERE user_id=?", (user_id,))
            cleaned.append(email)
    for jf_id, email in conn.execute(
            "SELECT jellyfin_user_id, email FROM seerr_contacts WHERE email != ''").fetchall():
        if not looks_like_email(email):
            conn.execute("UPDATE seerr_contacts SET email='' WHERE jellyfin_user_id=?", (jf_id,))
            cleaned.append(email)
    if cleaned:
        conn.commit()
        _logger.warning(
            "Cleared %d stored contact value(s) that were not email addresses (%s). These were "
            "most likely Seerr reporting a Jellyfin username in its email field; affected users "
            "will be asked for a real address next time they open their account page.",
            len(cleaned), ", ".join(sorted({repr(e) for e in cleaned})))


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_db()
    c = conn.cursor()
    # Read before anything is created: an existing database already has `services`.
    is_new_install = not c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='services'").fetchone()

    c.execute("""
        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            url TEXT NOT NULL,
            icon TEXT DEFAULT '⚙',
            status TEXT NOT NULL DEFAULT 'operational',  -- operational | degraded | maintenance | down
            manual_override INTEGER NOT NULL DEFAULT 0,   -- 1 = admin fixed the status, auto-check ignores it
            auto_check INTEGER NOT NULL DEFAULT 0,
            check_url TEXT DEFAULT '',
            last_checked TEXT DEFAULT '',
            response_ms INTEGER DEFAULT NULL,
            sort_order INTEGER DEFAULT 0,
            group_name TEXT DEFAULT '',
            auto_incident INTEGER NOT NULL DEFAULT 1  -- 1 = auto-open/resolve incidents on down/recovery
        )
    """)

    # starts_at/ends_at are an optional display window (see list_active_announcements).
    # '' means "no bound", which is what every announcement written before the window
    # existed has, and what a new one gets unless the admin fills the field in - so the
    # default behaviour is exactly what it was: published on save, shown until deleted.
    c.execute("""
        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            type TEXT NOT NULL DEFAULT 'info',  -- info | warning | critical | success
            pinned INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            starts_at TEXT NOT NULL DEFAULT '',  -- '' = no start bound
            ends_at TEXT NOT NULL DEFAULT ''     -- '' = never expires
        )
    """)

    # A log of "an admin pushed this announcement out as a notification", separate
    # from the announcement itself - one announcement can be sent more than once (a
    # typo fixed and re-sent, or sent by email first and Discord later), and each send
    # is its own row rather than a field on announcements. Brand new table, so a plain
    # CREATE TABLE IF NOT EXISTS is fine - no _ensure_column() needed.
    c.execute("""
        CREATE TABLE IF NOT EXISTS announcement_sends (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            announcement_id INTEGER,
            title TEXT NOT NULL,
            channels TEXT NOT NULL,  -- comma-separated: "email", "discord", or "email,discord"
            recipient_count INTEGER NOT NULL DEFAULT 0,  -- email fan-out count; 0 for discord-only
            discord_detail TEXT NOT NULL DEFAULT '',  -- '' until the background send finishes
            sent_at TEXT NOT NULL,
            FOREIGN KEY (announcement_id) REFERENCES announcements (id) ON DELETE SET NULL
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id INTEGER,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'investigating',  -- investigating | identified | monitoring | resolved
            started_at TEXT NOT NULL,
            resolved_at TEXT DEFAULT NULL,
            auto_created INTEGER NOT NULL DEFAULT 0,  -- 1 = opened automatically by the health checker
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE SET NULL
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS incident_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL,  -- the incident's status at the time of this update
            created_at TEXT NOT NULL,
            FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE CASCADE
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS service_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id INTEGER NOT NULL,
            label TEXT NOT NULL,
            url TEXT NOT NULL,
            sort_order INTEGER DEFAULT 0,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS status_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            response_ms INTEGER DEFAULT NULL,
            checked_at TEXT NOT NULL,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)

    # One row per service per UTC day, added to by every check (see _add_to_daily()).
    # This is what the uptime figures read, so status_history only has to keep a
    # couple of weeks of individual results. response_samples is how many checks
    # avg_response_ms averages (checks with no response time are not in it), which is
    # what lets the average be updated one check at a time.
    c.execute("""
        CREATE TABLE IF NOT EXISTS status_daily (
            service_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            checks INTEGER NOT NULL DEFAULT 0,
            down_checks INTEGER NOT NULL DEFAULT 0,
            maintenance_checks INTEGER NOT NULL DEFAULT 0,
            avg_response_ms REAL DEFAULT NULL,
            response_samples INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (service_id, day),
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS integrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,  -- arr | jellyfin | jellyseerr
            base_url TEXT NOT NULL,
            api_key TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            service_id INTEGER,
            show_on_public INTEGER NOT NULL DEFAULT 0,
            auto_incident INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE SET NULL
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_windows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            starts_at TEXT NOT NULL,
            ends_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            applied INTEGER NOT NULL DEFAULT 0,   -- 1 once the service has been flipped to 'maintenance'
            ended INTEGER NOT NULL DEFAULT 0,     -- 1 once the service has been restored
            pre_status TEXT DEFAULT NULL,          -- service.status just before the window started
            pre_manual_override INTEGER DEFAULT NULL,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)

    # service_id/pre_status/pre_manual_override above stay as the "primary" (first
    # selected) service for backward compatibility with any pre-multi-service row -
    # this table is the actual source of truth for which service(s) a window applies
    # to, each with its own pre-state snapshot (a window covering 3 services needs 3
    # independent restore points, not one shared pair of columns).
    c.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_window_services (
            window_id INTEGER NOT NULL,
            service_id INTEGER NOT NULL,
            pre_status TEXT DEFAULT NULL,
            pre_manual_override INTEGER DEFAULT NULL,
            PRIMARY KEY (window_id, service_id),
            FOREIGN KEY (window_id) REFERENCES maintenance_windows (id) ON DELETE CASCADE,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)

    # Progress notes posted on a maintenance window while it runs (the incident
    # timeline's counterpart). Shown under the window on the public page, newest first.
    c.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            window_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (window_id) REFERENCES maintenance_windows (id) ON DELETE CASCADE
        )
    """)

    # Recurring maintenance: a schedule is a template, the portal materialises its next
    # occurrences as ordinary maintenance_windows (maintenance_windows.schedule_id says
    # which schedule made one). See recurring_maintenance.py.
    c.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            target TEXT DEFAULT NULL,             -- like maintenance_windows.target
            include_vms INTEGER NOT NULL DEFAULT 1,
            weekdays TEXT NOT NULL,               -- "6" or "0,6", Monday = 0
            start_time TEXT NOT NULL,             -- "HH:MM", UTC
            duration_minutes INTEGER NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_schedule_services (
            schedule_id INTEGER NOT NULL,
            service_id INTEGER NOT NULL,
            PRIMARY KEY (schedule_id, service_id),
            FOREIGN KEY (schedule_id) REFERENCES maintenance_schedules (id) ON DELETE CASCADE,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)
    # "Skip the next occurrence": remembered by start time, so the task never makes it again.
    c.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_schedule_skips (
            schedule_id INTEGER NOT NULL,
            starts_at TEXT NOT NULL,
            PRIMARY KEY (schedule_id, starts_at),
            FOREIGN KEY (schedule_id) REFERENCES maintenance_schedules (id) ON DELETE CASCADE
        )
    """)

    # Same idea for incidents - incidents.service_id stays as the "primary" service
    # (used by RSS/auto-incident/anything that only ever expects one), this table
    # holds the full set for an admin-created incident spanning multiple services.
    c.execute("""
        CREATE TABLE IF NOT EXISTS incident_services (
            incident_id INTEGER NOT NULL,
            service_id INTEGER NOT NULL,
            PRIMARY KEY (incident_id, service_id),
            FOREIGN KEY (incident_id) REFERENCES incidents (id) ON DELETE CASCADE,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)

    # Direct service->service dependencies only (no transitive chain) - a service
    # showing "degraded" because something it depends on is down, not lying
    # (operational) or falsely showing down itself. Brand-new table, so the FK's
    # ON DELETE CASCADE is reliable from the start on both columns (unlike a
    # retrofitted column - see delete_service()'s comment on integrations.service_id).
    c.execute("""
        CREATE TABLE IF NOT EXISTS service_dependencies (
            service_id INTEGER NOT NULL,
            depends_on_id INTEGER NOT NULL,
            PRIMARY KEY (service_id, depends_on_id),
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE CASCADE,
            FOREIGN KEY (depends_on_id) REFERENCES services (id) ON DELETE CASCADE
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS info_page (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            content TEXT NOT NULL DEFAULT ''
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS discord_status_messages (
            channel_id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    # A visitor-submitted "report a problem" - separate from incidents/maintenance,
    # which are admin-authored. service_id is optional (a report can reference a
    # specific service's card, or be general) and ON DELETE SET NULL so deleting a
    # service later doesn't cascade-delete reports about it, just detaches them.
    c.execute("""
        CREATE TABLE IF NOT EXISTS problem_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message TEXT NOT NULL,
            contact TEXT DEFAULT '',
            service_id INTEGER,
            status TEXT NOT NULL DEFAULT 'new',
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            FOREIGN KEY (service_id) REFERENCES services (id) ON DELETE SET NULL
        )
    """)

    # Generic scheduled-task framework (see scheduler.py). One row per *registered*
    # task, keyed by the registry name rather than an autoincrement id: the code is
    # the source of truth for which tasks exist, this table only holds the parts an
    # admin can change plus the outcome of the last run. A row is created lazily the
    # first time a task is looked at (scheduler._row), so adding a task to the
    # registry needs no migration; a row whose task is later removed from the code
    # simply stops being listed, which is harmless.
    c.execute("""
        CREATE TABLE IF NOT EXISTS scheduled_tasks (
            name TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            schedule_kind TEXT NOT NULL DEFAULT 'interval',  -- interval | daily
            interval_minutes INTEGER NOT NULL DEFAULT 60,
            daily_at TEXT NOT NULL DEFAULT '03:00',          -- HH:MM, UTC
            last_run_at TEXT,
            last_status TEXT,                                -- success | failed | skipped
            last_message TEXT NOT NULL DEFAULT '',
            last_duration_ms INTEGER,
            last_trigger TEXT NOT NULL DEFAULT ''            -- schedule | manual
        )
    """)

    # The locally cached Jellyfin user list (see jellyfin_auth.py). Keyed by
    # Jellyfin's own user GUID, which is stable across renames - a username is not.
    # This is a *cache of an external system*, deliberately persisted in SQLite
    # rather than held in memory: it has to survive a restart, because it is what
    # keeps already-signed-in users valid while Jellyfin is unreachable.
    c.execute("""
        CREATE TABLE IF NOT EXISTS jellyfin_users (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            name_lower TEXT NOT NULL,
            is_administrator INTEGER NOT NULL DEFAULT 0,
            is_disabled INTEGER NOT NULL DEFAULT 0,
            first_seen_at TEXT NOT NULL,
            last_synced_at TEXT NOT NULL
        )
    """)

    # The back-and-forth on a problem report. Replaces the single admin_reply column
    # on problem_reports, which could only ever hold one message from one side - that
    # column is left in place (nothing is ever dropped here) and is backfilled into
    # this table below, but nothing reads it any more.
    #
    # `author` is 'admin' or 'user'. `seen` means "seen by the other party", which is
    # unambiguous because every message has exactly one intended reader: the admin
    # writes to the reporter, the reporter writes to the admin.
    c.execute("""
        CREATE TABLE IF NOT EXISTS report_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id INTEGER NOT NULL,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            seen INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (report_id) REFERENCES problem_reports (id) ON DELETE CASCADE
        )
    """)

    # Per-user settings the *user* chooses about themselves, as opposed to
    # jellyfin_users, which mirrors Jellyfin (plus the one admin-owned decision,
    # portal_allowed, that predates this table). Deliberately its own table rather
    # than more columns on jellyfin_users: that one is rewritten wholesale by every
    # sync, so anything stored there has to be explicitly carried across
    # replace_jellyfin_users() or it is silently wiped within the hour. Keeping
    # user-owned data out of it means future preferences can't fall into that trap.
    #
    # Rows are keyed by Jellyfin's stable user id and are deliberately NOT deleted
    # when a user disappears from Jellyfin - if the account comes back (or the sync
    # was simply wrong for a poll), their settings are still here.
    c.execute("""
        CREATE TABLE IF NOT EXISTS seerr_contacts (
            jellyfin_user_id TEXT PRIMARY KEY,
            seerr_user_id TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            discord_id TEXT NOT NULL DEFAULT '',
            synced_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS notification_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            event TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            sent_at TEXT,
            last_error TEXT NOT NULL DEFAULT '',
            tone TEXT NOT NULL DEFAULT '',
            next_attempt_at TEXT
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_preferences (
            user_id TEXT PRIMARY KEY,
            theme TEXT NOT NULL DEFAULT 'auto',   -- auto | dark | light
            contact TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
    """)

    conn.commit()

    # Retrofit columns added after a table already existed in some earlier version of
    # this schema, so an existing database (with real data) isn't left behind and
    # start failing every write that touches a newer column.
    _ensure_column(conn, "services", "group_name", "TEXT DEFAULT ''")
    _ensure_column(conn, "services", "auto_incident", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "incidents", "auto_created", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "integrations", "service_id", "INTEGER")
    _ensure_column(conn, "integrations", "show_on_public", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "integrations", "auto_incident", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "services", "slow_threshold_ms", "INTEGER DEFAULT NULL")
    _ensure_column(conn, "services", "startup_grace_seconds", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "services", "retry_count", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "services", "retry_interval_seconds", "INTEGER NOT NULL DEFAULT 5")
    _ensure_column(conn, "services", "ignore_in_overall_status", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "services", "api_health_mode", "TEXT NOT NULL DEFAULT 'off'")
    _ensure_column(conn, "services", "check_type", "TEXT NOT NULL DEFAULT 'http'")
    _ensure_column(conn, "services", "show_report_button", "INTEGER NOT NULL DEFAULT 1")
    # '' = not mapped, 'host' = the machine this portal itself runs on, 'vm:<name>' =
    # a Hyper-V VM by name (no stable numeric VM id is available - see monitoring.py).
    _ensure_column(conn, "services", "run_target", "TEXT NOT NULL DEFAULT ''")
    # A maintenance window can name a machine ('host' / 'vm:<name>', the vocabulary of
    # services.run_target) on top of, or instead of, explicit services. NULL = no
    # machine; '' is never stored. Which services that covers is resolved at read time
    # (see _WINDOW_COVERAGE_SQL). maintenance_windows.service_id stays NOT NULL and
    # real - see create_maintenance_window().
    _ensure_column(conn, "maintenance_windows", "target", "TEXT DEFAULT NULL")
    _ensure_column(conn, "maintenance_windows", "include_vms", "INTEGER NOT NULL DEFAULT 1")
    # What ends_at was when a window in progress was first extended (see
    # extend_maintenance_window); NULL until then, never overwritten after.
    _ensure_column(conn, "maintenance_windows", "original_ends_at", "TEXT DEFAULT NULL")
    # The recurring schedule that made a window, or NULL. No foreign key on purpose: deleting
    # a schedule leaves the windows it already ran as history.
    _ensure_column(conn, "maintenance_windows", "schedule_id", "INTEGER DEFAULT NULL")
    # Both off by default - run_target/dependencies started admin-only, these are an
    # explicit per-service opt-in to also show them on the public card.
    _ensure_column(conn, "services", "show_run_target_public", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "services", "show_dependencies_public", "INTEGER NOT NULL DEFAULT 0")
    # Which signed-in Jellyfin user filed a problem report ('' for an anonymous one,
    # which is still the only possibility on an install that hasn't enabled
    # Jellyfin-backed auth). Stored as the username, not the user id: it's shown to
    # the admin, and it has to stay readable for a user who was later removed from
    # Jellyfin entirely.
    # qBittorrent authenticates with a username/password login rather than an API key,
    # so it needs its own two fields. Every other integration leaves them blank.
    # Per-user notification settings. On user_preferences rather than jellyfin_users
    # because that table is rewritten wholesale by every sync - anything user-owned put
    # there is silently wiped within the hour.
    _ensure_column(conn, "user_preferences", "notify_email", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "user_preferences", "notify_discord_id", "TEXT NOT NULL DEFAULT ''")
    # "Things about my own reports" defaults ON: it's a reply to something the person
    # started, and almost always wanted. "Anything about services I use" defaults OFF:
    # nobody wants a message for every maintenance window on every service.
    _ensure_column(conn, "user_preferences", "notify_own_reports", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "user_preferences", "notify_service_events", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "user_preferences", "notify_requests", "INTEGER NOT NULL DEFAULT 1")
    # The three columns above are now legacy - kept (nothing is ever dropped here) but
    # read by nothing, replaced by one column per channel x event below, so a person can
    # ask for something by email without also getting it as a Discord DM (or vice
    # versa). Same defaults per event as the legacy columns had; the new
    # notify_discord_seerr_events category has no predecessor and is Discord-only.
    _new_pref_columns_existed = "notify_email_reports" in {
        row[1] for row in conn.execute("PRAGMA table_info(user_preferences)").fetchall()}
    _ensure_column(conn, "user_preferences", "notify_email_reports", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "user_preferences", "notify_email_requests", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "user_preferences", "notify_email_maintenance", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "user_preferences", "notify_discord_reports", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "user_preferences", "notify_discord_requests", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "user_preferences", "notify_discord_maintenance", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "user_preferences", "notify_discord_seerr_events", "INTEGER NOT NULL DEFAULT 1")
    if not _new_pref_columns_existed:
        # One-time: carry each existing user's combined choice into both of its new
        # per-channel columns, so splitting the setting doesn't silently reset anyone's
        # existing choice. Guarded on the columns not existing yet (checked above,
        # before _ensure_column added them) rather than on the legacy columns' current
        # values, so this can never re-fire and re-overwrite a later, deliberate change
        # to one of the new columns on a subsequent restart.
        conn.execute("UPDATE user_preferences SET notify_email_reports=notify_own_reports, "
                      "notify_discord_reports=notify_own_reports")
        conn.execute("UPDATE user_preferences SET notify_email_requests=notify_requests, "
                      "notify_discord_requests=notify_requests")
        conn.execute("UPDATE user_preferences SET notify_email_maintenance=notify_service_events, "
                      "notify_discord_maintenance=notify_service_events")
        conn.commit()
    # The linked Seerr account id, only ever set from a real Jellyfin<->Seerr link -
    # never guessed from a matching email or username. Empty means "not linked", which
    # is the fail-closed state.
    _ensure_column(conn, "user_preferences", "seerr_user_id", "TEXT NOT NULL DEFAULT ''")
    # "Don't ask me for contact details again." Set by skipping the post-sign-in prompt.
    _ensure_column(conn, "user_preferences", "contact_prompt_dismissed", "INTEGER NOT NULL DEFAULT 0")
    # Admin-authored announcements pushed by email - on by default like reports/
    # requests, unlike maintenance, since an announcement is something the admin chose
    # to say to everyone, not routine noise about one service.
    _ensure_column(conn, "user_preferences", "notify_email_announcements", "INTEGER NOT NULL DEFAULT 1")
    # Games Portal (a sibling project) delegates its own notifications through this
    # portal's /api/notify/user - see CLAUDE.md's "Cross-repo: gamesportal" section.
    # Its own columns rather than reusing notify_requests/notify_discord_requests:
    # those are Seerr's "something you requested" concept, and a user may want one
    # without the other. Off by default, same reasoning as notify_email_maintenance -
    # this is chatty by nature.
    _ensure_column(conn, "user_preferences", "notify_email_gamesportal", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "user_preferences", "notify_discord_gamesportal", "INTEGER NOT NULL DEFAULT 0")
    # The announcement display window. Empty on every pre-existing row, which is the
    # "no bound" sentinel, so an install upgrading into this shows exactly what it
    # showed before - nothing silently expires on upgrade.
    _ensure_column(conn, "announcements", "starts_at", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "announcements", "ends_at", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "integrations", "username", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "integrations", "password", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "problem_reports", "reporter_user", "TEXT NOT NULL DEFAULT ''")
    # Whether this portal lets the user sign in, independently of whether Jellyfin
    # does. On by default: users appear here by being synced from Jellyfin, and
    # having to individually approve each one would make the feature tedious for the
    # normal case. Needs _ensure_column rather than living in the CREATE TABLE above
    # because jellyfin_users already exists on any install running 1.7.0-rc.1.
    _ensure_column(conn, "jellyfin_users", "portal_allowed", "INTEGER NOT NULL DEFAULT 1")
    # Who filed a report, by Jellyfin's stable user id - reporter_user (the name) is
    # kept alongside it for *display*, because it has to stay readable for someone
    # later removed from Jellyfin entirely. The id is what "show me my reports" looks
    # up by, so renaming yourself in Jellyfin doesn't orphan your own report history.
    _ensure_column(conn, "problem_reports", "reporter_user_id", "TEXT NOT NULL DEFAULT ''")
    # The admin's reply, and whether the reporter has seen it yet.
    _ensure_column(conn, "problem_reports", "admin_reply", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "problem_reports", "replied_at", "TEXT")
    _ensure_column(conn, "problem_reports", "reply_seen", "INTEGER NOT NULL DEFAULT 0")
    # Set when an admin turns a report into an incident, so the reporter can be shown
    # what came of it. No FK constraint: _ensure_column can't add one to an existing
    # table, so a deleted incident is handled by the LEFT JOIN reading it instead.
    _ensure_column(conn, "problem_reports", "incident_id", "INTEGER")
    # An announcement's type (info/success/warning/critical), so its email is coloured
    # like the banner. '' for everything else - the event alone decides those.
    _ensure_column(conn, "notification_queue", "tone", "TEXT NOT NULL DEFAULT ''")
    # When a failed row may be tried again (NULL = now). See NOTIFICATION_RETRY_MINUTES.
    _ensure_column(conn, "notification_queue", "next_attempt_at", "TEXT")
    conn.commit()

    # Write-ahead logging. SQLite's default rollback journal takes a database-wide
    # exclusive lock for every write, and readers and writers block each other: while
    # the background health-check thread is writing a status update, every request
    # handler touching the database waits (up to the 5s busy timeout, then fails
    # outright with "database is locked"). On a busy host that is exactly what "the
    # portal stops responding under load" looks like - the production server
    # (waitress) only has a handful of request threads, and they all end up parked on
    # the same lock. Under WAL, readers never block the writer and the writer never
    # blocks readers.
    #
    # A persistent property of the database file, so setting it once here covers
    # every connection from then on. WAL needs real filesystem locking, which network
    # filesystems (SMB/NFS) don't provide - if this database lives on one, SQLite
    # refuses the switch and it stays on the old journal mode, which still works.
    try:
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            _logger.info("SQLite stayed in '%s' journal mode (WAL unavailable here)", mode)
    except sqlite3.Error:
        _logger.exception("Could not enable WAL journal mode")

    # Indexes. Every one of these backs a query that runs on a *public page load*,
    # not just an admin action, and every table below grows without bound. They're
    # created here rather than in the CREATE TABLE blocks above for the same reason
    # _ensure_column() exists: CREATE TABLE IF NOT EXISTS is a silent no-op on a
    # database that already exists, so an index declared inline would never appear on
    # any real user's database. CREATE INDEX IF NOT EXISTS, by contrast, applies to
    # both new and existing databases.
    #
    # status_history is the one that actually hurt: it gains a row per service per
    # check (a 120s interval and 15 services is ~324k rows a month), and
    # get_uptime_percentages() used to read a 30-day slice of it on every single
    # public page load. Unindexed, that was a full scan of the whole table per page.
    # The uptime figures now come from status_daily instead.
    for ddl in (
        # status_history has one index only, on checked_at: the retention prune and the
        # start-up top-up of status_daily both read a time range. Nothing reads it per
        # service any more - see _drop_retired_indexes() below.
        "CREATE INDEX IF NOT EXISTS idx_status_history_checked "
        "ON status_history (checked_at)",
        "CREATE INDEX IF NOT EXISTS idx_service_links_service ON service_links (service_id)",
        "CREATE INDEX IF NOT EXISTS idx_incident_updates_incident ON incident_updates (incident_id)",
        "CREATE INDEX IF NOT EXISTS idx_incident_services_incident ON incident_services (incident_id)",
        "CREATE INDEX IF NOT EXISTS idx_incident_services_service ON incident_services (service_id)",
        "CREATE INDEX IF NOT EXISTS idx_mw_services_window ON maintenance_window_services (window_id)",
        "CREATE INDEX IF NOT EXISTS idx_mw_services_service ON maintenance_window_services (service_id)",
        "CREATE INDEX IF NOT EXISTS idx_maintenance_updates_window ON maintenance_updates (window_id)",
        # What keeps a restart (or two overlapping runs of the task) from making an occurrence
        # twice: create_maintenance_window(schedule_id=...) is an INSERT OR IGNORE against it.
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_maintenance_windows_schedule "
        "ON maintenance_windows (schedule_id, starts_at) WHERE schedule_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_service_dependencies_service ON service_dependencies (service_id)",
        # What a machine-targeted maintenance window joins on, on every public page load.
        "CREATE INDEX IF NOT EXISTS idx_services_run_target ON services (run_target)",
        "CREATE INDEX IF NOT EXISTS idx_problem_reports_service ON problem_reports (service_id)",
        "CREATE INDEX IF NOT EXISTS idx_integrations_service ON integrations (service_id)",
        # get_open_auto_incident_for_service() runs every health-check cycle for every
        # down service, and incidents are never pruned - a flapping service adds one per
        # flap. Without this it scanned the whole table each time.
        "CREATE INDEX IF NOT EXISTS idx_incidents_service_auto "
        "ON incidents (service_id, auto_created, status)",
        # Login looks a user up by name, not by id (the id is what Jellyfin returns
        # *after* a successful authentication). Small table, but this is the one
        # query on the sign-in path, and an index costs nothing here.
        "CREATE INDEX IF NOT EXISTS idx_jellyfin_users_name_lower ON jellyfin_users (name_lower)",
        # Backs "show me my own reports" on the account page, which runs on every
        # visit by a signed-in user.
        "CREATE INDEX IF NOT EXISTS idx_problem_reports_reporter ON problem_reports (reporter_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_report_messages_report ON report_messages (report_id)",
        # The drain query is "unsent, oldest first", run every couple of minutes by the
        # delivery task - covered so it stays an index scan as the table grows.
        "CREATE INDEX IF NOT EXISTS idx_notification_queue_pending "
        "ON notification_queue (sent_at, created_at)",
    ):
        conn.execute(ddl)
    conn.commit()

    # One-time backfill (idempotent - re-running is a no-op once caught up): any
    # maintenance window/incident created before multi-service support has no rows
    # yet in the join tables above - seed one from its own existing single
    # service_id (+ pre_status/pre_manual_override for windows) so every read can go
    # through the join table uniformly, with no dual-path special-casing between
    # "old single-service row" and "new multi-service row".
    conn.execute("""
        INSERT INTO maintenance_window_services (window_id, service_id, pre_status, pre_manual_override)
        SELECT id, service_id, pre_status, pre_manual_override FROM maintenance_windows
        WHERE id NOT IN (SELECT DISTINCT window_id FROM maintenance_window_services)
          AND target IS NULL
    """)  # a machine window's service_id is only a placeholder, never an explicit pick
    conn.execute("""
        INSERT INTO incident_services (incident_id, service_id)
        SELECT id, service_id FROM incidents
        WHERE service_id IS NOT NULL AND id NOT IN (SELECT DISTINCT incident_id FROM incident_services)
    """)
    # Replies written before report_messages existed (1.7.0-rc.2/rc.3) live in the
    # single admin_reply column. Seed them as the first message of their thread so
    # nobody's existing conversation vanishes when they update. Idempotent via the
    # NOT IN guard, same shape as the two backfills above - safe to re-run on every
    # startup forever.
    conn.execute("""
        INSERT INTO report_messages (report_id, author, body, created_at, seen)
        SELECT id, 'admin', admin_reply, COALESCE(replied_at, created_at), reply_seen
        FROM problem_reports
        WHERE admin_reply != '' AND id NOT IN (SELECT DISTINCT report_id FROM report_messages)
    """)
    conn.commit()

    _backfill_status_daily(conn, is_new_install)
    _migrate_maintenance_off_services(conn)
    _clean_non_email_contacts(conn)
    _drop_retired_indexes(conn)

    # Seed defaults if empty
    if c.execute("SELECT COUNT(*) FROM info_page").fetchone()[0] == 0:
        c.execute("INSERT INTO info_page (id, content) VALUES (1, ?)",
                   ("Add practical info here (SMB access, VPN, contact...) from the admin panel.",))
        conn.commit()

    if c.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 0:
        seed = [
            ("Jellyfin", "Movie & TV streaming", "http://SERVER:8096", "🎬", "operational", 0, 1, "http://SERVER:8096/health", 0),
            ("SMB share", "Network file access", "smb://SERVER/share", "📁", "operational", 0, 0, "", 1),
        ]
        c.executemany("""
            INSERT INTO services (name, description, url, icon, status, manual_override, auto_check, check_url, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, seed)
        conn.commit()

    conn.close()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# "something@something, with no whitespace" - deliberately *permissive*, and the
# permissiveness is the point rather than laziness.
#
# This check is used to blank stored values (see _clean_non_email_contacts), so being
# too strict destroys data. An earlier draft required a dot in the domain, which would
# have silently deleted `admin@nas` or `root@localhost` - perfectly deliverable on the
# kind of home LAN this portal runs on, where a relay on the same machine is a normal
# setup. Requiring a dot buys nothing here anyway: the values this exists to catch are
# bare Jellyfin usernames ("zellowz_", "saint boboniolo"), which have no @ at all.
#
# It lives *here*, at the bottom of the import graph, because four layers need the one
# answer and db.py is the only module all of them already import: this file (cleaning
# stored values), integrations.py (refusing to cache a non-address), notifications.py
# (refusing to hand one to SMTP) and user_notify.py (treating one as "no address").
# Two copies of this would eventually disagree, and the disagreement would show up as
# mail that silently doesn't arrive.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")


def looks_like_email(value):
    """Whether `value` could be delivered to at all. Blank is False - "nothing here"
    and "something that isn't an address" are both "can't send", and every caller
    treats them identically."""
    return bool(value) and bool(EMAIL_RE.match(value.strip()))


def normalize_public_url(raw):
    """The portal's public address as the admin typed it -> `https://host[/path]` with
    no trailing slash, "" for blank, or None when it isn't an http(s) address with a
    host (the caller refuses it rather than storing something every link would break
    on). Query strings and fragments are dropped: links are built by appending a path."""
    value = (raw or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    try:
        parsed.port  # raises on "host:notaport" (what "javascript:alert(1)" becomes)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or any(
            c.isspace() or c in "<>\"'`" for c in value):
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc}{parsed.path}".rstrip("/")


def public_url():
    """The public address set on /admin/settings, or "" when unknown. Used to put links
    back to the portal in emails and Discord posts, which can't use relative links.
    Never raises: it is read on the health-check thread, through notify()."""
    try:
        return normalize_public_url(get_setting("public_url", "")) or ""
    except Exception:
        return ""


# The largest value an SQLite INTEGER holds. Anything parsed from outside that ends up
# bound into a query has to stay at or under it, or the query raises OverflowError.
MAX_SQLITE_INT = 2**63 - 1
# 19 digits reach past MAX_SQLITE_INT; anything longer is clamped without calling
# int() at all, which past 4300 digits raises rather than parses.
_MAX_INT_DIGITS = 19


def parse_int(raw, default=None, minimum=0, maximum=MAX_SQLITE_INT):
    """`raw` as an int when it is a plain run of ASCII digits, clamped to
    [minimum, maximum]; `default` for anything else - None, blank, a sign, a decimal
    point, letters.

    The one parser for numeric settings and query parameters, because the pattern it
    replaces - `int(raw) if raw.isdigit() else default` - was a real 500:
    str.isdigit() also accepts superscripts and other Unicode digits ("²") that int()
    then rejects, and any length at all, which overflows SQLite. Lives here, like
    looks_like_email(), because db.py is the one module every settings reader imports.

    Clamping rather than rejecting means an absurdly large value behaves like the
    largest one allowed. A caller for whom 0 means something different from "the
    minimum" (a retention period, say) checks for it itself rather than clamping."""
    text = str(raw).strip() if raw is not None else ""
    if not text or not text.isascii() or not text.isdigit():
        return default
    digits = text.lstrip("0") or "0"
    value = int(digits) if len(digits) <= _MAX_INT_DIGITS else maximum
    return max(minimum, min(maximum, value))


# ---------- Services ----------
# Maintenance is derived at read time, never stored in services.status. A service is
# in maintenance while at least one window covering it is in progress (applied=1,
# ended=0 - the same test the public "In progress" badge, the device API and the
# Discord bot use for the window itself, so a card and its window can't disagree).
# Every row list_services()/get_service() return therefore carries:
#
#   status          'maintenance' while covered, else the stored status - what every
#                   visitor-facing reader (public page, /api/status, device API,
#                   Discord, kiosk) shows, unchanged from before.
#   checked_status  the stored status: the last check's result, or what the admin set
#                   by hand. The health loop and the admin service form read this one.
#   in_maintenance  True while covered.
#
# Before 2.1.1 a window wrote 'maintenance' + manual_override=1 into the row and put
# a snapshot back when it ended. Two overlapping windows snapshotted each other and
# left the service stuck in maintenance for good, and an integration still opened an
# incident during a window (docs/HISTORY.md -> "Maintenance that still opened an
# incident"). Nothing is written to a service by a window any more, so there is
# nothing to restore and nothing to get out of step.
#
# What a window covers is the services it names (maintenance_window_services) plus,
# when it has a machine target, every service mapped onto that machine
# (services.run_target). That second half is resolved here, at read time, so a service
# mapped onto the VM after the window was created is covered too. This is the only
# definition of coverage; every reader goes through it.
#
#   target 'vm:X'  -> services with run_target 'vm:X'.
#   target 'host'  -> services with run_target 'host', and (include_vms) every service
#                     mapped to a VM: Hyper-V VMs are detected from the portal's own
#                     host, so they really do run on it.
#   target NULL    -> no machine. A service with run_target '' is never covered by a
#                     machine, whatever the target: the "<> ''" guard is not redundant
#                     with "target is never ''".
def _machine_match_sql(target, include_vms):
    """The condition "service s runs on the machine `target` names", with `target` and
    `include_vms` given as SQL expressions (a column, or a named parameter)."""
    return f"""s.run_target <> '' AND (
        ({target} = 'host' AND (s.run_target = 'host'
                                OR ({include_vms} = 1 AND s.run_target LIKE 'vm:_%')))
        OR ({target} LIKE 'vm:_%' AND s.run_target = {target}))"""


# Columns: window_id, service_id, explicit (1 = named in the join table).
_WINDOW_COVERAGE_SQL = f"""
    SELECT window_id, service_id, 1 AS explicit FROM maintenance_window_services
    UNION
    SELECT w.id, s.id, 0 FROM maintenance_windows w
    JOIN services s ON {_machine_match_sql("w.target", "w.include_vms")}
"""

_ACTIVE_MAINTENANCE_SQL = f"""
    SELECT DISTINCT c.service_id FROM ({_WINDOW_COVERAGE_SQL}) c
    JOIN maintenance_windows w ON w.id = c.window_id
    WHERE w.applied = 1 AND w.ended = 0
"""


def _impacted_by_maintenance(conn, services, covered):
    """{service_id: [names]} for the services that are not in maintenance themselves but
    depend - directly or through other services - on one that is, the names being those
    in-maintenance services in sort order. Display only: it feeds a pill on the public
    card, and never a status, an incident, or the health loop.

    A breadth-first walk of service_dependencies (service_id depends on depends_on_id)
    from each service, with a visited set so a dependency cycle ends. The edges are one
    query, and nothing at all is read while no window is in progress - the common case."""
    if not covered:
        return {}
    deps = {}
    for service_id, depends_on_id in conn.execute(
            "SELECT service_id, depends_on_id FROM service_dependencies").fetchall():
        deps.setdefault(service_id, []).append(depends_on_id)
    order = {r[0]: (r[2], r[0], r[1]) for r in conn.execute(
        f"SELECT id, name, sort_order FROM services WHERE id IN ({','.join('?' * len(covered))})",
        list(covered)).fetchall()}
    impacted = {}
    for s in services:
        if s["id"] in covered or s["id"] not in deps:
            continue
        seen, queue, reached = {s["id"]}, list(deps[s["id"]]), set()
        while queue:
            node = queue.pop(0)
            if node in seen:
                continue
            seen.add(node)
            if node in covered:
                reached.add(node)
            queue.extend(deps.get(node, ()))
        if reached:
            impacted[s["id"]] = [order[i][2] for i in sorted(reached, key=lambda i: order[i][:2])]
    return impacted


def _with_maintenance(conn, rows):
    """Turns service rows into dicts carrying the derived maintenance state (see the
    comment above). One query for the whole list, plus one for the dependency edges
    while a window is in progress."""
    services = [dict(r) for r in rows]
    if not services:
        return services
    covered = {r[0] for r in conn.execute(_ACTIVE_MAINTENANCE_SQL).fetchall()}
    impacted = _impacted_by_maintenance(conn, services, covered)
    for s in services:
        s["checked_status"] = s["status"]
        s["in_maintenance"] = s["id"] in covered
        if s["in_maintenance"]:
            s["status"] = "maintenance"
        # What a dependency's maintenance may do to this one: shown, never acted on.
        s["impacted_by"] = impacted.get(s["id"], [])
        s["impacted_by_maintenance"] = bool(s["impacted_by"])
    return services


def services_in_maintenance():
    """The ids of every service an in-progress window covers right now."""
    conn = get_db()
    ids = {r[0] for r in conn.execute(_ACTIVE_MAINTENANCE_SQL).fetchall()}
    conn.close()
    return ids


def list_services():
    conn = get_db()
    rows = conn.execute("SELECT * FROM services ORDER BY sort_order, id").fetchall()
    services = _with_maintenance(conn, rows)
    conn.close()
    return services


def get_service(service_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM services WHERE id = ?", (service_id,)).fetchone()
    services = _with_maintenance(conn, [row] if row else [])
    conn.close()
    return services[0] if services else None


def _slow_threshold_ms(data):
    raw = str(data.get("slow_threshold_ms") or "").strip()
    return int(raw) if raw else None


API_HEALTH_MODES = ("off", "degrade", "down")


CHECK_TYPES = ("http", "tcp")


def _check_type(data):
    kind = data.get("check_type", "http")
    return kind if kind in CHECK_TYPES else "http"


def _api_health_mode(data):
    mode = data.get("api_health_mode", "off")
    return mode if mode in API_HEALTH_MODES else "off"


def list_service_groups():
    """Every group name some service uses, alphabetical ignoring case - what the service
    forms offer as the existing groups. Derived from the services themselves rather than
    kept in a table of its own: a group exists exactly as long as a service is in it, so
    there is nothing to create, rename or clean up separately."""
    conn = get_db()
    rows = conn.execute(
        "SELECT group_name FROM services WHERE TRIM(group_name) != '' GROUP BY group_name").fetchall()
    conn.close()
    return sorted((r["group_name"] for r in rows), key=lambda name: (name.casefold(), name))


def _canonical_group_name(conn, raw, exclude_service_id=None):
    """The group name to store for what somebody typed or picked.

    Grouping on the public page is an exact string comparison, so "media" and "Media" used to
    be two different headings. A name that matches an existing group ignoring case (and
    stray spaces) therefore takes that group's spelling - the most used one if there are
    several. The service being edited is left out of the lookup, otherwise a group could
    never have its capitals corrected: its only member would always match itself."""
    name = " ".join(str(raw or "").split())
    if not name:
        return ""
    query = "SELECT group_name, COUNT(*) AS members FROM services WHERE group_name != ''"
    params = []
    if exclude_service_id is not None:
        query += " AND id != ?"
        params.append(exclude_service_id)
    rows = conn.execute(query + " GROUP BY group_name", params).fetchall()
    same = [r for r in rows if r["group_name"].casefold() == name.casefold()]
    if not same:
        return name
    return sorted(same, key=lambda r: (-r["members"], r["group_name"]))[0]["group_name"]


def create_service(data):
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO services (name, description, url, icon, status, manual_override, auto_check, check_url, sort_order, group_name, auto_incident, slow_threshold_ms, startup_grace_seconds, retry_count, retry_interval_seconds, ignore_in_overall_status, api_health_mode, show_report_button, run_target, show_run_target_public, show_dependencies_public, check_type)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (data["name"], data.get("description", ""), data.get("url", ""), data.get("icon", "⚙"),
          data.get("status", "operational"), int(data.get("manual_override", 0)),
          int(data.get("auto_check", 0)), data.get("check_url", ""), int(data.get("sort_order", 0)),
          _canonical_group_name(conn, data.get("group_name")), int(data.get("auto_incident", 1)),
          _slow_threshold_ms(data), int(data.get("startup_grace_seconds") or 0),
          int(data.get("retry_count") or 0), int(data.get("retry_interval_seconds") or 5),
          int(data.get("ignore_in_overall_status", 0)), _api_health_mode(data),
          int(data.get("show_report_button", 1)), data.get("run_target", "").strip(),
          int(data.get("show_run_target_public", 0)), int(data.get("show_dependencies_public", 0)),
          _check_type(data)))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def update_service(service_id, data):
    conn = get_db()
    conn.execute("""
        UPDATE services SET name=?, description=?, url=?, icon=?, status=?, manual_override=?,
        auto_check=?, check_url=?, sort_order=?, group_name=?, auto_incident=?,
        slow_threshold_ms=?, startup_grace_seconds=?, retry_count=?, retry_interval_seconds=?,
        ignore_in_overall_status=?, api_health_mode=?, show_report_button=?, run_target=?,
        show_run_target_public=?, show_dependencies_public=?, check_type=? WHERE id=?
    """, (data["name"], data.get("description", ""), data["url"], data.get("icon", "⚙"),
          data.get("status", "operational"), int(data.get("manual_override", 0)),
          int(data.get("auto_check", 0)), data.get("check_url", ""),
          int(data.get("sort_order", 0)), _canonical_group_name(conn, data.get("group_name"), service_id),
          int(data.get("auto_incident", 1)), _slow_threshold_ms(data),
          int(data.get("startup_grace_seconds") or 0), int(data.get("retry_count") or 0),
          int(data.get("retry_interval_seconds") or 5), int(data.get("ignore_in_overall_status", 0)),
          _api_health_mode(data), int(data.get("show_report_button", 1)),
          data.get("run_target", "").strip(), int(data.get("show_run_target_public", 0)),
          int(data.get("show_dependencies_public", 0)), _check_type(data), service_id))
    conn.commit()
    conn.close()


def update_service_status_from_check(service_id, status, response_ms):
    conn = get_db()
    conn.execute("""
        UPDATE services SET status=?, response_ms=?, last_checked=?
        WHERE id=? AND manual_override=0
    """, (status, response_ms, now_iso(), service_id))
    conn.commit()
    conn.close()


def record_check_result(service_id, status, response_ms, in_maintenance=False):
    """One health-check result: the service's current state and its history row in a
    single transaction, so a crash cannot leave one without the other. Same rules as
    update_service_status_from_check() (manual_override services keep their state)
    plus record_status_history() (the history row is written regardless).

    in_maintenance: the service row still gets the real result (the admin side shows
    it), but the history row is recorded as 'maintenance', which the uptime figures
    leave out - planned work must not count as an outage. Before 2.1.1 no check ran
    during a window at all, so those days simply had fewer checks."""
    conn = get_db()
    now = now_iso()
    history_status = "maintenance" if in_maintenance else status
    with conn:
        conn.execute("""
            UPDATE services SET status=?, response_ms=?, last_checked=?
            WHERE id=? AND manual_override=0
        """, (status, response_ms, now, service_id))
        conn.execute("""
            INSERT INTO status_history (service_id, status, response_ms, checked_at) VALUES (?, ?, ?, ?)
        """, (service_id, history_status, response_ms, now))
        _add_to_daily(conn, service_id, history_status, response_ms, now)
    conn.close()


def delete_service(service_id):
    conn = get_db()
    # Explicit, rather than relying solely on the FK's ON DELETE SET NULL - a database
    # that got the integrations.service_id column via _ensure_column() (i.e. it existed
    # before that column did) never had that FK constraint defined in the first place.
    conn.execute("UPDATE integrations SET service_id=NULL WHERE service_id=?", (service_id,))
    # maintenance_windows.service_id cascades. For a machine window it is only the
    # legacy "always a real service" placeholder (see _legacy_service_id()), so deleting
    # that one service must not delete the whole window: point it at another service.
    # Only when none is left does the cascade take the window with it.
    other = conn.execute("SELECT id FROM services WHERE id<>? ORDER BY sort_order, id LIMIT 1",
                         (service_id,)).fetchone()
    if other:
        conn.execute("UPDATE maintenance_windows SET service_id=? WHERE service_id=? "
                     "AND target IS NOT NULL", (other[0], service_id))
    conn.execute("DELETE FROM services WHERE id=?", (service_id,))
    conn.execute("DELETE FROM settings WHERE key IN (?, ?)",
                 (f"tls_alert_state:{service_id}", f"tls_expiry:{service_id}"))
    conn.commit()
    conn.close()


# ---------- Announcements ----------
# An announcement can carry an optional display window (starts_at/ends_at, '' for
# "no bound"). Whether it is currently showing is decided at *read* time, by
# list_active_announcements() below, and never by a background job flipping a stored
# flag. Three reasons that is the right shape here, and they're worth keeping:
#
#   - There is nothing to fall out of sync. A window that opened or closed while the
#     portal was down needs no catching up, because nothing was ever recorded.
#   - Extending an expired announcement brings it straight back. With a flag, the
#     admin would have to remember to switch it on again, and "expired" would be
#     indistinguishable from "an admin turned this off".
#   - It costs no new scheduled task. The scheduler exists (see CLAUDE.md) but a job
#     whose entire output is derivable from two timestamps is a job worth not having.
#
# The comparison is a plain string one against now_iso(). That works because both
# sides are zero-padded ISO-8601 starting with the year, so lexicographic order is
# chronological order - the same reason process_maintenance_windows() can do it. A
# datetime-local field submits "2026-09-05T18:20" (no seconds, no offset), which
# compares correctly against a fuller "2026-09-05T18:20:00.123456+00:00": they agree
# character for character up to the minute, and the shorter string then sorts first,
# which is what "that minute has started" should mean.
def list_announcements(limit=None):
    """Every announcement, whatever its window. This is the *admin's* view - the
    announcements page has to show a scheduled or expired one so it can be edited.
    Anything public-facing wants list_active_announcements() instead."""
    conn = get_db()
    q = "SELECT * FROM announcements ORDER BY pinned DESC, created_at DESC"
    if limit:
        q += f" LIMIT {int(limit)}"
    rows = conn.execute(q).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def list_active_announcements(limit=None, now=None):
    """The announcements that should be visible right now - what every public-facing
    caller wants (the status page, /api/status, the RSS feed, the Discord bot's embed
    and the kiosk display).

    An empty starts_at/ends_at means that end of the window is unbounded, so an
    announcement with neither is always active. That is the state every row written
    before this feature existed is in, and the state a new one gets unless the admin
    says otherwise."""
    now = now or now_iso()
    conn = get_db()
    q = """
        SELECT * FROM announcements
        WHERE (starts_at = '' OR starts_at <= ?)
          AND (ends_at = '' OR ends_at > ?)
        ORDER BY pinned DESC, created_at DESC
    """
    if limit:
        q += f" LIMIT {int(limit)}"
    rows = conn.execute(q, (now, now)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def announcement_window_state(announcement, now=None):
    """'scheduled' | 'showing' | 'expired' - for the admin list, which shows every
    announcement and has to say which of those each one is. Derived from the same two
    fields the query above filters on, so the label and the behaviour cannot disagree."""
    now = now or now_iso()
    starts_at = announcement.get("starts_at") or ""
    ends_at = announcement.get("ends_at") or ""
    if starts_at and starts_at > now:
        return "scheduled"
    if ends_at and ends_at <= now:
        return "expired"
    return "showing"


def get_announcement(aid):
    conn = get_db()
    row = conn.execute("SELECT * FROM announcements WHERE id=?", (aid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _window_value(raw):
    """A datetime-local field submits '' when left blank, which is the "no bound"
    sentinel - so a missing key and an empty one must land on the same value. Stored
    exactly as submitted ("2026-09-05T18:20"), like maintenance windows, because that
    string compares correctly against now_iso() (see the block comment above)."""
    return (raw or "").strip()


def create_announcement(data):
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO announcements (title, message, type, pinned, created_at, starts_at, ends_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (data["title"], data["message"], data.get("type", "info"),
          int(data.get("pinned", 0)), now_iso(),
          _window_value(data.get("starts_at")), _window_value(data.get("ends_at"))))
    conn.commit()
    aid = cur.lastrowid
    conn.close()
    return aid


def update_announcement(aid, data):
    conn = get_db()
    conn.execute("""
        UPDATE announcements SET title=?, message=?, type=?, pinned=?, starts_at=?, ends_at=?
        WHERE id=?
    """, (data["title"], data["message"], data.get("type", "info"),
          int(data.get("pinned", 0)),
          _window_value(data.get("starts_at")), _window_value(data.get("ends_at")), aid))
    conn.commit()
    conn.close()


def delete_announcement(aid):
    conn = get_db()
    conn.execute("DELETE FROM announcements WHERE id=?", (aid,))
    conn.commit()
    conn.close()


# ---------- Announcement send history (see routes/admin_content.py's admin_announcement_send()) ----------
def record_announcement_send(announcement_id, title, channels, recipient_count=0):
    """One row per send. discord_detail starts blank and is filled in later by
    set_announcement_send_detail() once the background Discord post finishes - the
    row is written immediately (before that result is known) so the history page
    reflects the send even while Discord is still in flight."""
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO announcement_sends (announcement_id, title, channels, recipient_count, sent_at)
        VALUES (?, ?, ?, ?, ?)
    """, (announcement_id, title, channels, recipient_count, now_iso()))
    conn.commit()
    send_id = cur.lastrowid
    conn.close()
    return send_id


def set_announcement_send_detail(send_id, discord_detail):
    conn = get_db()
    conn.execute("UPDATE announcement_sends SET discord_detail=? WHERE id=?", (discord_detail, send_id))
    conn.commit()
    conn.close()


def list_announcement_sends(limit=20):
    conn = get_db()
    rows = conn.execute("SELECT * FROM announcement_sends ORDER BY sent_at DESC LIMIT ?",
                         (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------- Incidents ----------
def _get_incident_services(incident_id):
    conn = get_db()
    rows = conn.execute("""
        SELECT s.id, s.name FROM incident_services isv
        JOIN services s ON s.id = isv.service_id
        WHERE isv.incident_id=? ORDER BY s.sort_order, s.id
    """, (incident_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _get_incident_services_for_incidents(incident_ids):
    """{incident_id: [{"id", "name"}, ...]} for every id in incident_ids, in the same
    per-incident order _get_incident_services() returns - one grouped query instead
    of one per incident. Written for _attach_incident_services() below, called by
    every list_incidents() caller (the public page, /api/status, /api/incidents/more)
    on every hit."""
    incident_ids = list(incident_ids)
    result = {iid: [] for iid in incident_ids}
    if not incident_ids:
        return result
    conn = get_db()
    placeholders = ",".join("?" * len(incident_ids))
    rows = conn.execute(f"""
        SELECT isv.incident_id AS incident_id, s.id AS id, s.name AS name
        FROM incident_services isv
        JOIN services s ON s.id = isv.service_id
        WHERE isv.incident_id IN ({placeholders})
        ORDER BY isv.incident_id, s.sort_order, s.id
    """, incident_ids).fetchall()
    conn.close()
    for r in rows:
        result[r["incident_id"]].append({"id": r["id"], "name": r["name"]})
    return result


def _attach_incident_services(incidents):
    grouped = _get_incident_services_for_incidents([i["id"] for i in incidents])
    for i in incidents:
        i["services"] = grouped[i["id"]]
        i["service_names"] = ", ".join(s["name"] for s in i["services"])
    return incidents


def list_incidents(limit=None, exclude_ids=None, max_age_days=None, open_only=False):
    """open_only keeps just the unresolved ones (resolved_at IS NULL). It exists for
    callers that must not miss an old open incident behind newer resolved ones - taking
    the newest N and filtering afterwards would do exactly that.

    max_age_days never hides a still-open incident (resolved_at IS NULL)
    regardless of how long it's been going on - only a *resolved* incident's own
    age counts toward the cutoff, since an ongoing problem shouldn't disappear
    from the public page just because it started a while ago.

    exclude_ids drives "load more" pagination (see routes/api.py's api_incidents_more()):
    the client sends the ids it is already displaying, and this returns the next
    page of whatever is left, newest-first, with no age filter applied. That is
    deliberately NOT a positional OFFSET and NOT an id cursor, both of which were
    tried first and both of which lost or duplicated data (2026-08-10):

    - An OFFSET counted against the *age-filtered* initial query doesn't line up
      with an *unfiltered* continuation of it, so it skipped straight past the
      very items "load more" exists to reveal.
    - An `id < cursor` cursor can't express "everything not already shown" when
      the initial view is filtered: the shown ids can have gaps in id-space (a
      still-open old incident sits at a lower id than a newer resolved-and-hidden
      one), so seeding from the oldest shown id silently skipped anything hidden
      inside that gap, while seeding from the newest shown id re-returned every
      already-visible item below it - which is what made "Load more" append the
      whole list again on every click.

    Excluding the ids the client already has is the only one of the three that is
    simultaneously gap-free and duplicate-free, because it states the real intent
    directly ("give me what I'm not already showing") instead of approximating it
    with a position. Ordering by id DESC is equivalent to started_at DESC here and
    avoids timestamp-string-comparison ambiguity - safe because create_incident()
    always stamps started_at with now_iso() at insert time, never backdated
    (unlike maintenance windows, which can be)."""
    conn = get_db()
    q = "SELECT * FROM incidents"
    conditions = []
    params = []
    if open_only:
        conditions.append("resolved_at IS NULL")
    if max_age_days:
        conditions.append("(resolved_at IS NULL OR resolved_at >= datetime('now', ?))")
        params.append(f"-{int(max_age_days)} days")
    if exclude_ids:
        ids = [int(i) for i in exclude_ids]
        conditions.append(f"id NOT IN ({','.join('?' * len(ids))})")
        params.extend(ids)
    if conditions:
        q += " WHERE " + " AND ".join(conditions)
    q += " ORDER BY id DESC"
    if limit:
        q += f" LIMIT {int(limit)}"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return _attach_incident_services([dict(r) for r in rows])


def count_open_incidents():
    conn = get_db()
    count = conn.execute("SELECT COUNT(*) FROM incidents WHERE resolved_at IS NULL").fetchone()[0]
    conn.close()
    return count


def get_incident(iid):
    conn = get_db()
    row = conn.execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone()
    conn.close()
    if not row:
        return None
    incident = dict(row)
    incident["services"] = _get_incident_services(iid)
    incident["service_names"] = ", ".join(s["name"] for s in incident["services"])
    return incident


def _replace_incident_services(conn, incident_id, service_ids):
    conn.execute("DELETE FROM incident_services WHERE incident_id=?", (incident_id,))
    seen = []
    for sid in service_ids:
        sid = int(sid)
        if sid not in seen:
            seen.append(sid)
    conn.executemany("INSERT INTO incident_services (incident_id, service_id) VALUES (?, ?)",
                      [(incident_id, sid) for sid in seen])
    return seen


def create_incident(data, service_ids=None):
    """service_ids: explicit list of service ids for a multi-service incident. Falls
    back to the single data['service_id'] (or none) when omitted, so existing
    single-service callers/tests keep working unchanged."""
    if service_ids is None:
        service_ids = [data["service_id"]] if data.get("service_id") else []
    conn = get_db()
    primary_id = int(service_ids[0]) if service_ids else None
    cur = conn.execute("""
        INSERT INTO incidents (service_id, title, description, status, started_at)
        VALUES (?, ?, ?, ?, ?)
    """, (primary_id, data["title"], data.get("description", ""),
          data.get("status", "investigating"), now_iso()))
    new_id = cur.lastrowid
    if service_ids:
        _replace_incident_services(conn, new_id, service_ids)
    conn.commit()
    conn.close()
    return new_id


def update_incident(iid, data, service_ids=None):
    """service_ids left as None (the default) means "leave the associated services
    alone" - used by callers that only ever change status (posting a timeline
    update, the auto-incident lifecycle marking something resolved), which have no
    business touching which services an incident covers."""
    conn = get_db()
    resolved_at = now_iso() if data.get("status") == "resolved" else None
    if service_ids is not None:
        seen = _replace_incident_services(conn, iid, service_ids)
        primary_id = seen[0] if seen else None
    else:
        primary_id = data.get("service_id") or None
    conn.execute("""
        UPDATE incidents SET service_id=?, title=?, description=?, status=?,
        resolved_at=COALESCE(?, resolved_at) WHERE id=?
    """, (primary_id, data["title"], data.get("description", ""),
          data.get("status", "investigating"), resolved_at, iid))
    conn.commit()
    conn.close()


def delete_incident(iid):
    conn = get_db()
    conn.execute("DELETE FROM incidents WHERE id=?", (iid,))
    conn.commit()
    conn.close()


def create_auto_incident(service_id, title, status):
    """Opens an incident from the health checker (not the admin form) — flagged
    auto_created so the recovery path only ever auto-resolves incidents it opened itself.
    Always exactly one service (the one whose check failed), unlike the admin-created,
    optionally-multi-service incidents above - still populates incident_services so
    every incident's service(s) can be read the same uniform way regardless of origin."""
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO incidents (service_id, title, description, status, started_at, auto_created)
        VALUES (?, ?, '', ?, ?, 1)
    """, (service_id, title, status, now_iso()))
    incident_id = cur.lastrowid
    conn.execute("INSERT INTO incident_services (incident_id, service_id) VALUES (?, ?)",
                 (incident_id, service_id))
    conn.commit()
    conn.close()
    return incident_id


def get_open_auto_incident_for_service(service_id):
    conn = get_db()
    row = conn.execute("""
        SELECT * FROM incidents WHERE service_id=? AND auto_created=1 AND status != 'resolved'
        ORDER BY started_at DESC LIMIT 1
    """, (service_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


# ---------- Incident updates (per-incident timeline) ----------
def list_incident_updates(incident_id):
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM incident_updates WHERE incident_id=? ORDER BY created_at DESC, id DESC
    """, (incident_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def list_incident_updates_for_incidents(incident_ids):
    """{incident_id: [updates...]} for every id in incident_ids, in the same
    per-incident order (created_at DESC, id DESC) list_incident_updates() returns -
    one grouped query instead of one per incident. Written for app._enrich_incidents(),
    called by every list_incidents() caller on every hit."""
    incident_ids = list(incident_ids)
    result = {iid: [] for iid in incident_ids}
    if not incident_ids:
        return result
    conn = get_db()
    placeholders = ",".join("?" * len(incident_ids))
    rows = conn.execute(f"""
        SELECT * FROM incident_updates WHERE incident_id IN ({placeholders})
        ORDER BY incident_id, created_at DESC, id DESC
    """, incident_ids).fetchall()
    conn.close()
    for r in rows:
        result[r["incident_id"]].append(dict(r))
    return result


def create_incident_update(incident_id, message, status):
    conn = get_db()
    conn.execute("""
        INSERT INTO incident_updates (incident_id, message, status, created_at)
        VALUES (?, ?, ?, ?)
    """, (incident_id, message, status, now_iso()))
    conn.commit()
    conn.close()


# ---------- Service links (multiple access URLs per service) ----------
def list_service_links(service_id):
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM service_links WHERE service_id=? ORDER BY sort_order, id
    """, (service_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def list_service_links_for_services(service_ids):
    """{service_id: [links...]} for every id in service_ids, in the same per-service
    order list_service_links() returns - one grouped query instead of one per
    service. Written for app._enrich_services(), which used to call
    list_service_links() once per service on every public page load (measured: 19
    of the ~114 SQLite connections a single '/' render made, for 17 services)."""
    service_ids = list(service_ids)
    result = {sid: [] for sid in service_ids}
    if not service_ids:
        return result
    conn = get_db()
    placeholders = ",".join("?" * len(service_ids))
    rows = conn.execute(f"""
        SELECT * FROM service_links WHERE service_id IN ({placeholders})
        ORDER BY service_id, sort_order, id
    """, service_ids).fetchall()
    conn.close()
    for r in rows:
        result[r["service_id"]].append(dict(r))
    return result


def replace_service_links(service_id, links):
    """Replaces the full set of links for a service in one go — the admin form posts
    the whole label/url list at once rather than editing rows individually."""
    conn = get_db()
    conn.execute("DELETE FROM service_links WHERE service_id=?", (service_id,))
    conn.executemany("""
        INSERT INTO service_links (service_id, label, url, sort_order) VALUES (?, ?, ?, ?)
    """, [(service_id, label, url, i) for i, (label, url) in enumerate(links)])
    conn.commit()
    conn.close()


def get_service_dependencies(service_id):
    """Ids of the services this one directly depends on (not transitive)."""
    conn = get_db()
    rows = conn.execute(
        "SELECT depends_on_id FROM service_dependencies WHERE service_id=?", (service_id,)
    ).fetchall()
    conn.close()
    return [r["depends_on_id"] for r in rows]


def list_dependencies_for_services(service_ids):
    """{service_id: [depends_on_id, ...]} for every id in service_ids, in the same
    per-service order get_service_dependencies() returns (ascending depends_on_id, the
    primary key's order) - one grouped query instead of one per service, for
    app._enrich_services() on every public page load."""
    service_ids = list(service_ids)
    result = {sid: [] for sid in service_ids}
    if not service_ids:
        return result
    conn = get_db()
    placeholders = ",".join("?" * len(service_ids))
    rows = conn.execute(f"""
        SELECT service_id, depends_on_id FROM service_dependencies
        WHERE service_id IN ({placeholders}) ORDER BY service_id, depends_on_id
    """, service_ids).fetchall()
    conn.close()
    for r in rows:
        result[r["service_id"]].append(r["depends_on_id"])
    return result


def set_service_dependencies(service_id, depends_on_ids):
    """Replaces the full dependency set for a service in one go, same pattern as
    replace_service_links(). A service can't depend on itself - filtered out here
    as a server-side backstop even though the admin form's checkbox list already
    excludes the service being edited from its own options."""
    depends_on_ids = [i for i in depends_on_ids if i != service_id]
    conn = get_db()
    conn.execute("DELETE FROM service_dependencies WHERE service_id=?", (service_id,))
    conn.executemany(
        "INSERT INTO service_dependencies (service_id, depends_on_id) VALUES (?, ?)",
        [(service_id, dep_id) for dep_id in depends_on_ids]
    )
    conn.commit()
    conn.close()


# ---------- Status history (append-only; powers the uptime %) ----------
def _add_to_daily(conn, service_id, status, response_ms, checked_at):
    """Counts one check into its service's status_daily row for the UTC day of
    `checked_at`, in the caller's transaction - the same one that writes the
    status_history row, so the two never disagree. In the UPDATE branch every bare
    column name is the row's value before this check, which is what the running
    average needs."""
    has_ms = response_ms is not None
    conn.execute("""
        INSERT INTO status_daily (service_id, day, checks, down_checks, maintenance_checks,
                                  avg_response_ms, response_samples)
        VALUES (?, ?, 1, ?, ?, ?, ?)
        ON CONFLICT (service_id, day) DO UPDATE SET
            checks = checks + 1,
            down_checks = down_checks + excluded.down_checks,
            maintenance_checks = maintenance_checks + excluded.maintenance_checks,
            avg_response_ms = CASE WHEN excluded.response_samples = 0 THEN avg_response_ms
                ELSE (COALESCE(avg_response_ms, 0) * response_samples + excluded.avg_response_ms)
                     / (response_samples + 1) END,
            response_samples = response_samples + excluded.response_samples
    """, (service_id, checked_at[:10], int(status == "down"), int(status == "maintenance"),
          response_ms if has_ms else None, int(has_ms)))


def record_status_history(service_id, status, response_ms):
    conn = get_db()
    now = now_iso()
    with conn:
        conn.execute("""
            INSERT INTO status_history (service_id, status, response_ms, checked_at) VALUES (?, ?, ?, ?)
        """, (service_id, status, response_ms, now))
        _add_to_daily(conn, service_id, status, response_ms, now)
    conn.close()


UPTIME_WINDOW_DAYS = 30


def _uptime_first_day(days):
    """The first UTC day of a `days`-day uptime window that ends today: 30 days means
    today and the 29 before it. A window of whole days, because that is what
    status_daily holds - the old per-check query started exactly 30*24h ago, so the
    two differ only by the part of the 31st day back that it used to include."""
    return (datetime.now(timezone.utc).date() - timedelta(days=days - 1)).isoformat()


def _uptime_from_counts(checks, down, maintenance):
    counted = (checks or 0) - (maintenance or 0)
    if counted <= 0:
        return None
    return round((counted - (down or 0)) / counted * 100, 1)


def get_uptime_percentages(days=UPTIME_WINDOW_DAYS):
    """{service_id: percentage} for every service that has checks in the window -
    the share of recorded checks that were NOT 'down'. Checks logged while the
    service was in 'maintenance' are excluded entirely (planned maintenance
    shouldn't count against uptime). A service with no counted check in the window
    is simply absent from the dict, which callers render as "no data" - same meaning
    as the None that get_uptime_percentage() returns for one service.

    Read from status_daily (one row per service per day, at most 365 kept), not from
    status_history: this runs on every public page load and every /api/status hit,
    and summing a few hundred daily rows costs the same whatever the check interval
    or the detail retention. It used to count status_history itself, which grew with
    the table."""
    conn = get_db()
    rows = conn.execute("""
        SELECT service_id, SUM(checks) AS checks, SUM(down_checks) AS down,
               SUM(maintenance_checks) AS maintenance
        FROM status_daily WHERE day >= ?
        GROUP BY service_id
    """, (_uptime_first_day(days),)).fetchall()
    conn.close()
    result = {}
    for r in rows:
        value = _uptime_from_counts(r["checks"], r["down"], r["maintenance"])
        if value is not None:
            result[r["service_id"]] = value
    return result


def get_uptime_percentage(service_id, days=UPTIME_WINDOW_DAYS):
    """Single-service form of get_uptime_percentages(). Returns None if there's no
    history yet (e.g. a service with auto-check off, which is never checked). Kept
    for callers that only need one service; anything iterating over every service
    should use the grouped version instead."""
    conn = get_db()
    row = conn.execute("""
        SELECT SUM(checks) AS checks, SUM(down_checks) AS down,
               SUM(maintenance_checks) AS maintenance
        FROM status_daily WHERE service_id=? AND day >= ?
    """, (service_id, _uptime_first_day(days))).fetchone()
    conn.close()
    return _uptime_from_counts(row["checks"], row["down"], row["maintenance"]) if row else None


UPTIME_STRIP_DAYS = 90


def get_daily_history(days=UPTIME_STRIP_DAYS):
    """{service_id: {day: (checks, down, maintenance)}} for the last `days` UTC days
    (today included), from status_daily - one grouped query for every service, which
    is what the public cards' day-by-day strip is drawn from. A day with no row simply
    has no key: the caller shows that as "no data", which is not the same thing as
    100%."""
    conn = get_db()
    rows = conn.execute("""
        SELECT service_id, day, checks, down_checks, maintenance_checks
        FROM status_daily WHERE day >= ?
    """, (_uptime_first_day(days),)).fetchall()
    conn.close()
    result = {}
    for r in rows:
        result.setdefault(r["service_id"], {})[r["day"]] = (
            r["checks"], r["down_checks"], r["maintenance_checks"])
    return result


def prune_status_history(days):
    """Deletes check results older than `days` and returns how many rows went.

    status_history is the only unbounded table in this schema - one row per service
    per check, forever - and nothing reads further back than UPTIME_WINDOW_DAYS, so
    without this it grows purely to slow itself (and every backup) down. Called from
    the background health-check loop, not a request handler. Backed by
    idx_status_history_checked (see init_db) so the DELETE doesn't scan the table it
    is trying to trim."""
    if not days or days <= 0:
        return 0
    conn = get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    cur = conn.execute("DELETE FROM status_history WHERE checked_at < ?", (cutoff,))
    conn.commit()
    deleted = cur.rowcount
    conn.close()
    return deleted


# A year of daily rows is ~5,500 for 15 services: small enough that nothing needs to
# trade it away, long enough for any uptime bar or year-on-year look.
STATUS_DAILY_RETENTION_DAYS = 365


def prune_status_daily(days=STATUS_DAILY_RETENTION_DAYS):
    """Deletes daily aggregates for days more than `days` back and returns how many
    rows went. Run by the same daily task as prune_status_history()."""
    if not days or days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()
    conn = get_db()
    cur = conn.execute("DELETE FROM status_daily WHERE day < ?", (cutoff,))
    conn.commit()
    deleted = cur.rowcount
    conn.close()
    return deleted


# ---------- Integrations (read-only external service status) ----------
def list_integrations():
    conn = get_db()
    rows = conn.execute("SELECT * FROM integrations ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_integration(iid):
    conn = get_db()
    row = conn.execute("SELECT * FROM integrations WHERE id=?", (iid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def create_integration(data):
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO integrations (name, kind, base_url, api_key, enabled, service_id,
                                  show_on_public, auto_incident, username, password)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (data["name"], data["kind"], data["base_url"].rstrip("/"), data.get("api_key", ""),
          int(data.get("enabled", 1)), data.get("service_id") or None, int(data.get("show_on_public", 0)),
          int(data.get("auto_incident", 0)), data.get("username", ""), data.get("password", "")))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def update_integration(iid, data):
    conn = get_db()
    service_id = data.get("service_id") or None
    show_on_public = int(data.get("show_on_public", 0))
    auto_incident = int(data.get("auto_incident", 0))
    conn.execute("""
        UPDATE integrations SET name=?, kind=?, base_url=?, enabled=?, service_id=?,
        show_on_public=?, auto_incident=?, username=? WHERE id=?
    """, (data["name"], data["kind"], data["base_url"].rstrip("/"),
          int(data.get("enabled", 1)), service_id, show_on_public, auto_incident,
          data.get("username", ""), iid))
    # Blank secret on the edit form means "keep the existing one" - never overwrite a
    # stored credential with an empty string just because the admin left the field
    # blank. Applies to the qBittorrent password for exactly the same reason it always
    # has to the API key; forgetting it there would silently break the integration on
    # every unrelated edit (renaming it, changing its URL).
    if data.get("api_key"):
        conn.execute("UPDATE integrations SET api_key=? WHERE id=?", (data["api_key"], iid))
    if data.get("password"):
        conn.execute("UPDATE integrations SET password=? WHERE id=?", (data["password"], iid))
    conn.commit()
    conn.close()


def list_integrations_for_service(service_id):
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM integrations WHERE service_id=? AND enabled=1 AND show_on_public=1
    """, (service_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def list_public_integrations_by_service():
    """{service_id: [integration, ...]} for every publicly-shown, enabled integration
    that's linked to a service. Same filter as list_integrations_for_service(), in
    one query - app.py's _attach_integration_status() runs this over every service on
    every public page load, and one query beats one-per-service (each of which opens
    its own SQLite connection)."""
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM integrations
        WHERE service_id IS NOT NULL AND enabled=1 AND show_on_public=1
        ORDER BY id
    """).fetchall()
    conn.close()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["service_id"], []).append(dict(r))
    return grouped


def delete_integration(iid):
    conn = get_db()
    conn.execute("DELETE FROM integrations WHERE id=?", (iid,))
    conn.commit()
    conn.close()


# ---------- Maintenance windows ----------
def maintenance_target_label(target, include_vms=True):
    """What a window's machine target is called on a public page and in a notification:
    None without one, 'Host' / 'Host and its VMs', 'VM: <name>'. Never the host's own
    name (platform.node()): that is for the admin panel only."""
    if target == "host":
        return "Host and its VMs" if include_vms else "Host"
    if target and target.startswith("vm:") and target[3:]:
        return f"VM: {target[3:]}"
    return None


def clean_maintenance_target(raw):
    """(target, error) for a submitted machine target: '' / 'host' / 'vm:<name>'.
    Empty input is no target (None - never '', which would read as "every unmapped
    service"); anything else that isn't a machine is an error message."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if raw == "host" or (raw.startswith("vm:") and raw[3:].strip()):
        return raw, None
    return None, "That isn't a machine this portal knows (expected the host or a VM)."


def _window_coverage(conn, window_ids=None, full=False):
    """{window_id: [service rows]} for what each window covers right now (see
    _WINDOW_COVERAGE_SQL), ordered by sort_order, id, no duplicates. One query however
    many windows; window_ids=None means every window. full=True returns whole service
    rows, otherwise just id and name. Each row also carries `explicit` (named in the
    join table, as opposed to covered only because of the machine)."""
    sql = (f"SELECT c.window_id AS _window_id, c.explicit AS _explicit, "
           f"{'s.*' if full else 's.id, s.name'} "
           f"FROM ({_WINDOW_COVERAGE_SQL}) c JOIN services s ON s.id = c.service_id")
    params = []
    if window_ids is not None:
        window_ids = list(window_ids)
        if not window_ids:
            return {}
        sql += f" WHERE c.window_id IN ({','.join('?' * len(window_ids))})"
        params = window_ids
    sql += " ORDER BY s.sort_order, s.id"
    by_window = {}
    for row in conn.execute(sql, params).fetchall():
        row = dict(row)
        services = by_window.setdefault(row.pop("_window_id"), {})
        explicit = row.pop("_explicit")
        if row["id"] in services:  # named *and* on the machine: one row, still explicit
            services[row["id"]]["explicit"] |= explicit
        else:
            services[row["id"]] = {**row, "explicit": explicit}
    return {wid: list(services.values()) for wid, services in by_window.items()}


def _get_window_services(window_id):
    conn = get_db()
    services = _window_coverage(conn, [window_id]).get(window_id, [])
    conn.close()
    return [{"id": s["id"], "name": s["name"]} for s in services]


def _attach_window_services(windows):
    """Every window's covered services in one grouped query, not one per window - this
    runs for the public page, /api/status and the kiosk. Sets, on each window:
    services / service_names (what it covers right now: the named services plus the
    machine's, see _WINDOW_COVERAGE_SQL), explicit_service_ids (only the named ones -
    the admin form needs to tell a ticked box from a machine-covered service) and
    target_label, and updates (the progress notes, newest first - one more grouped query)."""
    conn = get_db()
    window_ids = [w["id"] for w in windows]
    coverage = _window_coverage(conn, window_ids) if windows else {}
    updates = {wid: [] for wid in window_ids}
    if windows:
        for r in conn.execute(f"""
                SELECT * FROM maintenance_updates WHERE window_id IN ({','.join('?' * len(window_ids))})
                ORDER BY window_id, created_at DESC, id DESC""", window_ids).fetchall():
            updates[r["window_id"]].append(dict(r))
    conn.close()
    for w in windows:
        w["updates"] = updates[w["id"]]
        covered = coverage.get(w["id"], [])
        w["services"] = [{"id": s["id"], "name": s["name"]} for s in covered]
        w["service_names"] = ", ".join(s["name"] for s in w["services"])
        w["explicit_service_ids"] = [s["id"] for s in covered if s["explicit"]]
        w["target_label"] = maintenance_target_label(w.get("target"), w.get("include_vms", 1))
        # Derived, not stored: it was extended iff it now ends later than it first did.
        w["extended"] = bool(w.get("original_ends_at") and w["ends_at"] > w["original_ends_at"])
    return windows


def list_maintenance_windows():
    conn = get_db()
    rows = conn.execute("SELECT * FROM maintenance_windows ORDER BY starts_at DESC").fetchall()
    conn.close()
    return _attach_window_services([dict(r) for r in rows])


def list_public_maintenance_windows():
    """Windows still relevant to a visitor: not yet ended, and due to start or already
    active - i.e. everything except ones that have already been restored."""
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM maintenance_windows WHERE ended = 0 ORDER BY starts_at ASC
    """).fetchall()
    conn.close()
    return _attach_window_services([dict(r) for r in rows])


def list_ended_maintenance_windows(limit=10, offset=0, max_age_days=None):
    """The public "maintenance history" list - windows already restored (ended=1),
    newest-first. Unlike list_public_maintenance_windows() above, always paginated
    (limit is never optional here) since this is only ever consumed by the
    "load more" history endpoint, never the initial page render."""
    conn = get_db()
    q = "SELECT * FROM maintenance_windows WHERE ended = 1"
    params = []
    if max_age_days:
        q += " AND ends_at >= datetime('now', ?)"
        params.append(f"-{int(max_age_days)} days")
    q += " ORDER BY ends_at DESC LIMIT ? OFFSET ?"
    params.extend([int(limit), int(offset)])
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return _attach_window_services([dict(r) for r in rows])


def get_maintenance_window(mid):
    conn = get_db()
    row = conn.execute("SELECT * FROM maintenance_windows WHERE id=?", (mid,)).fetchone()
    conn.close()
    if not row:
        return None
    return _attach_window_services([dict(row)])[0]


def _truthy(value):
    return str(value).strip().lower() in ("1", "true", "on", "yes")


def _legacy_service_id(conn, service_ids, target, include_vms):
    """What maintenance_windows.service_id (NOT NULL, a real foreign key) is set to: the
    first named service, else the first service the machine target resolves to right
    now. ValueError when neither exists - a window has to cover something when it is
    saved. The column can't be dropped or made nullable: an updater rollback runs old
    code on this database, and its backfill would crash on a NULL."""
    if service_ids:
        return service_ids[0]
    if target:
        row = conn.execute(
            f"SELECT s.id FROM services s WHERE {_machine_match_sql(':target', ':include_vms')} "
            "ORDER BY s.sort_order, s.id LIMIT 1",
            {"target": target, "include_vms": include_vms}).fetchone()
        if row:
            return row[0]
    if target:
        raise ValueError(f"Nothing runs on {maintenance_target_label(target, include_vms)} yet — "
                         "check at least one service or pick another machine.")
    raise ValueError("A maintenance window needs at least one service or a machine.")


def _window_target(data):
    """(target, include_vms) from submitted data. Empty means no machine (None, never
    ''); include_vms only means something for the host, so it is stored as 1 otherwise."""
    target, error = clean_maintenance_target(data.get("target"))
    if error:
        raise ValueError(error)
    include_vms = 1 if target != "host" or _truthy(data.get("include_vms", 1)) else 0
    return target, include_vms


def create_maintenance_window(data, service_ids=None, schedule_id=None):
    """service_ids: explicit list for a multi-service window. Falls back to the
    single data['service_id'] when omitted, so existing single-service
    callers/tests keep working unchanged. data['target'] ('host' / 'vm:<name>') adds a
    machine on top of, or instead of, those services - then service_ids may be empty.
    ValueError when the window would cover nothing (no services, and the machine has
    none mapped yet). `schedule_id` marks a window a recurring schedule made; it is an
    INSERT OR IGNORE against the unique (schedule_id, starts_at) index, and returns None
    when that occurrence already exists."""
    if service_ids is None:
        service_ids = [data["service_id"]] if data.get("service_id") not in (None, "") else []
    service_ids = [int(sid) for sid in dict.fromkeys(int(sid) for sid in service_ids)]
    target, include_vms = _window_target(data)
    conn = get_db()
    try:
        legacy_id = _legacy_service_id(conn, service_ids, target, include_vms)
        cur = conn.execute(f"""
            INSERT {'OR IGNORE ' if schedule_id is not None else ''}INTO maintenance_windows
                (service_id, title, description, starts_at, ends_at, created_at, target, include_vms,
                 schedule_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (legacy_id, data["title"], data.get("description", ""),
              data["starts_at"], data["ends_at"], now_iso(), target, include_vms, schedule_id))
        if schedule_id is not None and cur.rowcount == 0:
            return None  # that occurrence already exists
        new_id = cur.lastrowid
        conn.executemany("INSERT INTO maintenance_window_services (window_id, service_id) VALUES (?, ?)",
                          [(new_id, sid) for sid in service_ids])
        conn.commit()
    finally:
        conn.close()
    return new_id


def _note_extension(conn, window, new_ends_at):
    """Remembers what ends_at was the first time a window in progress is moved later,
    whether by the extend route or the edit form. Written once, never overwritten, so
    "originally until" stays what it was however many times it is extended."""
    if (window["applied"] and not window["ended"] and window["original_ends_at"] is None
            and new_ends_at > window["ends_at"]):
        conn.execute("UPDATE maintenance_windows SET original_ends_at=? WHERE id=?",
                     (window["ends_at"], window["id"]))


MAX_EXTEND_MINUTES = 10080  # a week


def clean_extend_minutes(raw, default=60):
    """The minutes an extension adds: whole minutes, clamped to 1..MAX_EXTEND_MINUTES.
    Anything that isn't a number is `default`."""
    try:
        minutes = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(MAX_EXTEND_MINUTES, minutes))


def extend_maintenance_window(mid, minutes):
    """Moves the end of a window in progress later by `minutes` and returns the window.
    ValueError for one that isn't in progress (not started yet, ended, or gone): there
    is nothing to extend, and a scheduled window is simply edited. The new ends_at keeps
    the format the old one had, so the string comparisons everywhere else stay valid."""
    minutes = clean_extend_minutes(minutes)
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM maintenance_windows WHERE id=?", (mid,)).fetchone()
        if row is None or not row["applied"] or row["ended"]:
            raise ValueError("Only a maintenance window in progress can be extended.")
        old = row["ends_at"]
        moved = datetime.fromisoformat(old) + timedelta(minutes=minutes)
        new = moved.strftime("%Y-%m-%dT%H:%M") if len(old) <= 16 else moved.isoformat()
        _note_extension(conn, row, new)
        conn.execute("UPDATE maintenance_windows SET ends_at=? WHERE id=?", (new, mid))
        conn.commit()
    finally:
        conn.close()
    return get_maintenance_window(mid)


def update_maintenance_window(mid, data, service_ids=None):
    """service_ids left as None means "leave the associated services alone" - the
    admin route only passes an explicit list before a window has started (see
    routes/admin_content.py): the "Maintenance started" notification already named
    the services it had then, and the matching "ended" one should name the same.
    The machine target works the same way: 'target' absent from data means leave it
    alone. The legacy service_id is recomputed from whatever results (see
    _legacy_service_id()); ValueError, with nothing changed, when it would cover nothing."""
    conn = get_db()
    try:
        current = conn.execute("SELECT * FROM maintenance_windows WHERE id=?", (mid,)).fetchone()
        if current is None:
            return
        _note_extension(conn, current, data["ends_at"])
        if service_ids is None and "target" not in data:
            # Only the text and times: nothing about what it covers changes, so there
            # is nothing to validate - a running machine window that has nothing mapped
            # right now must still be renameable.
            conn.execute("UPDATE maintenance_windows SET title=?, description=?, starts_at=?, ends_at=? "
                         "WHERE id=?", (data["title"], data.get("description", ""),
                                        data["starts_at"], data["ends_at"], mid))
            conn.commit()
            return
        if "target" in data:
            target, include_vms = _window_target(data)
        else:
            target, include_vms = current["target"], current["include_vms"]
        if service_ids is not None:
            service_ids = [int(sid) for sid in dict.fromkeys(int(sid) for sid in service_ids)]
        explicit = service_ids if service_ids is not None else [r[0] for r in conn.execute(
            "SELECT service_id FROM maintenance_window_services WHERE window_id=? "
            "ORDER BY rowid", (mid,)).fetchall()]
        legacy_id = _legacy_service_id(conn, explicit, target, include_vms)
        conn.execute("""
            UPDATE maintenance_windows SET title=?, description=?, starts_at=?, ends_at=?,
                   service_id=?, target=?, include_vms=? WHERE id=?
        """, (data["title"], data.get("description", ""), data["starts_at"], data["ends_at"],
              legacy_id, target, include_vms, mid))
        if service_ids is not None:
            conn.execute("DELETE FROM maintenance_window_services WHERE window_id=?", (mid,))
            conn.executemany("INSERT INTO maintenance_window_services (window_id, service_id) VALUES (?, ?)",
                              [(mid, sid) for sid in service_ids])
        conn.commit()
    finally:
        conn.close()


def create_maintenance_update(window_id, message):
    """Posts a progress note on a maintenance window (see maintenance_updates)."""
    conn = get_db()
    conn.execute("INSERT INTO maintenance_updates (window_id, message, created_at) VALUES (?, ?, ?)",
                 (window_id, message, now_iso()))
    conn.commit()
    conn.close()


def delete_maintenance_window(mid):
    """Deleting a window in progress takes its services out of maintenance at once:
    the state is derived from the windows (see list_services()), so there is nothing
    of the service's to put back."""
    conn = get_db()
    conn.execute("DELETE FROM maintenance_windows WHERE id=?", (mid,))
    conn.commit()
    conn.close()


# ---------- Recurring maintenance (schedules) ----------
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def clean_weekdays(raw):
    """(weekdays, error): "0,6" style, Monday = 0, sorted and de-duplicated. `raw` is a
    comma string or a list of the ticked boxes' values."""
    parts = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
    days = set()
    for part in parts:
        part = str(part).strip()
        if not part:
            continue
        if not part.isdigit() or not 0 <= int(part) <= 6:
            return None, "Pick weekdays from Monday to Sunday."
        days.add(int(part))
    if not days:
        return None, "Pick at least one weekday."
    return ",".join(str(d) for d in sorted(days)), None


def clean_start_time(raw):
    """(HH:MM, error) - a 24-hour UTC time of day."""
    raw = str(raw or "").strip()
    try:
        parsed = datetime.strptime(raw, "%H:%M")
    except ValueError:
        return None, "The start time must be a time of day like 02:30 (UTC)."
    return parsed.strftime("%H:%M"), None


def schedule_weekday_list(schedule):
    """A schedule's weekdays as ints."""
    return [int(d) for d in str(schedule["weekdays"]).split(",") if d.strip().isdigit()]


def _schedule_fields(data):
    """The validated columns of a schedule from submitted data; ValueError with a
    message fit for a flash."""
    title = str(data.get("title") or "").strip()
    if not title:
        raise ValueError("Give the recurring maintenance a title.")
    weekdays, error = clean_weekdays(data.get("weekdays"))
    if error:
        raise ValueError(error)
    start_time, error = clean_start_time(data.get("start_time"))
    if error:
        raise ValueError(error)
    try:
        duration = int(str(data.get("duration_minutes", "")).strip())
    except ValueError:
        raise ValueError("The duration must be a number of minutes.") from None
    if not 1 <= duration <= MAX_EXTEND_MINUTES:
        raise ValueError(f"The duration must be between 1 and {MAX_EXTEND_MINUTES} minutes.")
    target, include_vms = _window_target(data)
    return {"title": title, "description": str(data.get("description") or ""), "target": target,
            "include_vms": include_vms, "weekdays": weekdays, "start_time": start_time,
            "duration_minutes": duration}


def _attach_schedule_extras(conn, schedules):
    ids = [sch["id"] for sch in schedules]
    names = {sid: [] for sid in ids}
    if ids:
        for r in conn.execute(f"""
                SELECT ss.schedule_id, s.id, s.name FROM maintenance_schedule_services ss
                JOIN services s ON s.id = ss.service_id
                WHERE ss.schedule_id IN ({','.join('?' * len(ids))}) ORDER BY s.sort_order, s.id""",
                ids).fetchall():
            names[r["schedule_id"]].append({"id": r["id"], "name": r["name"]})
    for sch in schedules:
        sch["services"] = names[sch["id"]]
        sch["explicit_service_ids"] = [s["id"] for s in sch["services"]]
        sch["service_names"] = ", ".join(s["name"] for s in sch["services"])
        sch["target_label"] = maintenance_target_label(sch["target"], sch["include_vms"])
        sch["weekday_list"] = schedule_weekday_list(sch)
        sch["weekday_labels"] = ", ".join(WEEKDAY_NAMES[d][:3] for d in sch["weekday_list"])
    return schedules


def list_maintenance_schedules():
    conn = get_db()
    rows = conn.execute("SELECT * FROM maintenance_schedules ORDER BY id").fetchall()
    schedules = _attach_schedule_extras(conn, [dict(r) for r in rows])
    conn.close()
    return schedules


def get_maintenance_schedule(sid):
    conn = get_db()
    row = conn.execute("SELECT * FROM maintenance_schedules WHERE id=?", (sid,)).fetchone()
    schedules = _attach_schedule_extras(conn, [dict(row)]) if row else []
    conn.close()
    return schedules[0] if schedules else None


def _write_schedule(conn, sid, fields, service_ids, enabled):
    _legacy_service_id(conn, service_ids, fields["target"], fields["include_vms"])  # ValueError: nothing
    if sid is None:
        cur = conn.execute("""
            INSERT INTO maintenance_schedules (title, description, target, include_vms, weekdays,
                                               start_time, duration_minutes, enabled, created_at)
            VALUES (:title, :description, :target, :include_vms, :weekdays, :start_time,
                    :duration_minutes, :enabled, :created_at)
        """, {**fields, "enabled": enabled, "created_at": now_iso()})
        sid = cur.lastrowid
    else:
        conn.execute("""
            UPDATE maintenance_schedules SET title=:title, description=:description, target=:target,
                   include_vms=:include_vms, weekdays=:weekdays, start_time=:start_time,
                   duration_minutes=:duration_minutes, enabled=:enabled WHERE id=:id
        """, {**fields, "enabled": enabled, "id": sid})
        conn.execute("DELETE FROM maintenance_schedule_services WHERE schedule_id=?", (sid,))
    conn.executemany("INSERT INTO maintenance_schedule_services (schedule_id, service_id) VALUES (?, ?)",
                     [(sid, service_id) for service_id in service_ids])
    conn.commit()
    return sid


def _schedule_service_ids(service_ids):
    return [int(sid) for sid in dict.fromkeys(int(sid) for sid in service_ids or ())]


def create_maintenance_schedule(data, service_ids=None):
    """A recurring schedule (see recurring_maintenance.py). Validated like a window:
    weekdays, a UTC start time, a duration, and at least one service or a machine that has
    something on it right now. ValueError, nothing stored, when not."""
    fields = _schedule_fields(data)
    conn = get_db()
    try:
        return _write_schedule(conn, None, fields, _schedule_service_ids(service_ids),
                               0 if str(data.get("enabled", "1")) == "0" else 1)
    finally:
        conn.close()


def update_maintenance_schedule(sid, data, service_ids=None):
    fields = _schedule_fields(data)
    conn = get_db()
    try:
        if conn.execute("SELECT 1 FROM maintenance_schedules WHERE id=?", (sid,)).fetchone() is None:
            raise ValueError("That recurring maintenance no longer exists.")
        _write_schedule(conn, sid, fields, _schedule_service_ids(service_ids),
                        0 if str(data.get("enabled", "1")) == "0" else 1)
    finally:
        conn.close()


def set_maintenance_schedule_enabled(sid, enabled):
    conn = get_db()
    conn.execute("UPDATE maintenance_schedules SET enabled=? WHERE id=?", (1 if enabled else 0, sid))
    conn.commit()
    conn.close()


def delete_maintenance_schedule(sid):
    """Deletes the schedule and the windows it made that have not started. Windows already
    applied or ended are history and stay (their schedule_id just points at nothing)."""
    conn = get_db()
    conn.execute("DELETE FROM maintenance_windows WHERE schedule_id=? AND applied=0", (sid,))
    conn.execute("DELETE FROM maintenance_schedules WHERE id=?", (sid,))
    conn.commit()
    conn.close()


def delete_future_schedule_windows(sid):
    """Removes the not-yet-applied windows a schedule made, which is what an edit or a
    switch-off does before the task makes them again. Returns how many."""
    conn = get_db()
    cur = conn.execute("DELETE FROM maintenance_windows WHERE schedule_id=? AND applied=0", (sid,))
    conn.commit()
    conn.close()
    return cur.rowcount


def schedule_skips(sid):
    conn = get_db()
    skips = {r[0] for r in conn.execute(
        "SELECT starts_at FROM maintenance_schedule_skips WHERE schedule_id=?", (sid,)).fetchall()}
    conn.close()
    return skips


def add_schedule_skip(sid, starts_at):
    """Records an occurrence as skipped and deletes its window if it has been made and has
    not started. Returns whether a window was deleted."""
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO maintenance_schedule_skips (schedule_id, starts_at) VALUES (?, ?)",
                 (sid, starts_at))
    cur = conn.execute("DELETE FROM maintenance_windows WHERE schedule_id=? AND starts_at=? AND applied=0",
                       (sid, starts_at))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def prune_schedule_skips(sid, before):
    """Forgets skips for occurrences already in the past (`before` is a start-time string)."""
    conn = get_db()
    conn.execute("DELETE FROM maintenance_schedule_skips WHERE schedule_id=? AND starts_at < ?",
                 (sid, before))
    conn.commit()
    conn.close()


def process_maintenance_windows():
    """Called once per health-check cycle (and straight after an admin saves a window).
    Marks a window applied once its start time has passed and ended once its end time
    has, and returns what changed as
    {"event": "maintenance_started"|"maintenance_ended", "service": ..., "window": ...},
    one per covered service, so the caller can send the notifications.

    Coverage is resolved when the event is made (see _WINDOW_COVERAGE_SQL): a service
    mapped onto the window's machine in between is named at the end but wasn't at the
    start, and that is all the difference there is - no events in the middle. A window
    with a machine target that covers nothing at that moment gets exactly one event
    with "service": None, so a notification still goes out (and the caller must cope
    with no name).

    Those two flags are all it writes. Whether a service is in maintenance is read
    from them (list_services()), never written into the service itself, which is why
    two overlapping windows just work: the service stays covered while either is in
    progress. The pre_status/pre_manual_override columns are what this used to
    snapshot and restore before 2.1.1; they are no longer written, and only
    _migrate_maintenance_off_services() reads (then clears) what 2.1.0 left in them."""
    now = now_iso()
    events = []
    conn = get_db()

    def covered_services(window):
        services = _window_coverage(conn, [window["id"]], full=True).get(window["id"], [])
        for s in services:
            s.pop("explicit", None)
        # A machine window covering nothing still happened: one event, no service.
        return services or ([None] if window["target"] else [])

    # Deliberately not filtering on ends_at here: a window entirely missed (e.g. the
    # app was down for its whole scheduled span) should still get applied and then
    # immediately picked up by the due_to_end pass below, rather than being silently
    # orphaned in a permanent "scheduled but never applied" limbo.
    due_to_start = conn.execute("""
        SELECT * FROM maintenance_windows WHERE applied=0 AND starts_at <= ?
    """, (now,)).fetchall()
    for row in due_to_start:
        window = dict(row)
        services = covered_services(window)
        if not services:  # no machine, and nothing named any more: nothing to announce
            conn.execute("UPDATE maintenance_windows SET applied=1, ended=1 WHERE id=?", (window["id"],))
            continue
        conn.execute("UPDATE maintenance_windows SET applied=1 WHERE id=?", (window["id"],))
        events.extend({"event": "maintenance_started", "service": s, "window": window} for s in services)

    due_to_end = conn.execute("""
        SELECT * FROM maintenance_windows WHERE applied=1 AND ended=0 AND ends_at <= ?
    """, (now,)).fetchall()
    for row in due_to_end:
        window = dict(row)
        conn.execute("UPDATE maintenance_windows SET ended=1 WHERE id=?", (window["id"],))
        events.extend({"event": "maintenance_ended", "service": s, "window": window}
                      for s in covered_services(window))

    conn.commit()
    conn.close()
    return events


# ---------- Info page ----------
def get_info_page():
    conn = get_db()
    row = conn.execute("SELECT content FROM info_page WHERE id=1").fetchone()
    conn.close()
    return row["content"] if row else ""


def set_info_page(content):
    conn = get_db()
    conn.execute("UPDATE info_page SET content=? WHERE id=1", (content,))
    conn.commit()
    conn.close()


# ---------- Settings (admin password hash) ----------
def get_setting(key, default=None):
    conn = get_db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key, value):
    conn = get_db()
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=?",
                 (key, value, value))
    conn.commit()
    conn.close()


def delete_setting(key):
    conn = get_db()
    conn.execute("DELETE FROM settings WHERE key=?", (key,))
    conn.commit()
    conn.close()


def get_low_disk_alert_state(path):
    """Whether `path` was already below the low-disk threshold as of the last
    check - persisted (via the settings table, namespaced by mountpoint) rather
    than kept only in memory, specifically so a portal restart while a disk is
    still low doesn't re-send a duplicate "low disk space" notification (this app
    is meant to survive its own restart cleanly - see CLAUDE.md)."""
    return get_setting(f"lowdisk_alert_state:{path}") == "1"


def set_low_disk_alert_state(path, is_low):
    set_setting(f"lowdisk_alert_state:{path}", "1" if is_low else "0")


def get_tls_alert_state(service_id):
    """Whether the daily certificate check already warned about this service's
    certificate (it is inside the warning window). Persisted in `settings` like the
    low-disk state, so a restart cannot re-send a warning."""
    return get_setting(f"tls_alert_state:{service_id}") == "1"


def set_tls_alert_state(service_id, warned):
    set_setting(f"tls_alert_state:{service_id}", "1" if warned else "0")


def get_tls_expiry(service_id):
    """The certificate expiry (ISO date, UTC) the daily check last read, or ''."""
    return get_setting(f"tls_expiry:{service_id}", "")


def set_tls_expiry(service_id, expires_on):
    set_setting(f"tls_expiry:{service_id}", expires_on)


# ---------- Discord bot status-message tracking ----------
# One tracked message per channel the bot has posted a live status message into -
# on each refresh, that same message is edited in place instead of a new one being
# posted, to avoid spamming the channel. channel_id/message_id are stored as TEXT
# since Discord snowflake IDs exceed the safe range some tooling assumes for INTEGER.
def get_discord_status_message(channel_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM discord_status_messages WHERE channel_id=?",
                        (str(channel_id),)).fetchone()
    conn.close()
    return dict(row) if row else None


def list_discord_status_messages():
    conn = get_db()
    rows = conn.execute("SELECT * FROM discord_status_messages").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_discord_status_message(channel_id, message_id):
    conn = get_db()
    conn.execute("""
        INSERT INTO discord_status_messages (channel_id, message_id, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(channel_id) DO UPDATE SET message_id=?, updated_at=?
    """, (str(channel_id), str(message_id), now_iso(), str(message_id), now_iso()))
    conn.commit()
    conn.close()


def delete_discord_status_message(channel_id):
    conn = get_db()
    conn.execute("DELETE FROM discord_status_messages WHERE channel_id=?", (str(channel_id),))
    conn.commit()
    conn.close()


# ---------- Problem reports ----------
# A visitor-submitted bug/issue report, separate from the admin-authored
# incidents/maintenance system entirely - see app.py's public /report route.
def create_problem_report(message, contact="", service_id=None, reporter_user="", reporter_user_id=""):
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO problem_reports (message, contact, service_id, status, created_at,
                                      reporter_user, reporter_user_id)
        VALUES (?, ?, ?, 'new', ?, ?, ?)
    """, (message, contact, service_id, now_iso(), reporter_user, reporter_user_id))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def _attach_report_services(reports):
    """Each report's service_name (None for a general report, or one whose service has
    since been deleted) from one lookup for the whole list, not a get_service() per
    report."""
    ids = sorted({r["service_id"] for r in reports if r["service_id"]})
    names = {}
    if ids:
        conn = get_db()
        placeholders = ",".join("?" * len(ids))
        names = {row["id"]: row["name"] for row in conn.execute(
            f"SELECT id, name FROM services WHERE id IN ({placeholders})", ids)}
        conn.close()
    for r in reports:
        r["service_name"] = names.get(r["service_id"]) if r["service_id"] else None
    return reports


def _attach_report_service(report):
    return _attach_report_services([report])[0]


def list_problem_reports():
    conn = get_db()
    rows = conn.execute("SELECT * FROM problem_reports ORDER BY created_at DESC").fetchall()
    conn.close()
    return _attach_report_services([dict(r) for r in rows])


def get_problem_report(rid):
    conn = get_db()
    row = conn.execute("SELECT * FROM problem_reports WHERE id=?", (rid,)).fetchone()
    conn.close()
    return _attach_report_service(dict(row)) if row else None


def count_unread_problem_reports():
    conn = get_db()
    count = conn.execute("SELECT COUNT(*) FROM problem_reports WHERE status='new'").fetchone()[0]
    conn.close()
    return count


def count_open_reports_by_service():
    """{service_id: count} of open (not yet resolved - "new" or "reviewed") reports
    per service, for the public page's per-service "N report(s)" indicator - same
    "open" meaning as an incident (unresolved), not the narrower "new/unread"
    meaning count_unread_problem_reports() above uses for the admin nav badge.
    General reports (service_id IS NULL) aren't attributable to any one card, so
    they're excluded here rather than counted against every service."""
    conn = get_db()
    rows = conn.execute("""
        SELECT service_id, COUNT(*) as cnt FROM problem_reports
        WHERE status != 'resolved' AND service_id IS NOT NULL
        GROUP BY service_id
    """).fetchall()
    conn.close()
    return {r["service_id"]: r["cnt"] for r in rows}


def update_problem_report_status(rid, status):
    conn = get_db()
    conn.execute("UPDATE problem_reports SET status=?, reviewed_at=? WHERE id=?", (status, now_iso(), rid))
    conn.commit()
    conn.close()


def delete_problem_report(rid):
    conn = get_db()
    conn.execute("DELETE FROM problem_reports WHERE id=?", (rid,))
    conn.commit()
    conn.close()


# ---------- Scheduled tasks (see scheduler.py) ----------
# The registry in scheduler.py decides which tasks *exist*; these functions only
# store the parts an admin can change (enabled, schedule) and the outcome of the
# last run, so that both survive a restart - the whole point of the table.
SCHEDULE_KINDS = ("interval", "daily")
TASK_STATUSES = ("success", "failed", "skipped")


def ensure_task_row(name, defaults):
    """Creates the row for a task the first time it's seen, using the registry's
    declared defaults. Idempotent: INSERT OR IGNORE, so an existing row (with the
    admin's own schedule in it) is never reset by a later restart."""
    conn = get_db()
    conn.execute("""
        INSERT OR IGNORE INTO scheduled_tasks (name, enabled, schedule_kind, interval_minutes, daily_at)
        VALUES (?, ?, ?, ?, ?)
    """, (name, int(defaults.get("enabled", 1)), defaults.get("schedule_kind", "interval"),
          int(defaults.get("interval_minutes", 60)), defaults.get("daily_at", "03:00")))
    conn.commit()
    conn.close()


def get_task_row(name):
    conn = get_db()
    row = conn.execute("SELECT * FROM scheduled_tasks WHERE name=?", (name,)).fetchone()
    conn.close()
    return dict(row) if row else None


def list_task_rows():
    conn = get_db()
    rows = conn.execute("SELECT * FROM scheduled_tasks ORDER BY name").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_task_schedule(name, enabled, schedule_kind, interval_minutes, daily_at):
    """Only ever touches the admin-editable columns - never last_run_at/last_status.
    Saving a schedule must not look like the task just ran, and must not reset the
    clock that decides when it next will."""
    if schedule_kind not in SCHEDULE_KINDS:
        schedule_kind = "interval"
    conn = get_db()
    conn.execute("""
        UPDATE scheduled_tasks SET enabled=?, schedule_kind=?, interval_minutes=?, daily_at=?
        WHERE name=?
    """, (int(bool(enabled)), schedule_kind, max(1, int(interval_minutes)), daily_at, name))
    conn.commit()
    conn.close()


def record_task_run(name, status, message="", duration_ms=None, trigger="schedule", ran_at=None):
    """Written after *every* completed attempt, successful or not. A failed run still
    stamps last_run_at on purpose: an interval schedule is measured from it, so
    leaving it unchanged on failure would make a permanently-failing task retry on
    every single scheduler tick instead of on its next scheduled run."""
    conn = get_db()
    conn.execute("""
        UPDATE scheduled_tasks SET last_run_at=?, last_status=?, last_message=?,
               last_duration_ms=?, last_trigger=? WHERE name=?
    """, (ran_at or now_iso(), status, message or "", duration_ms, trigger, name))
    conn.commit()
    conn.close()


# ---------- Cached Jellyfin user list (see jellyfin_auth.py) ----------
def replace_jellyfin_users(users):
    """Full replace, in one transaction, of the locally cached Jellyfin user list.

    Only ever called after a *successful* fetch - a failed sync must leave the
    previous list completely intact, since that list is what keeps already
    signed-in users valid while Jellyfin is unreachable. Doing it in a single
    transaction is what stops a crash mid-write leaving a half-populated list,
    which would look exactly like "most of your users were deleted".

    first_seen_at is preserved for a user that already exists, so it keeps meaning
    "when this portal first saw this account" rather than "when the last sync ran".
    """
    stamp = now_iso()
    conn = get_db()
    try:
        with conn:
            existing = {r["id"]: r for r in
                        conn.execute("SELECT id, first_seen_at, portal_allowed FROM jellyfin_users").fetchall()}
            conn.execute("DELETE FROM jellyfin_users")
            conn.executemany("""
                INSERT INTO jellyfin_users (id, name, name_lower, is_administrator, is_disabled,
                                             first_seen_at, last_synced_at, portal_allowed)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, [(u["id"], u["name"], u["name"].strip().lower(),
                   int(bool(u.get("is_administrator"))), int(bool(u.get("is_disabled"))),
                   existing[u["id"]]["first_seen_at"] if u["id"] in existing else stamp,
                   stamp,
                   existing[u["id"]]["portal_allowed"] if u["id"] in existing else 1)
                  for u in users])
    finally:
        conn.close()
    return len(users)


def list_jellyfin_users():
    conn = get_db()
    rows = conn.execute("SELECT * FROM jellyfin_users ORDER BY name COLLATE NOCASE").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_jellyfin_user(user_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM jellyfin_users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_jellyfin_user_by_name(name):
    conn = get_db()
    row = conn.execute("SELECT * FROM jellyfin_users WHERE name_lower=?",
                        ((name or "").strip().lower(),)).fetchone()
    conn.close()
    return dict(row) if row else None


def set_jellyfin_user_allowed(user_id, allowed):
    """Blocks or unblocks one user's access to *this portal*, leaving their Jellyfin
    account completely untouched. Deliberately a separate fact from is_disabled: that
    one mirrors Jellyfin and is overwritten by every sync, this one is the admin's own
    decision and is carried across syncs by replace_jellyfin_users()."""
    conn = get_db()
    conn.execute("UPDATE jellyfin_users SET portal_allowed=? WHERE id=?",
                  (int(bool(allowed)), user_id))
    conn.commit()
    conn.close()


def count_jellyfin_users():
    conn = get_db()
    count = conn.execute("SELECT COUNT(*) FROM jellyfin_users").fetchone()[0]
    conn.close()
    return count


def jellyfin_users_synced_at():
    """When the cached list was last refreshed (max last_synced_at), or None if it
    has never been populated. Distinguishing "never synced" from "synced and empty"
    matters: an empty cache must never be read as "this user doesn't exist"."""
    conn = get_db()
    row = conn.execute("SELECT MAX(last_synced_at) FROM jellyfin_users").fetchone()
    conn.close()
    return row[0] if row and row[0] else None


# ---------- Problem report replies and per-user report history ----------
# What turns the report form from a black hole into a conversation: the admin can
# answer, and the reporter can see the answer plus what became of their report.
REPORT_AUTHORS = ("admin", "user")


def add_report_message(report_id, author, body):
    """Appends one message to a report's thread. Returns its id, or None if there was
    nothing to add - an empty message is silently ignored rather than stored, since
    both sides' forms can be submitted blank by accident.

    Messages are append-only on purpose. The previous single-reply design allowed
    editing, which meant the other party could be looking at text that no longer
    existed; a conversation where earlier messages can change under you is worse than
    one where a correction is just another message."""
    body = (body or "").strip()
    if not body or author not in REPORT_AUTHORS:
        return None
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO report_messages (report_id, author, body, created_at, seen)
        VALUES (?, ?, ?, ?, 0)
    """, (report_id, author, body, now_iso()))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def list_report_messages(report_id):
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM report_messages WHERE report_id=? ORDER BY created_at, id
    """, (report_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def attach_report_messages(reports):
    """Fills in each report's `messages` list in one query rather than one per report -
    both the admin list and a user's account page render every thread on the page."""
    reports = list(reports)
    if not reports:
        return reports
    ids = [r["id"] for r in reports]
    placeholders = ",".join("?" * len(ids))
    conn = get_db()
    rows = conn.execute(f"""
        SELECT * FROM report_messages WHERE report_id IN ({placeholders})
        ORDER BY created_at, id
    """, ids).fetchall()
    conn.close()
    grouped = {}
    for r in rows:
        grouped.setdefault(r["report_id"], []).append(dict(r))
    for report in reports:
        report["messages"] = grouped.get(report["id"], [])
    return reports


def mark_report_messages_seen(report_ids, author):
    """Marks messages written by `author` as seen, for the given reports. Called when
    the *other* side opens the page - the admin reading /admin/reports marks the
    user's messages, and a user opening their account page marks the admin's.

    Returns how many rows changed so a caller can skip follow-up work when there was
    nothing to mark, which is the common case on a page read far more than written."""
    report_ids = list(report_ids)
    if not report_ids or author not in REPORT_AUTHORS:
        return 0
    placeholders = ",".join("?" * len(report_ids))
    conn = get_db()
    cur = conn.execute(f"""
        UPDATE report_messages SET seen=1
        WHERE seen=0 AND author=? AND report_id IN ({placeholders})
    """, [author] + report_ids)
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed


def set_problem_report_incident(rid, incident_id):
    """Links a report to the incident an admin raised from it, so the reporter can be
    told what came of it rather than just seeing the report marked resolved."""
    conn = get_db()
    conn.execute("UPDATE problem_reports SET incident_id=? WHERE id=?", (incident_id, rid))
    conn.commit()
    conn.close()


def list_reports_for_user(user_id):
    """One signed-in user's own reports, newest first, with the linked incident's
    current title/status where there is one.

    Scoped by Jellyfin's stable user id and nothing else. A blank user_id must never
    match anything: every anonymous report has reporter_user_id = '', so a caller
    that passed an empty id would otherwise be handed every anonymous report in the
    database. The guard is here rather than in the route so it can't be forgotten by
    a second caller later.

    LEFT JOIN so a report whose incident was deleted still lists, with no incident
    attached - there's no FK to null it out for us."""
    if not user_id:
        return []
    conn = get_db()
    rows = conn.execute("""
        SELECT r.*, i.title AS incident_title, i.status AS incident_status
        FROM problem_reports r
        LEFT JOIN incidents i ON i.id = r.incident_id
        WHERE r.reporter_user_id = ?
        ORDER BY r.created_at DESC
    """, (user_id,)).fetchall()
    conn.close()
    return _attach_report_services([dict(r) for r in rows])


def count_unseen_replies(user_id):
    """Admin messages this user hasn't read yet - backs the dot on the sign-in chip,
    which is the only thing that tells someone an answer is waiting."""
    if not user_id:
        return 0
    conn = get_db()
    count = conn.execute("""
        SELECT COUNT(*) FROM report_messages m
        JOIN problem_reports r ON r.id = m.report_id
        WHERE r.reporter_user_id = ? AND m.author = 'admin' AND m.seen = 0
    """, (user_id,)).fetchone()[0]
    conn.close()
    return count


def count_unseen_user_messages():
    """Replies from reporters the admin hasn't read yet, feeding the admin nav's
    Reports badge. Without this the admin has no way of knowing somebody answered -
    which would make the whole two-way conversation pointless, since only one side
    would ever notice a new message."""
    conn = get_db()
    count = conn.execute("""
        SELECT COUNT(*) FROM report_messages WHERE author = 'user' AND seen = 0
    """).fetchone()[0]
    conn.close()
    return count


def mark_replies_seen(user_id):
    """Called when a user opens their account page: marks the admin's messages on
    *their own* reports as read, and nothing else."""
    if not user_id:
        return 0
    conn = get_db()
    cur = conn.execute("""
        UPDATE report_messages SET seen=1
        WHERE seen=0 AND author='admin' AND report_id IN (
            SELECT id FROM problem_reports WHERE reporter_user_id = ?
        )
    """, (user_id,))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed


# ---------- Per-user preferences (user-owned, unlike jellyfin_users) ----------
USER_THEMES = ("auto", "dark", "light")
# Must list every column set_user_preferences() writes, and with the same default the
# schema declares. get_user_preferences() seeds from this for a user who has never
# saved anything, and set_user_preferences() reads the *current* values to fill in the
# fields a caller didn't name - so a key missing here becomes None, then 0, and an
# "on by default" preference is silently switched off the first time the user saves
# anything at all.
DEFAULT_USER_PREFERENCES = {
    "theme": "auto",
    "contact": "",
    "notify_email": "",
    "notify_discord_id": "",
    "notify_email_reports": True,
    "notify_email_requests": True,
    "notify_email_maintenance": False,
    "notify_discord_reports": True,
    "notify_discord_requests": True,
    "notify_discord_maintenance": False,
    "notify_discord_seerr_events": True,
    "seerr_user_id": "",
    "contact_prompt_dismissed": False,
    "notify_email_announcements": True,
    "notify_email_gamesportal": False,
    "notify_discord_gamesportal": False,
}


# Every per-channel/per-event toggle an admin can set a portal-wide default for (see
# notification_defaults()/override_user_preference() below), in the order the admin
# settings page renders them. Deliberately just the boolean toggles - not
# notify_email/notify_discord_id (those are contact details, not event preferences;
# there's no sensible "default" for someone else's email address) and not
# contact_prompt_dismissed/seerr_user_id (bookkeeping, not a preference).
NOTIFICATION_TOGGLE_FIELDS = (
    "notify_email_reports", "notify_email_requests", "notify_email_maintenance",
    "notify_email_announcements", "notify_email_gamesportal",
    "notify_discord_reports", "notify_discord_requests", "notify_discord_maintenance",
    "notify_discord_seerr_events", "notify_discord_gamesportal",
)

NOTIFICATION_TOGGLE_LABELS = {
    "notify_email_reports": ("Email", "Replies to problem reports, and when one becomes an incident"),
    "notify_email_requests": ("Email", "When something requested becomes available"),
    "notify_email_maintenance": ("Email", "Maintenance on any service"),
    "notify_email_announcements": ("Email", "Announcements the admin sends out"),
    "notify_email_gamesportal": ("Email", "Game requests from Games Portal"),
    "notify_discord_reports": ("Discord DM", "Replies to problem reports, and when one becomes an incident"),
    "notify_discord_requests": ("Discord DM", "When something requested becomes available"),
    "notify_discord_maintenance": ("Discord DM", "Maintenance on any service"),
    "notify_discord_seerr_events": ("Discord DM", "Seerr events — approvals, declines, availability, and issues"),
    "notify_discord_gamesportal": ("Discord DM", "Game requests from Games Portal"),
}

NOTIFY_DEFAULT_SETTING_PREFIX = "notify_default_"


def notification_defaults():
    """The admin-configured baseline for each toggle in NOTIFICATION_TOGGLE_FIELDS,
    read from its own `settings` row (one admin can change live, no restart - the
    standard config split applied to this app's built-in defaults). A toggle the admin
    has never touched falls back to DEFAULT_USER_PREFERENCES, so this is a no-op until
    an admin actually visits the defaults panel.

    Used by get_user_preferences() to seed a user who has never saved anything of
    their own - "unconfigured" means no user_preferences row at all, not merely
    agreeing with the defaults."""
    result = {}
    for field in NOTIFICATION_TOGGLE_FIELDS:
        raw = get_setting(f"{NOTIFY_DEFAULT_SETTING_PREFIX}{field}", None)
        result[field] = (raw == "1") if raw is not None else DEFAULT_USER_PREFERENCES[field]
    return result


def get_user_preferences(user_id):
    """Always returns a complete dict, so callers never branch on "has this user ever
    saved anything". An unrecognised stored theme falls back to the default rather
    than being handed to a template that will render it into an HTML attribute.

    notify_own_reports/notify_service_events/notify_requests are legacy columns (still
    in the schema, never dropped, backfilled into the per-channel columns below by a
    one-time migration in init_db()) and are deliberately not read here any more."""
    prefs = dict(DEFAULT_USER_PREFERENCES)
    if not user_id:
        return prefs
    conn = get_db()
    row = conn.execute("SELECT * FROM user_preferences WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    if row:
        prefs["theme"] = row["theme"] if row["theme"] in USER_THEMES else "auto"
        prefs["contact"] = row["contact"] or ""
        prefs["notify_email"] = row["notify_email"] or ""
        prefs["notify_discord_id"] = row["notify_discord_id"] or ""
        prefs["notify_email_reports"] = bool(row["notify_email_reports"])
        prefs["notify_email_requests"] = bool(row["notify_email_requests"])
        prefs["notify_email_maintenance"] = bool(row["notify_email_maintenance"])
        prefs["notify_discord_reports"] = bool(row["notify_discord_reports"])
        prefs["notify_discord_requests"] = bool(row["notify_discord_requests"])
        prefs["notify_discord_maintenance"] = bool(row["notify_discord_maintenance"])
        prefs["notify_discord_seerr_events"] = bool(row["notify_discord_seerr_events"])
        prefs["seerr_user_id"] = row["seerr_user_id"] or ""
        prefs["contact_prompt_dismissed"] = bool(row["contact_prompt_dismissed"])
        prefs["notify_email_announcements"] = bool(row["notify_email_announcements"])
        prefs["notify_email_gamesportal"] = bool(row["notify_email_gamesportal"])
        prefs["notify_discord_gamesportal"] = bool(row["notify_discord_gamesportal"])
    else:
        # No row means genuinely unconfigured, not "agrees with the defaults" - see
        # notification_defaults()'s docstring.
        prefs.update(notification_defaults())
    return prefs


# Every column set_user_preferences() can write, and how to coerce it. Named fields
# only: a caller that knows about one setting (the floating theme toggle) must not be
# able to blank out the others just by not mentioning them - which is exactly what a
# "write the whole row" helper would do.
_USER_PREFERENCE_FIELDS = {
    "notify_email": str,
    "notify_discord_id": str,
    "notify_email_reports": lambda v: int(bool(v)),
    "notify_email_requests": lambda v: int(bool(v)),
    "notify_email_maintenance": lambda v: int(bool(v)),
    "notify_discord_reports": lambda v: int(bool(v)),
    "notify_discord_requests": lambda v: int(bool(v)),
    "notify_discord_maintenance": lambda v: int(bool(v)),
    "notify_discord_seerr_events": lambda v: int(bool(v)),
    "notify_email_announcements": lambda v: int(bool(v)),
    "notify_email_gamesportal": lambda v: int(bool(v)),
    "notify_discord_gamesportal": lambda v: int(bool(v)),
    "seerr_user_id": str,
    "contact_prompt_dismissed": lambda v: int(bool(v)),
}


def override_user_preference(field, value):
    """Force-sets one notification toggle for every *existing* user_preferences row,
    discarding each of their own individual choices for it. This is the destructive
    half of the default/override pair - notification_defaults() only ever affects
    someone with no row yet, this reaches everyone who already has one.

    field is whitelisted against _USER_PREFERENCE_FIELDS (never interpolated from raw
    form input) and must be one of NOTIFICATION_TOGGLE_FIELDS - the contact/bookkeeping
    columns in _USER_PREFERENCE_FIELDS have no "default" concept to override with."""
    if field not in NOTIFICATION_TOGGLE_FIELDS:
        raise ValueError(f"Not an overridable notification toggle: {field}")
    coerced = _USER_PREFERENCE_FIELDS[field](value)
    conn = get_db()
    conn.execute(f"UPDATE user_preferences SET {field}=?, updated_at=?", (coerced, now_iso()))
    conn.commit()
    conn.close()


def set_user_preferences(user_id, theme=None, contact=None, **fields):
    """Upsert. Only the named fields are written, so a caller that only knows about
    the theme (the toggle button's endpoint) can't blank out the contact."""
    if not user_id:
        return
    unknown = set(fields) - set(_USER_PREFERENCE_FIELDS)
    if unknown:
        raise ValueError(f"Unknown user preference(s): {sorted(unknown)}")
    current = get_user_preferences(user_id)
    theme = theme if theme in USER_THEMES else current["theme"]
    contact = current["contact"] if contact is None else contact

    values = {}
    for name, coerce in _USER_PREFERENCE_FIELDS.items():
        raw = fields.get(name, current.get(name))
        values[name] = coerce(raw if raw is not None else "")

    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    updates = ", ".join(f"{name}=excluded.{name}" for name in values)
    conn = get_db()
    conn.execute(f"""
        INSERT INTO user_preferences (user_id, theme, contact, updated_at, {columns})
        VALUES (?, ?, ?, ?, {placeholders})
        ON CONFLICT(user_id) DO UPDATE SET theme=excluded.theme, contact=excluded.contact,
                                            updated_at=excluded.updated_at, {updates}
    """, (user_id, theme, contact, now_iso(), *values.values()))
    conn.commit()
    conn.close()


# ---------- Cached Seerr contact details (see user_notify.py) ----------
# Seerr is the source of truth for a person's email and Discord ID - they enter it once
# there, and this portal reads it. What's stored here is a *cache*, replaced wholesale on
# every sync exactly like the Jellyfin user list above, for the same two reasons: the
# admin page and the delivery task must not have to call Seerr, and a Seerr outage must
# not stop notifications going to people whose details were already known.
#
# Keyed by Jellyfin user id, because that's the only link this app will follow (Seerr's
# own jellyfinUserId). A Seerr user with no Jellyfin link simply isn't cached - there is
# no one here to attach them to.
def replace_seerr_contacts(contacts):
    """Full replace, in one transaction. Only ever called after a successful fetch, so a
    failed sync leaves the previous details completely intact."""
    stamp = now_iso()
    conn = get_db()
    try:
        with conn:
            conn.execute("DELETE FROM seerr_contacts")
            conn.executemany("""
                INSERT INTO seerr_contacts (jellyfin_user_id, seerr_user_id, display_name,
                                             email, discord_id, synced_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, [(c["jellyfin_user_id"], str(c["seerr_user_id"]), c.get("display_name", ""),
                   c.get("email", ""), c.get("discord_id", ""), stamp)
                  for c in contacts if c.get("jellyfin_user_id")])
    finally:
        conn.close()


def get_seerr_contact(jellyfin_user_id):
    if not jellyfin_user_id:
        return None
    conn = get_db()
    row = conn.execute("SELECT * FROM seerr_contacts WHERE jellyfin_user_id=?",
                        (jellyfin_user_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def list_seerr_contacts():
    conn = get_db()
    rows = conn.execute("SELECT * FROM seerr_contacts").fetchall()
    conn.close()
    return {r["jellyfin_user_id"]: dict(r) for r in rows}


def upsert_seerr_contact(jellyfin_user_id, seerr_user_id, email=None, discord_id=None,
                          display_name=None):
    """Updates one cached row immediately after a successful write to Seerr, so the new
    value is usable straight away rather than only after the next sync."""
    if not jellyfin_user_id:
        return
    current = get_seerr_contact(jellyfin_user_id) or {}
    conn = get_db()
    conn.execute("""
        INSERT INTO seerr_contacts (jellyfin_user_id, seerr_user_id, display_name, email,
                                     discord_id, synced_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(jellyfin_user_id) DO UPDATE SET
            seerr_user_id=excluded.seerr_user_id, display_name=excluded.display_name,
            email=excluded.email, discord_id=excluded.discord_id, synced_at=excluded.synced_at
    """, (jellyfin_user_id, str(seerr_user_id),
          current.get("display_name", "") if display_name is None else display_name,
          current.get("email", "") if email is None else email,
          current.get("discord_id", "") if discord_id is None else discord_id,
          now_iso()))
    conn.commit()
    conn.close()


def seerr_contacts_synced_at():
    conn = get_db()
    row = conn.execute("SELECT MAX(synced_at) AS s FROM seerr_contacts").fetchone()
    conn.close()
    return row["s"] if row and row["s"] else None


# ---------- Per-user notification queue (see user_notify.py) ----------
# Outbound delivery never happens in the request that triggered it - the request only
# writes a row here, and a scheduled task drains it. Same rule every other outbound
# call in this app follows, and the reason a slow SMTP server can't make an admin's
# "reply" button hang.
MAX_NOTIFICATION_ATTEMPTS = 8
# Minutes to wait after the Nth failure before the next try - about three hours in
# all. Before 2.1.0 a failed row was retried on every run of the 2-minute task and
# given up after 5, so an SMTP server or Discord outage of ten minutes silently lost
# everything queued during it (docs/HISTORY.md -> "Retries that only covered half
# the check").
NOTIFICATION_RETRY_MINUTES = (2, 4, 8, 15, 30, 60, 60)


def enqueue_notification(user_id, event, subject, body, tone=""):
    """Queues one notification. Cheap enough to call from a request handler: one INSERT,
    no network."""
    if not user_id:
        return None
    conn = get_db()
    cur = conn.execute("""
        INSERT INTO notification_queue (user_id, event, subject, body, created_at, tone)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (user_id, event, subject, body, now_iso(), tone or ""))
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def pending_notifications(limit=50):
    """Unsent, oldest first, excluding anything that has already failed too many times -
    a permanently undeliverable row must not block the queue behind it forever."""
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM notification_queue
        WHERE sent_at IS NULL AND attempts < ?
          AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
        ORDER BY created_at LIMIT ?
    """, (MAX_NOTIFICATION_ATTEMPTS, now_iso(), limit)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def mark_notification_sent(notification_id):
    conn = get_db()
    conn.execute("UPDATE notification_queue SET sent_at=?, last_error='' WHERE id=?",
                  (now_iso(), notification_id))
    conn.commit()
    conn.close()


def mark_notification_failed(notification_id, error):
    conn = get_db()
    row = conn.execute("SELECT attempts FROM notification_queue WHERE id=?",
                       (notification_id,)).fetchone()
    attempts = (row["attempts"] if row else 0) + 1
    wait = NOTIFICATION_RETRY_MINUTES[min(attempts, len(NOTIFICATION_RETRY_MINUTES)) - 1]
    next_attempt = (datetime.now(timezone.utc) + timedelta(minutes=wait)).isoformat()
    conn.execute("UPDATE notification_queue SET attempts=?, last_error=?, next_attempt_at=? "
                 "WHERE id=?", (attempts, str(error)[:300], next_attempt, notification_id))
    conn.commit()
    conn.close()


def prune_notification_queue(days=30):
    """Delivered rows are history, not state. Kept briefly so an admin can see that
    something went out, then removed - this table would otherwise grow forever like
    status_history did.

    Rows that were given up on (MAX_NOTIFICATION_ATTEMPTS failures) are history too,
    and used to be kept forever. They go after the same number of days, counted from
    when they were queued since they never got a sent_at. A row still being retried is
    never touched, however old."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = get_db()
    cur = conn.execute("""
        DELETE FROM notification_queue
        WHERE (sent_at IS NOT NULL AND sent_at < ?)
           OR (sent_at IS NULL AND attempts >= ? AND created_at < ?)
    """, (cutoff, MAX_NOTIFICATION_ATTEMPTS, cutoff))
    conn.commit()
    deleted = cur.rowcount
    conn.close()
    return deleted


def recent_notifications(limit=15):
    """The most recent queue entries, for the admin page - so "did that actually go
    out?" is answerable without reading the log."""
    conn = get_db()
    rows = conn.execute("""
        SELECT * FROM notification_queue ORDER BY created_at DESC, id DESC LIMIT ?
    """, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def notification_queue_summary():
    """Counts for the admin page: waiting, sent, and given up on."""
    conn = get_db()
    row = conn.execute("""
        SELECT
          SUM(CASE WHEN sent_at IS NULL AND attempts < ? THEN 1 ELSE 0 END) AS pending,
          SUM(CASE WHEN sent_at IS NOT NULL THEN 1 ELSE 0 END) AS sent,
          SUM(CASE WHEN sent_at IS NULL AND attempts >= ? THEN 1 ELSE 0 END) AS failed
        FROM notification_queue
    """, (MAX_NOTIFICATION_ATTEMPTS, MAX_NOTIFICATION_ATTEMPTS)).fetchone()
    conn.close()
    return {"pending": row["pending"] or 0, "sent": row["sent"] or 0, "failed": row["failed"] or 0}


def users_opted_into(*fields):
    """Jellyfin user ids who have switched at least one of `fields` on. Used for the
    broadcast-style events (maintenance), where the alternative is reading every user's
    preferences one at a time. Takes several fields (OR'd) because maintenance is now
    split into notify_email_maintenance/notify_discord_maintenance - someone who wants
    it via either channel needs to be queued, and deliver() decides per-channel from
    there. Every name is checked against the same whitelist set_user_preferences() uses,
    so building the WHERE clause from them carries no injection risk."""
    unknown = [f for f in fields if f not in _USER_PREFERENCE_FIELDS]
    if unknown:
        raise ValueError(f"Unknown user preference(s): {unknown}")
    conn = get_db()
    where = " OR ".join(f"{f}=1" for f in fields)
    rows = conn.execute(f"SELECT user_id FROM user_preferences WHERE {where}").fetchall()
    ids = [r["user_id"] for r in rows]

    # A user with no user_preferences row at all follows the admin's defaults - that is
    # exactly what get_user_preferences() reports for them, and therefore what their own
    # account page renders. Reading only the table above contradicted that: the box
    # showed as ticked and the notification was never queued, so an admin default of
    # "on" (notify_email_announcements ships that way) silently reached nobody who had
    # never opened their account page. Only asked when a default actually applies, so
    # the common case still runs one query.
    defaults = notification_defaults()
    if any(defaults.get(f) for f in fields):
        ids.extend(r["id"] for r in conn.execute("""
            SELECT j.id FROM jellyfin_users j
            LEFT JOIN user_preferences p ON p.user_id = j.id
            WHERE p.user_id IS NULL
        """).fetchall())
    conn.close()
    return ids


def user_id_for_seerr_user(seerr_user_id):
    """The Jellyfin user who has linked this Seerr account, or None. Only ever finds a
    link that was established from Seerr's own jellyfinUserId - never a guess."""
    if not seerr_user_id:
        return None
    conn = get_db()
    row = conn.execute("SELECT user_id FROM user_preferences WHERE seerr_user_id=?",
                        (str(seerr_user_id),)).fetchone()
    conn.close()
    return row["user_id"] if row else None
