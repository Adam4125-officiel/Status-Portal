import atexit
import os
import shutil
import tempfile
import threading

import pytest

# Nothing a test run does may land in the repository's own instance/ - on a developer's
# machine that is their real portal. Two things used to:
#  * config.py writes instance/secret_key on import when PORTAL_SECRET_KEY is unset, so a
#    fixed key is set before anything imports config (the test of that code sets its own);
#  * a thread still running when its test ends - a notify_async() alert, say - reads
#    db.DB_PATH after isolated_db has restored it. The "restored" value is now this
#    throwaway file, never instance/portal.db.
os.environ.setdefault("PORTAL_SECRET_KEY", "test-suite-secret-key")

import db  # noqa: E402

_STRAY_DIR = tempfile.mkdtemp(prefix="status-portal-tests-")
db.DB_PATH = os.path.join(_STRAY_DIR, "stray.db")
# Removed when the run ends: every run used to leave one of these behind in the temp
# directory, forever. ignore_errors because a late daemon thread may still hold it.
atexit.register(shutil.rmtree, _STRAY_DIR, ignore_errors=True)

import admin_search as admin_search_module  # noqa: E402
import app as app_module  # noqa: E402
import health as health_module  # noqa: E402
import integrations as integrations_module  # noqa: E402
import media_search as media_search_module  # noqa: E402
import monitoring as monitoring_module  # noqa: E402
import scheduler as scheduler_module  # noqa: E402
import updater as updater_module  # noqa: E402
import user_notify as user_notify_module  # noqa: E402


def _reset_module_state():
    """Every module-level global that would otherwise outlive a single test.

    Centralised here rather than reset ad-hoc inside individual tests, because the
    ad-hoc version only protects the tests that remembered to do it - and a leaked
    cache doesn't fail loudly, it makes some *later* test read the previous test's
    data and pass or fail for the wrong reason.

    Where a module already owns a clear_caches()/clear_update_cache() helper (the
    same ones the admin panel's clear-caches button calls), that helper is used
    instead of poking at its globals from here: a cache added to that module later is
    then covered by these tests automatically, with no matching edit needed in this
    file. tests/test_conventions.py enforces that every such global is named here."""
    # app.py's own caches and rate-limit counters, which have no shared helper: the
    # clear-caches button deliberately doesn't reset login/report throttling.
    app_module._uptime_cache["value"] = {}
    app_module._uptime_cache["fetched_at"] = 0.0
    app_module._uptime_strip_cache["value"] = {}
    app_module._uptime_strip_cache["html"] = {}
    app_module._uptime_strip_cache["fetched_at"] = 0.0
    app_module._asset_salt["value"] = None
    app_module._login_throttle.reset()
    app_module._step_up_throttle.reset()
    app_module._user_login_throttle.reset()
    app_module._report_throttle.reset()
    app_module._user_login_slots = threading.BoundedSemaphore(app_module.USER_LOGIN_MAX_CONCURRENT)
    # Modules that own their own clearing.
    health_module.clear_caches()
    integrations_module.clear_caches()
    monitoring_module.clear_caches()
    # Not part of clear_caches() on purpose (a re-init leaks driver memory), so tests
    # reset the NVML "initialised" flag themselves.
    monitoring_module._nvml_state["initialised"] = False
    scheduler_module.clear_caches()
    updater_module.clear_update_cache()
    user_notify_module.clear_caches()
    admin_search_module.clear_caches()
    media_search_module.clear_caches()


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    """Points db.py at a fresh, empty SQLite file per test instead of the real
    instance/portal.db - tests never touch real data and never see each other's."""
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_portal.db"))
    db.init_db()
    _reset_module_state()
    return db.DB_PATH


@pytest.fixture
def client(isolated_db, monkeypatch):
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c
