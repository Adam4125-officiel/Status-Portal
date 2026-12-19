import io
import os
from datetime import datetime, timedelta, timezone
import platform
import re
import sqlite3
import tempfile
import time
import zipfile

import pyotp
import pytest
from werkzeug.security import check_password_hash, generate_password_hash

import admin_search
import app as app_module
import db
import health as health_module
import notifications
import routes.api as routes_api
import scheduler
import twofactor
import updater


def _admin_login_locked(remote_addr="127.0.0.1"):
    """Whether the admin password step is locked for this client. The lockout is per
    client now, so the check needs a request (the test client's default address is
    127.0.0.1)."""
    with app_module.app.test_request_context(environ_base={"REMOTE_ADDR": remote_addr}):
        return app_module._login_locked()


def _visitor_login_locked(remote_addr="127.0.0.1"):
    with app_module.app.test_request_context(environ_base={"REMOTE_ADDR": remote_addr}):
        return app_module._user_login_locked()


def db_all_incident_ids():
    """Every incident id currently in the DB, newest first - stands in for "the
    ids the page is currently displaying" in the /api/incidents/more tests."""
    return [i["id"] for i in db.list_incidents()]


def _extract_csrf_token(html):
    match = re.search(r'name="csrf-token" content="([^"]+)"', html.decode())
    assert match, "csrf-token meta tag not found in response"
    return match.group(1)


def test_csrf_protection_rejects_missing_or_wrong_token(isolated_db, monkeypatch):
    """Dedicated test of the actual CSRF mechanism using a client that does NOT set
    TESTING=True (unlike the shared `client` fixture, which deliberately bypasses
    this check - see _check_csrf()'s docstring in app.py) - this is the one test
    that exercises the real protection rather than relying on it being disabled."""
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    with app_module.app.test_client() as c:
        get_resp = c.get("/admin/login")
        token = _extract_csrf_token(get_resp.data)

        # No token at all.
        resp = c.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
        assert resp.status_code == 400

        # Wrong token.
        resp = c.post("/admin/login", data={
            "password": "testpass1234", "confirm": "testpass1234", "csrf_token": "wrong"})
        assert resp.status_code == 400

        # Correct token - request succeeds normally.
        resp = c.post("/admin/login", data={
            "password": "testpass1234", "confirm": "testpass1234", "csrf_token": token})
        assert resp.status_code == 302


def test_logout_is_post_only_and_visitor_logout_is_csrf_protected(isolated_db, monkeypatch):
    """A link or a prefetch must not sign anybody out, and a cross-site form must not
    either. The sign-out buttons render as forms the CSRF script can complete."""
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    with app_module.app.test_client() as c:
        assert c.get("/logout").status_code == 405
        assert c.get("/admin/logout").status_code == 405
        # An anonymous public page carries no token (it would set a cookie); the
        # sign-in page has a form, so it does.
        token = _extract_csrf_token(c.get("/admin/login").data)
        assert c.post("/logout").status_code == 400
        assert c.post("/admin/logout").status_code == 400
        assert c.post("/logout", data={"csrf_token": token}).status_code == 302
        assert c.post("/admin/logout", data={"csrf_token": token}).status_code == 302


def test_compute_overall_status():
    assert app_module.compute_overall_status([]) == "operational"
    assert app_module.compute_overall_status([{"status": "operational"}, {"status": "degraded"}]) == "degraded"
    assert app_module.compute_overall_status([{"status": "down"}, {"status": "maintenance"}]) == "down"
    assert app_module.compute_overall_status([{"status": "maintenance"}]) == "maintenance"
    assert app_module.compute_overall_status([{"status": "operational"}, {"status": "slow"}]) == "slow"


def test_compute_overall_status_ignores_flagged_services():
    services = [
        {"status": "down", "ignore_in_overall_status": 1},
        {"status": "operational", "ignore_in_overall_status": 0},
    ]
    assert app_module.compute_overall_status(services) == "operational"

    # A down, non-ignored service among the rest still reports down as normal.
    services[1]["status"] = "down"
    services[1]["ignore_in_overall_status"] = 0
    assert app_module.compute_overall_status(services) == "down"

    # Every service ignored -> nothing left to aggregate over -> operational.
    assert app_module.compute_overall_status(
        [{"status": "down", "ignore_in_overall_status": 1}]) == "operational"
    assert app_module.compute_overall_status([{"status": "slow"}, {"status": "degraded"}]) == "degraded"


class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code
        self.closed = False

    def close(self):
        self.closed = True


def test_check_status_for_response_only_5xx_is_degraded():
    # A 401/403 login prompt (e.g. Bazarr's Basic Auth) or a 404 still means the
    # server answered - only an actual server-side (5xx) error counts against it.
    assert health_module._check_status_for_response(_FakeResponse(200), 50, None) == "operational"
    assert health_module._check_status_for_response(_FakeResponse(401), 50, None) == "operational"
    assert health_module._check_status_for_response(_FakeResponse(403), 50, None) == "operational"
    assert health_module._check_status_for_response(_FakeResponse(404), 50, None) == "operational"
    assert health_module._check_status_for_response(_FakeResponse(500), 50, None) == "degraded"
    assert health_module._check_status_for_response(_FakeResponse(503), 50, None) == "degraded"


def test_check_status_for_response_502_is_down():
    # 502 means whatever's in front of the service (reverse proxy/gateway)
    # couldn't reach it - treated as "down", not "degraded", unlike other 5xx.
    assert health_module._check_status_for_response(_FakeResponse(502), 50, None) == "down"
    assert health_module._check_status_for_response(_FakeResponse(502), 5000, 2000) == "down"


def test_check_status_for_response_slow_threshold():
    assert health_module._check_status_for_response(_FakeResponse(200), 100, 2000) == "operational"
    assert health_module._check_status_for_response(_FakeResponse(200), 2500, 2000) == "slow"
    assert health_module._check_status_for_response(_FakeResponse(200), 2500, None) == "operational"
    # A slow response that's also a server error stays degraded, not slow.
    assert health_module._check_status_for_response(_FakeResponse(500), 2500, 2000) == "degraded"


def test_enrich_services_attaches_grace_and_retry_flags(isolated_db):
    sid = db.list_services()[0]["id"]
    db.update_service(sid, {**db.get_service(sid), "startup_grace_seconds": 999999})

    services = app_module._enrich_services(db.list_services())
    service = next(s for s in services if s["id"] == sid)
    assert service["in_grace_period"] is True
    assert service["retrying"] is False

    health_module._retry_in_progress.add(sid)
    try:
        services = app_module._enrich_services(db.list_services())
        service = next(s for s in services if s["id"] == sid)
        assert service["retrying"] is True
    finally:
        health_module._retry_in_progress.discard(sid)


def test_within_grace_period(monkeypatch):
    monkeypatch.setattr(health_module, "_APP_START", app_module.time.monotonic())
    assert health_module._within_grace_period({"startup_grace_seconds": 60}) is True
    assert health_module._within_grace_period({"startup_grace_seconds": 0}) is False
    assert health_module._within_grace_period({"startup_grace_seconds": None}) is False

    monkeypatch.setattr(health_module, "_APP_START", app_module.time.monotonic() - 120)
    assert health_module._within_grace_period({"startup_grace_seconds": 60}) is False


def test_a_health_check_never_downloads_the_body():
    """Against a real server: the verdict only needs the status line, so the check
    returns once the headers are in. The server here sends its headers and then takes
    ten seconds over a large body - reading that body would take ten seconds and, past
    the 5s read timeout, turn a perfectly healthy service "down"."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(10 * 1024 * 1024))
            self.end_headers()
            self.wfile.flush()
            try:
                for _ in range(10):
                    time.sleep(1)
                    self.wfile.write(b"x" * (1024 * 1024))
            except (BrokenPipeError, ConnectionResetError):
                pass    # the check hung up without reading, which is the point

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        started = time.monotonic()
        status, elapsed_ms = health_module._run_single_check(
            f"http://127.0.0.1:{server.server_port}/", slow_threshold_ms=None)
        took = time.monotonic() - started
    finally:
        server.shutdown()
    assert status == "operational"
    assert took < 3, f"took {took:.1f}s - the body was downloaded"
    assert elapsed_ms is not None and elapsed_ms < 3000


def test_a_health_check_response_is_always_closed(monkeypatch):
    responses = []

    def fake_get(url, timeout, **kwargs):
        assert kwargs.get("stream") is True
        responses.append(_FakeResponse(503))
        return responses[-1]

    monkeypatch.setattr(health_module.requests, "get", fake_get)
    assert health_module._run_single_check("http://x", None)[0] == "degraded"
    assert responses[0].closed is True


def test_check_service_status_no_retry_marks_down_on_first_failure(monkeypatch):
    calls = []

    def fake_get(url, timeout, **kwargs):
        calls.append(url)
        raise health_module.requests.RequestException("connection refused")

    monkeypatch.setattr(health_module.requests, "get", fake_get)
    sleeps = []
    monkeypatch.setattr(app_module.time, "sleep", lambda s: sleeps.append(s))

    service = {"check_url": "http://x", "slow_threshold_ms": None, "retry_count": 0,
               "retry_interval_seconds": 5}
    status, elapsed_ms = health_module._check_service_status(service)

    assert status == "down"
    assert elapsed_ms is None
    assert len(calls) == 1  # no retries when retry_count is 0 - same as historical behavior
    assert sleeps == []


def test_check_service_status_retries_and_recovers(monkeypatch):
    """A blip that resolves itself on the second attempt should never reach 'down'
    at all - this is the whole point of the retry feature."""
    responses = [
        health_module.requests.RequestException("timeout"),
        _FakeResponse(200),
    ]

    def fake_get(url, timeout, **kwargs):
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(health_module.requests, "get", fake_get)
    sleeps = []
    monkeypatch.setattr(app_module.time, "sleep", lambda s: sleeps.append(s))

    service = {"check_url": "http://x", "slow_threshold_ms": None, "retry_count": 3,
               "retry_interval_seconds": 10}
    status, elapsed_ms = health_module._check_service_status(service)

    assert status == "operational"
    assert sleeps == [10]  # stopped retrying the moment it recovered - not all 3 attempts


def test_check_service_status_tracks_retry_in_progress(monkeypatch):
    """While mid-retry (between attempts), the service's id must be visible in
    _retry_in_progress - this is what index() reads to show a "retrying" badge -
    and must be cleared again once the check finishes either way."""
    responses = [
        health_module.requests.RequestException("timeout"),
        _FakeResponse(200),
    ]

    def fake_get(url, timeout, **kwargs):
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(health_module.requests, "get", fake_get)
    seen_during_sleep = []

    def fake_sleep(seconds):
        seen_during_sleep.append(42 in health_module._retry_in_progress)

    monkeypatch.setattr(app_module.time, "sleep", fake_sleep)

    service = {"id": 42, "check_url": "http://x", "slow_threshold_ms": None,
               "retry_count": 3, "retry_interval_seconds": 10}
    health_module._check_service_status(service)

    assert seen_during_sleep == [True]
    assert 42 not in health_module._retry_in_progress  # cleared once the check finished


def test_check_service_status_exhausts_all_retries_then_down(monkeypatch):
    monkeypatch.setattr(health_module.requests, "get",
                         lambda url, timeout, **kw: (_ for _ in ()).throw(health_module.requests.RequestException("down")))
    sleeps = []
    monkeypatch.setattr(app_module.time, "sleep", lambda s: sleeps.append(s))

    service = {"check_url": "http://x", "slow_threshold_ms": None, "retry_count": 2,
               "retry_interval_seconds": 3}
    status, elapsed_ms = health_module._check_service_status(service)

    assert status == "down"
    assert sleeps == [3, 3]  # both retries used, still down


def test_group_services():
    services = [
        {"group_name": "Media", "name": "Jellyfin"},
        {"group_name": "", "name": "Router"},
        {"group_name": "Media", "name": "Sonarr"},
    ]
    groups = app_module._group_services(services)
    assert [g["name"] for g in groups] == ["Media", ""]
    assert [s["name"] for s in groups[0]["services"]] == ["Jellyfin", "Sonarr"]
    assert [s["name"] for s in groups[1]["services"]] == ["Router"]


def test_richtext_filter():
    out = str(app_module.richtext_filter("**bold** http://example.com <script>alert(1)</script>"))
    assert "<strong>bold</strong>" in out
    assert '<a href="http://example.com"' in out
    assert "<script>" not in out  # escaped, never executed


def test_first_run_password_creation(client):
    resp = client.post("/admin/login", data={"password": "short"}, follow_redirects=True)
    assert b"at least 12 characters" in resp.data
    assert db.get_setting("admin_password_hash") is None

    resp = client.post("/admin/login", data={"password": "goodpass1234", "confirm": "goodpass1234"})
    assert resp.status_code == 302
    assert db.get_setting("admin_password_hash") is not None


@pytest.mark.parametrize("addr", ["127.0.0.1", "::1", "192.168.1.20", "10.0.0.5",
                                  "100.101.102.103", "fd7a:115c:a1e0::1", "::ffff:192.168.1.5"])
def test_first_run_setup_is_allowed_from_this_machine_or_the_local_network(client, addr):
    """Loopback, private ranges and Tailscale (100.64.0.0/10, not "private" to
    ipaddress) are where an admin sets up their own portal from."""
    resp = client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"},
                       environ_base={"REMOTE_ADDR": addr})
    assert resp.status_code == 302
    assert db.get_setting("admin_password_hash") is not None


# Real public addresses: ipaddress counts the documentation ranges (203.0.113.0/24
# and friends) as private, so they would prove nothing here.
@pytest.mark.parametrize("addr", ["1.1.1.1", "8.8.8.8", "2001:4860:4860::8888", "not-an-ip"])
def test_first_run_setup_is_refused_from_the_internet(client, addr):
    """With a tunnel up, whoever reached a fresh install's login page first could
    claim the admin account."""
    resp = client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"},
                       environ_base={"REMOTE_ADDR": addr}, follow_redirects=True)
    assert b"from this machine or your local network" in resp.data
    assert db.get_setting("admin_password_hash") is None
    assert client.get("/admin/services").status_code == 302


@pytest.mark.parametrize("header", ["X-Forwarded-For", "CF-Connecting-IP", "X-Real-IP", "Forwarded"])
def test_first_run_setup_through_an_undeclared_proxy_is_refused(client, monkeypatch, header):
    """cloudflared on the same host connects from 127.0.0.1 for every internet
    visitor. Without BEHIND_PROXY a forwarding header means the real client is
    unknown, so setup is refused rather than trusting the loopback address."""
    monkeypatch.setattr(app_module.config, "BEHIND_PROXY", False)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"},
                headers={header: "1.1.1.1"})
    assert db.get_setting("admin_password_hash") is None


def test_first_run_setup_behind_a_declared_proxy_uses_the_forwarded_address(client, monkeypatch):
    """With BEHIND_PROXY, ProxyFix has already turned X-Forwarded-For into
    remote_addr, so that is what's judged - here simulated by setting it directly."""
    monkeypatch.setattr(app_module.config, "BEHIND_PROXY", True)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"},
                headers={"X-Forwarded-For": "1.1.1.1"}, environ_base={"REMOTE_ADDR": "1.1.1.1"})
    assert db.get_setting("admin_password_hash") is None
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"},
                headers={"X-Forwarded-For": "192.168.1.7"}, environ_base={"REMOTE_ADDR": "192.168.1.7"})
    assert db.get_setting("admin_password_hash") is not None


def test_the_first_run_guard_does_not_affect_a_normal_login(client):
    """Once a password exists, signing in from anywhere works exactly as before."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/logout")
    resp = client.post("/admin/login", data={"password": "testpass1234"},
                       environ_base={"REMOTE_ADDR": "1.1.1.1"}, headers={"CF-Connecting-IP": "1.1.1.1"})
    assert resp.status_code == 302
    assert client.get("/admin/services").status_code == 200


def test_login_lockout(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/logout")

    for _ in range(5):
        client.post("/admin/login", data={"password": "wrong"})

    resp = client.post("/admin/login", data={"password": "testpass1234"}, follow_redirects=True)
    assert b"Too many failed attempts" in resp.data


def test_admin_requires_login(client):
    resp = client.get("/admin/services")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


_HOSTILE_NEXT_VALUES = ("https://evil.invalid/phish", "//evil.invalid/x", "/\\evil.invalid/x",
                        "/\tevil", "/\r\nLocation: https://evil.invalid", "evil.invalid")


@pytest.mark.parametrize("raw", _HOSTILE_NEXT_VALUES)
def test_safe_next_url_refuses_anything_that_could_leave_the_site(raw):
    assert app_module._safe_next_url(raw) is None


def test_safe_next_url_keeps_a_relative_path_intact():
    assert app_module._safe_next_url("/admin/settings?tab=general#x") == "/admin/settings?tab=general#x"
    assert app_module._safe_next_url("") is None
    assert app_module._safe_next_url(None) is None


def test_admin_login_next_cannot_redirect_off_site(client):
    """/admin/login?next= used to be honoured verbatim - a genuine portal link that
    lands the admin on a look-alike page right after a real login."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    for hostile in _HOSTILE_NEXT_VALUES:
        client.post("/admin/logout")
        resp = client.post("/admin/login", query_string={"next": hostile},
                            data={"password": "testpass1234"})
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/admin"), hostile


def test_admin_login_next_cannot_redirect_off_site_through_the_totp_step(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()
    for hostile in ("https://evil.invalid/phish", "/\\evil.invalid/x"):
        client.post("/admin/logout")
        client.post("/admin/login", query_string={"next": hostile}, data={"password": "testpass1234"})
        resp = client.post("/admin/login", data={"totp_code": pyotp.TOTP(secret).now()})
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/admin"), hostile


def test_admin_login_relative_next_is_still_honoured_on_both_paths(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/logout")
    resp = client.post("/admin/login", query_string={"next": "/admin/settings"},
                        data={"password": "testpass1234"})
    assert resp.headers["Location"].endswith("/admin/settings")

    secret = _enable_totp_directly()
    client.post("/admin/logout")
    client.post("/admin/login", query_string={"next": "/admin/integrations"},
                 data={"password": "testpass1234"})
    resp = client.post("/admin/login", data={"totp_code": pyotp.TOTP(secret).now()})
    assert resp.headers["Location"].endswith("/admin/integrations")


def _enable_totp_directly(secret=None):
    secret = secret or twofactor.generate_secret()
    db.set_setting("admin_totp_secret", secret)
    db.set_setting("admin_totp_enabled", "1")
    return secret


def test_login_with_2fa_requires_second_step(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()
    client.post("/admin/logout")

    # Correct password alone must not log in yet - a second, code-entry step follows.
    resp = client.post("/admin/login", data={"password": "testpass1234"}, follow_redirects=True)
    assert b"Two-factor code" in resp.data
    resp = client.get("/admin/services")
    assert resp.status_code == 302  # still not logged in

    resp = client.post("/admin/login", data={"totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    resp = client.get("/admin/services")
    assert resp.status_code == 200  # now actually logged in


def test_login_with_2fa_wrong_code_does_not_grant_access(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    _enable_totp_directly()
    client.post("/admin/logout")
    client.post("/admin/login", data={"password": "testpass1234"})

    resp = client.post("/admin/login", data={"totp_code": "000000"}, follow_redirects=True)
    assert b"Incorrect code" in resp.data
    resp = client.get("/admin/services")
    assert resp.status_code == 302  # still not logged in


def test_the_2fa_step_expires_five_minutes_after_the_password(client):
    """A session that has passed the password step but not the code step used to stay
    replayable forever. Past 5 minutes the login starts over at the password."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()
    client.post("/admin/logout")
    client.post("/admin/login", data={"password": "testpass1234"})
    with client.session_transaction() as sess:
        assert sess["awaiting_totp"] > 0
        sess["awaiting_totp"] = time.time() - 301

    resp = client.post("/admin/login", data={"totp_code": pyotp.TOTP(secret).now()},
                       follow_redirects=True)
    assert resp.status_code == 200
    assert b"Two-factor code" not in resp.data
    assert client.get("/admin/services").status_code == 302
    with client.session_transaction() as sess:
        assert "awaiting_totp" not in sess

    # Inside the window the same code step still completes.
    client.post("/admin/login", data={"password": "testpass1234"})
    assert client.post("/admin/login",
                       data={"totp_code": pyotp.TOTP(secret).now()}).status_code == 302
    assert client.get("/admin/services").status_code == 200


def test_login_without_2fa_stays_single_step(client):
    """Regression guard: 2FA must remain fully optional - a fresh install with it
    never touched logs in from the password step alone, same as before it existed."""
    resp = client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    assert resp.status_code == 302
    resp = client.get("/admin/services")
    assert resp.status_code == 200


def test_admin_2fa_page_shows_disabled_by_default(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/2fa")
    assert b"Disabled" in resp.data
    assert b"Strongly recommended" in resp.data


def test_admin_2fa_enroll_and_enable_flow(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/2fa/enable")
    assert resp.status_code == 200
    assert b"<svg" in resp.data

    with client.session_transaction() as sess:
        secret = sess["pending_totp_secret"]

    resp = client.post("/admin/2fa/enable", data={"totp_code": pyotp.TOTP(secret).now(),
                                                   "current_password": "testpass1234"})
    assert resp.status_code == 302
    assert twofactor.is_enabled() is True

    resp = client.get("/admin/2fa")
    assert b"Enabled" in resp.data


def test_admin_2fa_enroll_wrong_code_does_not_enable(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.get("/admin/2fa/enable")
    resp = client.post("/admin/2fa/enable", data={"totp_code": "000000",
                                                   "current_password": "testpass1234"},
                       follow_redirects=True)
    assert b"Incorrect code" in resp.data
    assert twofactor.is_enabled() is False


def test_admin_2fa_enroll_post_without_a_prior_get_does_not_crash(client):
    """Regression test for a real 500 caught by live testing: a POST to this route
    with no pending secret in the session at all (e.g. it expired between GET and
    POST, or a direct POST) used to raise a bare KeyError instead of recovering."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/2fa/enable", data={"totp_code": "000000",
                                                   "current_password": "testpass1234"},
                       follow_redirects=True)
    assert resp.status_code == 200
    assert b"Incorrect code" in resp.data
    assert twofactor.is_enabled() is False


def test_enabling_2fa_needs_the_current_password(client):
    """A stolen session cookie alone used to be able to enrol the thief's authenticator:
    enabling rotates the session epoch, so the real admin was signed out, and their
    password no longer got them in without the thief's code (audit #S4). A wrong
    password counts against the step-up budget."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.get("/admin/2fa/enable")
    with client.session_transaction() as sess:
        secret = sess["pending_totp_secret"]

    resp = client.post("/admin/2fa/enable", data={"totp_code": pyotp.TOTP(secret).now()},
                       follow_redirects=True)
    assert b"Incorrect password" in resp.data
    resp = client.post("/admin/2fa/enable", data={"totp_code": pyotp.TOTP(secret).now(),
                                                   "current_password": "guess"},
                       follow_redirects=True)
    assert b"Incorrect password" in resp.data
    assert twofactor.is_enabled() is False
    assert app_module._step_up_throttle.count(app_module._STEP_UP_KEY) == 2

    for _ in range(app_module.STEP_UP_LOCKOUT_THRESHOLD):
        client.post("/admin/2fa/enable", data={"totp_code": "1", "current_password": "guess"})
    resp = client.post("/admin/2fa/enable", data={"totp_code": pyotp.TOTP(secret).now(),
                                                   "current_password": "testpass1234"},
                       follow_redirects=True)
    assert b"Too many incorrect attempts" in resp.data
    assert twofactor.is_enabled() is False


def test_admin_2fa_disable_requires_correct_code(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    resp = client.post("/admin/2fa/disable", data={"totp_code": "000000"}, follow_redirects=True)
    assert b"was not disabled" in resp.data
    assert twofactor.is_enabled() is True

    resp = client.post("/admin/2fa/disable", data={"totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    assert twofactor.is_enabled() is False


def test_admin_2fa_disable_wrong_codes_share_the_step_up_lockout(client):
    """With a stolen session cookie this form used to be an unthrottled guessing
    loop. Wrong codes now fill the same step-up budget as the login page's code step,
    and once locked even the right code is refused."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    for _ in range(app_module.STEP_UP_LOCKOUT_THRESHOLD):
        client.post("/admin/2fa/disable", data={"totp_code": "000000"})
    assert app_module._step_up_locked() is True

    resp = client.post("/admin/2fa/disable",
                        data={"totp_code": pyotp.TOTP(secret).now()}, follow_redirects=True)
    assert b"Too many incorrect attempts" in resp.data
    assert twofactor.is_enabled() is True


def test_admin_2fa_disable_success_resets_the_lockout_counter(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()
    client.post("/admin/2fa/disable", data={"totp_code": "000000"})
    assert app_module._step_up_throttle.count(app_module._STEP_UP_KEY) == 1

    client.post("/admin/2fa/disable", data={"totp_code": pyotp.TOTP(secret).now()})
    assert twofactor.is_enabled() is False
    assert app_module._step_up_throttle.count(app_module._STEP_UP_KEY) == 0


def test_a_totp_code_used_to_log_in_also_works_for_an_immediate_step_up(client, monkeypatch):
    """A code works for its whole validity window, not once: logging in and then
    straight away restarting (or updating, or restoring) takes the same code twice."""
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: calls.append(action) or (True, "Host restart command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()
    client.post("/admin/logout")
    code = pyotp.TOTP(secret).now()
    client.post("/admin/login", data={"password": "testpass1234"})
    assert client.post("/admin/login", data={"totp_code": code}).status_code == 302

    client.post("/admin/resources/host-control", data={"action": "restart", "totp_code": code})
    assert calls == ["restart"]


def test_admin_2fa_enable_is_refused_while_2fa_is_already_enabled(client):
    """A stolen session cookie must not be able to re-enrol 2FA onto the attacker's
    own authenticator: that would pass every _require_totp() step-up from then on
    and lock the real admin's device out. GET and POST are both refused, and the
    stored secret survives even a POST carrying a valid code for a planted secret."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    resp = client.get("/admin/2fa/enable")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/admin/2fa")
    with client.session_transaction() as sess:
        assert "pending_totp_secret" not in sess

    attacker_secret = twofactor.generate_secret()
    with client.session_transaction() as sess:
        sess["pending_totp_secret"] = attacker_secret
    resp = client.post("/admin/2fa/enable",
                        data={"totp_code": pyotp.TOTP(attacker_secret).now()}, follow_redirects=True)
    assert b"already enabled" in resp.data
    assert db.get_setting("admin_totp_secret") == secret
    assert twofactor.is_enabled() is True


def test_admin_host_control_step_up_2fa_blocks_without_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: calls.append(action) or (True, "Host restart command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    _enable_totp_directly()

    resp = client.post("/admin/resources/host-control", data={"action": "restart"}, follow_redirects=True)
    assert b"2FA code" in resp.data
    assert calls == []  # control_host must never have been called


def test_admin_host_control_step_up_2fa_allows_with_correct_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: calls.append(action) or (True, "Host restart command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    resp = client.post("/admin/resources/host-control",
                        data={"action": "restart", "totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    assert calls == ["restart"]


def test_require_totp_step_up_shares_the_login_code_step_budget(client, monkeypatch):
    """_require_totp() must throttle against the same step-up budget the login page's
    own TOTP step uses, not accept unlimited guesses against a stolen/replayed session
    cookie."""
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: calls.append(action) or (True, "Host restart command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    _enable_totp_directly()

    for _ in range(app_module.STEP_UP_LOCKOUT_THRESHOLD):
        client.post("/admin/resources/host-control", data={"action": "restart", "totp_code": "000000"})
    assert app_module._step_up_locked() is True
    assert calls == []

    resp = client.post("/admin/resources/host-control",
                        data={"action": "restart", "totp_code": "000000"}, follow_redirects=True)
    assert b"Too many incorrect attempts" in resp.data
    assert calls == []


def test_wrong_step_up_codes_lock_the_login_code_step_but_not_the_password_step(
        client, monkeypatch):
    """The step-up gate and the login page's code step guard the same admin identity
    with one budget, so wrong step-up codes lock the code step too. The password step
    is a separate, per-client budget: a cookie thief guessing codes does not lock the
    admin out of typing their password."""
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: (True, "Host restart command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()
    for _ in range(app_module.STEP_UP_LOCKOUT_THRESHOLD):
        client.post("/admin/resources/host-control", data={"action": "restart", "totp_code": "000000"})
    assert app_module._step_up_locked() is True

    other_client = app_module.app.test_client()
    resp = other_client.post("/admin/login", data={"password": "testpass1234"}, follow_redirects=True)
    assert b"Too many failed attempts" not in resp.data  # the password step answers
    resp = other_client.post("/admin/login", data={"totp_code": pyotp.TOTP(secret).now()},
                             follow_redirects=True)
    assert b"Too many failed attempts" in resp.data       # the code step is locked


def test_a_stranger_guessing_passwords_cannot_lock_the_admin_out(client, monkeypatch):
    """The audit's #S2: the login lockout used to be one process-wide counter, so five
    wrong passwords from anyone locked the admin's own login - and their 2FA step-ups -
    for five minutes, as often as the stranger liked. Now it is per client."""
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: calls.append(action) or (True, "Host restart command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    stranger = app_module.app.test_client()
    for _ in range(app_module.LOGIN_LOCKOUT_THRESHOLD + 3):
        stranger.post("/admin/login", data={"password": "wrong"},
                      environ_base={"REMOTE_ADDR": "198.51.100.7"})
    resp = stranger.post("/admin/login", data={"password": "testpass1234"}, follow_redirects=True,
                         environ_base={"REMOTE_ADDR": "198.51.100.7"})
    assert b"Too many failed attempts" in resp.data  # the stranger is locked out...

    admin = app_module.app.test_client()
    resp = admin.post("/admin/login", data={"password": "testpass1234"},
                      environ_base={"REMOTE_ADDR": "192.0.2.10"})
    assert b"Too many failed attempts" not in resp.data  # ...the admin is not
    client.post("/admin/resources/host-control",
                data={"action": "restart", "totp_code": pyotp.TOTP(secret).now()})
    assert calls == ["restart"]  # and step-ups still work


def test_the_global_login_backstop_still_catches_a_spread_out_guessing_run(client):
    """Per-client budgets alone would let a guesser with many addresses try forever;
    every client's failures together still lock the login once they reach the global
    threshold."""
    _login_admin(client)
    stranger = app_module.app.test_client()
    for n in range(app_module.LOGIN_GLOBAL_LOCKOUT_THRESHOLD):
        stranger.post("/admin/login", data={"password": "wrong"},
                      environ_base={"REMOTE_ADDR": f"198.51.100.{n + 1}"})
    resp = app_module.app.test_client().post(
        "/admin/login", data={"password": "testpass1234"}, follow_redirects=True,
        environ_base={"REMOTE_ADDR": "192.0.2.10"})
    assert b"Too many failed attempts" in resp.data


def test_require_totp_success_resets_the_lockout_counter(client, monkeypatch):
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: (True, "Host restart command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    client.post("/admin/resources/host-control", data={"action": "restart", "totp_code": "000000"})
    assert app_module._step_up_throttle.count(app_module._STEP_UP_KEY) == 1

    resp = client.post("/admin/resources/host-control",
                        data={"action": "restart", "totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    assert app_module._step_up_throttle.count(app_module._STEP_UP_KEY) == 0


def test_admin_2fa_reset_flag_file(client, monkeypatch, tmp_path):
    flag_path = tmp_path / "RESET_2FA"
    monkeypatch.setattr(twofactor, "RESET_FLAG_PATH", str(flag_path))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    _enable_totp_directly()
    client.post("/admin/logout")

    flag_path.write_text("")
    client.get("/admin/login")  # the reset check runs on every hit of this route
    assert twofactor.is_enabled() is False
    assert not flag_path.exists()

    # Login now works in a single step again, password alone.
    resp = client.post("/admin/login", data={"password": "testpass1234"})
    assert resp.status_code == 302
    resp = client.get("/admin/services")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Admin session revocation (SEC-06): a copied cookie must stop working once the
# password or 2FA changes. Logout deliberately stays local to its own browser.
# ---------------------------------------------------------------------------
def _copy_of_session_cookie(victim):
    """A second client holding a copy of `victim`'s session cookie - what someone who
    lifted it off plain-HTTP LAN traffic or a shared machine would have."""
    thief = app_module.app.test_client()
    thief.set_cookie("session", victim.get_cookie("session").value)
    return thief


def test_a_password_change_revokes_every_other_admin_session(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    thief = _copy_of_session_cookie(client)
    assert thief.get("/admin/services").status_code == 200

    client.post("/admin/settings", data={"current_password": "testpass1234",
                                          "new_password": "changed45678", "confirm_password": "changed45678"})

    resp = thief.get("/admin/services")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]
    # The browser that made the change is re-stamped, not signed out.
    assert client.get("/admin/services").status_code == 200


def test_a_failed_password_change_revokes_nothing(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    thief = _copy_of_session_cookie(client)
    client.post("/admin/settings", data={"current_password": "wrong",
                                          "new_password": "changed45678", "confirm_password": "changed45678"})
    assert thief.get("/admin/services").status_code == 200


def test_enabling_2fa_revokes_every_other_admin_session(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    thief = _copy_of_session_cookie(client)
    client.get("/admin/2fa/enable")
    with client.session_transaction() as sess:
        secret = sess["pending_totp_secret"]
    client.post("/admin/2fa/enable", data={"totp_code": pyotp.TOTP(secret).now(),
                                           "current_password": "testpass1234"})
    assert twofactor.is_enabled() is True

    assert thief.get("/admin/services").status_code == 302
    assert client.get("/admin/services").status_code == 200


def test_disabling_2fa_revokes_every_other_admin_session(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()
    thief = _copy_of_session_cookie(client)
    client.post("/admin/2fa/disable", data={"totp_code": pyotp.TOTP(secret).now()})
    assert twofactor.is_enabled() is False

    assert thief.get("/admin/services").status_code == 302
    assert client.get("/admin/services").status_code == 200


def test_admin_logout_signs_out_only_that_browser(client):
    """A decision, not an oversight: logout clears this browser's cookie and rotates
    nothing, so the admin's other devices stay signed in. Revoking everywhere is what
    a password change is for."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    other_device = _copy_of_session_cookie(client)
    client.post("/admin/logout")
    assert client.get("/admin/services").status_code == 302
    assert other_device.get("/admin/services").status_code == 200


def test_a_session_stamped_before_the_epoch_existed_survives_the_upgrade(client):
    """Upgrading must not sign anybody out: an unstamped session matches an unset
    epoch. The first rotation then revokes it like any other."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    with client.session_transaction() as sess:
        sess.pop("admin_epoch", None)
    assert db.get_setting(app_module.ADMIN_SESSION_EPOCH_SETTING) is None
    assert client.get("/admin/services").status_code == 200

    legacy = _copy_of_session_cookie(client)
    with app_module.app.test_request_context():
        app_module._rotate_admin_session_epoch()
    assert legacy.get("/admin/services").status_code == 302


def test_admin_login_starts_a_clean_session_with_a_new_csrf_token(client):
    """Nothing planted in the session before authenticating carries into the admin
    session - including the CSRF token, which is regenerated on the next render."""
    with client.session_transaction() as sess:
        sess["csrf_token"] = "planted-before-login"
        sess["pending_totp_secret"] = "PLANTED"
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    with client.session_transaction() as sess:
        assert sess.get("csrf_token") != "planted-before-login"
        assert "pending_totp_secret" not in sess
        assert sess["logged_in"] is True


def test_admin_login_and_revocation_leave_a_visitor_session_alone(client, user_auth, monkeypatch):
    """The visitor's Jellyfin sign-in is a separate identity: an admin login in the
    same browser keeps it, and so does that admin session being revoked later."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/logout")
    _sign_in(client, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234"})
    with client.session_transaction() as sess:
        assert sess["portal_user"]["id"] == "u1"
        assert sess["logged_in"] is True

    with app_module.app.test_request_context():
        app_module._rotate_admin_session_epoch()
    assert client.get("/admin/services").status_code == 302
    with client.session_transaction() as sess:
        assert "logged_in" not in sess
        assert sess["portal_user"]["id"] == "u1"


def test_a_revoked_session_posting_to_admin_reaches_the_login_page_not_a_csrf_400(isolated_db, monkeypatch):
    """Same ordering reason as the idle timeout: the revocation check runs in
    _enforce_session_timeout, ahead of _check_csrf, so a revoked POST is redirected
    rather than answered with a bare 400. Needs the real CSRF check, hence TESTING off."""
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    with app_module.app.test_client() as c:
        token = _extract_csrf_token(c.get("/admin/login").data)
        c.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234",
                                     "csrf_token": token})
        token = _extract_csrf_token(c.get("/admin/settings").data)
        with app_module.app.test_request_context():
            app_module._rotate_admin_session_epoch()
        resp = c.post("/admin/settings/general", data={"site_name": "x", "csrf_token": token})
        assert resp.status_code == 302
        assert "/admin/login" in resp.headers["Location"]
    assert db.get_setting("site_name") is None


def test_admin_and_account_pages_are_never_cached(client, user_auth, monkeypatch):
    """Otherwise the back button, or the next person at a shared machine, can bring an
    admin or account page back after logout."""
    assert client.get("/admin/login").headers["Cache-Control"] == "no-store"
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    for path in ("/admin", "/admin/services", "/admin/settings"):
        assert client.get(path).headers["Cache-Control"] == "no-store", path
    _sign_in(client, monkeypatch)
    assert client.get("/account").headers["Cache-Control"] == "no-store"


def test_public_pages_and_static_files_keep_their_caching(client):
    """The public page and the cache-busted static assets are unaffected."""
    assert "no-store" not in client.get("/").headers.get("Cache-Control", "")
    resp = client.get("/static/css/style.css")
    assert "no-store" not in resp.headers.get("Cache-Control", "")
    assert "max-age" in resp.headers.get("Cache-Control", "")
    resp.close()


def test_a_static_file_request_opens_no_database_connection(client, monkeypatch):
    """CSS, JS and the logo read neither the database nor the session; the hooks used
    to open a SQLite connection (and, signed in, read two settings) for each file."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    opened = []
    real_open = db._open_connection
    monkeypatch.setattr(db, "_open_connection", lambda: opened.append(1) or real_open())
    resp = client.get("/static/css/style.css")
    assert resp.status_code == 200
    resp.close()
    assert opened == []
    assert client.get("/admin/services").status_code == 200  # the session still works
    assert opened


def test_before_request_hooks_keep_their_order():
    """Two of these depend on running before _check_csrf (see their docstrings), and
    the revocation check lives inside _enforce_session_timeout for that reason. A new
    hook is a deliberate edit here."""
    assert [f.__name__ for f in app_module.app.before_request_funcs[None]] == [
        "_open_scoped_db", "_enforce_session_timeout", "_enforce_user_session",
        "_allow_large_upload_for_restore", "_check_csrf"]


def test_auto_incident_lifecycle_opens_and_resolves(isolated_db):
    service = db.list_services()[0]

    health_module._handle_incident_lifecycle(service, previous_status="operational", new_status="down")
    incident = db.get_open_auto_incident_for_service(service["id"])
    assert incident is not None
    assert incident["status"] == "investigating"

    health_module._handle_incident_lifecycle(service, previous_status="down", new_status="operational")
    assert db.get_incident(incident["id"])["status"] == "resolved"


def test_auto_incident_no_duplicate_while_still_down(isolated_db):
    service = db.list_services()[0]
    health_module._handle_incident_lifecycle(service, previous_status="operational", new_status="down")
    health_module._handle_incident_lifecycle(service, previous_status="operational", new_status="down")
    assert len(db.list_incidents()) == 1


def test_auto_incident_opens_even_when_previous_status_was_already_down(isolated_db):
    """Regression test: a service whose failures were suppressed by a startup grace
    period still has services.status written to 'down' every cycle (status/response
    time are always recorded) - only the incident-lifecycle *call* was skipped. So
    the first call to this function once grace ends can legitimately be handed
    previous_status='down' (not 'operational') even though no incident has ever
    been opened yet. The open side must not require previous_status != 'down' to
    fire - that edge-trigger previously meant a service could stay down forever
    with no incident, once its downtime happened to start during its own grace
    window. Caught by live-testing the grace period feature end-to-end
    (2026-07-23), not originally caught by unit tests."""
    service = db.list_services()[0]
    assert db.get_open_auto_incident_for_service(service["id"]) is None

    health_module._handle_incident_lifecycle(service, previous_status="down", new_status="down")

    incident = db.get_open_auto_incident_for_service(service["id"])
    assert incident is not None, "an incident must open even without a fresh transition into 'down'"


def test_integration_auto_incident_opens_even_when_previous_reachable_was_already_false(isolated_db):
    """Same regression as test_auto_incident_opens_even_when_previous_status_was_already_down,
    for the integration-driven path (_integration_status_cache is likewise updated
    every cycle regardless of grace)."""
    service_id = db.list_services()[0]["id"]
    integration = {"id": 1, "name": "Jellyfin", "service_id": service_id}
    assert db.get_open_auto_incident_for_service(service_id) is None

    health_module._handle_integration_incident_lifecycle(integration, previous_reachable=False, new_reachable=False)

    incident = db.get_open_auto_incident_for_service(service_id)
    assert incident is not None


def test_admin_service_edit_persists_auto_incident_toggle(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.list_services()[0]["id"]

    # Unchecking the box in the form (i.e. omitting it from POST data) should turn it off.
    client.post(f"/admin/services/{sid}/edit", data={
        "name": "Jellyfin", "url": "http://server:8096", "status": "operational",
    })
    assert db.get_service(sid)["auto_incident"] == 0

    client.post(f"/admin/services/{sid}/edit", data={
        "name": "Jellyfin", "url": "http://server:8096", "status": "operational", "auto_incident": "on",
    })
    assert db.get_service(sid)["auto_incident"] == 1


def test_admin_service_edit_persists_slow_threshold_and_grace_period(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.list_services()[0]["id"]

    client.post(f"/admin/services/{sid}/edit", data={
        "name": "Jellyfin", "url": "http://server:8096", "status": "operational",
        "slow_threshold_ms": "1500", "startup_grace_seconds": "90",
    })
    service = db.get_service(sid)
    assert service["slow_threshold_ms"] == 1500
    assert service["startup_grace_seconds"] == 90

    # Blank threshold means "disabled" (None), not 0.
    client.post(f"/admin/services/{sid}/edit", data={
        "name": "Jellyfin", "url": "http://server:8096", "status": "operational",
        "slow_threshold_ms": "", "startup_grace_seconds": "",
    })
    service = db.get_service(sid)
    assert service["slow_threshold_ms"] is None
    assert service["startup_grace_seconds"] == 0


def test_admin_service_edit_persists_retry_settings(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.list_services()[0]["id"]

    client.post(f"/admin/services/{sid}/edit", data={
        "name": "Jellyfin", "url": "http://server:8096", "status": "operational",
        "retry_count": "3", "retry_interval_seconds": "15",
    })
    service = db.get_service(sid)
    assert service["retry_count"] == 3
    assert service["retry_interval_seconds"] == 15

    # Blank fields fall back to the disabled/default values, not an error.
    client.post(f"/admin/services/{sid}/edit", data={
        "name": "Jellyfin", "url": "http://server:8096", "status": "operational",
        "retry_count": "", "retry_interval_seconds": "",
    })
    service = db.get_service(sid)
    assert service["retry_count"] == 0
    assert service["retry_interval_seconds"] == 5


def test_grace_period_gate_suppresses_incident_lifecycle(isolated_db, monkeypatch):
    """run_health_checks() itself is an untested infinite loop (pre-existing), but
    its incident-opening gate is `if s["auto_incident"] and not
    _within_grace_period(s): _handle_incident_lifecycle(...)` - this exercises that
    exact combination against a real service row."""
    monkeypatch.setattr(health_module, "_APP_START", app_module.time.monotonic())
    service = db.list_services()[0]
    db.update_service(service["id"], {**service, "startup_grace_seconds": 60, "auto_incident": 1})
    service = db.get_service(service["id"])

    calls = []
    monkeypatch.setattr(health_module, "_handle_incident_lifecycle", lambda *a, **k: calls.append(a))

    if service["auto_incident"] and not health_module._within_grace_period(service):
        health_module._handle_incident_lifecycle(service, "operational", "down")
    assert calls == []  # still within the grace window - suppressed

    monkeypatch.setattr(health_module, "_APP_START", app_module.time.monotonic() - 120)
    if service["auto_incident"] and not health_module._within_grace_period(service):
        health_module._handle_incident_lifecycle(service, "operational", "down")
    assert len(calls) == 1  # grace window elapsed - fires normally


def test_404_renders_custom_error_page(client):
    resp = client.get("/this-route-does-not-exist")
    assert resp.status_code == 404
    assert b"Page not found" in resp.data


def test_wizard_combined_creates_service_and_linked_integration(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/new/combined", data={
        "name": "Sonarr", "icon": "📺", "description": "TV automation",
        "url": "http://localhost:1", "group_name": "Media",
        "kind": "arr", "api_key": "testkey", "show_on_public": "on",
    })
    assert resp.status_code == 302

    services = [s for s in db.list_services() if s["name"] == "Sonarr"]
    assert len(services) == 1
    integs = db.list_integrations_for_service(services[0]["id"])
    assert len(integs) == 1
    assert integs[0]["kind"] == "arr"
    assert integs[0]["base_url"] == "http://localhost:1"


def test_wizard_combined_form_prefills_service_defaults(client):
    """Regression test for a real bug: the wizard used to only ever render/submit
    name/icon/description/url/group_name, so the configured Service defaults were
    never reachable from it at all (db.create_service() silently fell back to its
    own hardcoded literals instead)."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/monitoring", data={
        "service_default_slow_threshold_ms": "1500", "service_default_retry_count": "2",
    })
    resp = client.get("/admin/new/combined")
    assert b'id="slow_threshold_ms"' in resp.data
    assert b'value="1500"' in resp.data
    assert b'id="retry_count"' in resp.data
    assert b'value="2"' in resp.data


def test_wizard_combined_form_prefills_run_target_and_visibility_defaults(client):
    """Regression test: run_target/show_run_target_public/show_dependencies_public
    were added to the main service form and Service defaults but initially forgotten
    on the wizard, exactly the class of bug the two regression tests above already
    guard against for the original field set - same fix, same shape."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/monitoring", data={
        "service_default_run_target": "host",
        "service_default_show_run_target_public": "on",
        "service_default_show_dependencies_public": "on",
    })
    resp = client.get("/admin/new/combined")
    html = resp.data.decode()
    assert 'name="run_target"' in html
    assert 'value="host" selected' in html or 'selected>This host' in html
    assert 'name="show_run_target_public" checked' in html
    assert 'name="show_dependencies_public" checked' in html


def test_admin_service_new_form_prefills_run_target_and_visibility_defaults(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/monitoring", data={
        "service_default_run_target": "host",
        "service_default_show_run_target_public": "on",
        "service_default_show_dependencies_public": "on",
    })
    resp = client.get("/admin/services/new")
    html = resp.data.decode()
    assert 'name="show_run_target_public" checked' in html
    assert 'name="show_dependencies_public" checked' in html


def test_admin_settings_general_saves_run_target_and_visibility_defaults(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/monitoring", data={
        "service_default_run_target": "vm:VM-Media02",
        "service_default_show_run_target_public": "on",
        "service_default_show_dependencies_public": "on",
    })
    assert resp.status_code == 302
    defaults = app_module._service_defaults()
    assert defaults["run_target"] == "vm:VM-Media02"
    assert defaults["show_run_target_public"] is True
    assert defaults["show_dependencies_public"] is True


def test_wizard_combined_applies_configured_service_defaults_on_create(client):
    """End-to-end version of the regression above: submitting exactly what a real
    browser would submit for the (collapsed but still-present-in-the-DOM) Advanced
    settings section - i.e. the server-prefilled default values, untouched by the
    admin - must land on the created service, not app.py's/db.py's own hardcoded
    fallbacks."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/monitoring", data={
        "service_default_slow_threshold_ms": "1500", "service_default_startup_grace_seconds": "30",
        "service_default_retry_count": "3", "service_default_retry_interval_seconds": "15",
    })
    resp = client.post("/admin/new/combined", data={
        "name": "Radarr", "icon": "🎬", "url": "http://localhost:2",
        "kind": "arr", "api_key": "testkey", "show_on_public": "on",
        "status": "operational", "slow_threshold_ms": "1500", "retry_count": "3",
        "retry_interval_seconds": "15", "auto_incident": "on", "startup_grace_seconds": "30",
        "api_health_mode": "off", "sort_order": "0",
    })
    assert resp.status_code == 302

    service = next(s for s in db.list_services() if s["name"] == "Radarr")
    assert service["slow_threshold_ms"] == 1500
    assert service["startup_grace_seconds"] == 30
    assert service["retry_count"] == 3
    assert service["retry_interval_seconds"] == 15


def test_wizard_combined_full_advanced_fields_are_saved(client):
    """The wizard must expose (and actually persist) every field the plain 'New
    service' form and the 'New integration' form have, not just the original
    subset - including the fields with no configured-default counterpart."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/new/combined", data={
        "name": "Prowlarr", "icon": "🔍", "description": "Indexer manager",
        "url": "http://localhost:3", "group_name": "Media",
        "kind": "arr", "api_key": "testkey", "show_on_public": "on",
        "status": "down", "manual_override": "on", "auto_check": "on",
        "check_url": "http://localhost:3/health", "slow_threshold_ms": "2500",
        "retry_count": "4", "retry_interval_seconds": "20", "auto_incident": "on",
        "startup_grace_seconds": "60", "ignore_in_overall_status": "on",
        "api_health_mode": "degrade", "sort_order": "5", "check_auto_incident": "on",
        "run_target": "host", "show_run_target_public": "on", "show_dependencies_public": "on",
    })
    assert resp.status_code == 302

    service = next(s for s in db.list_services() if s["name"] == "Prowlarr")
    assert service["status"] == "down"
    assert service["manual_override"] == 1
    assert service["auto_check"] == 1
    assert service["check_url"] == "http://localhost:3/health"
    assert service["slow_threshold_ms"] == 2500
    assert service["retry_count"] == 4
    assert service["retry_interval_seconds"] == 20
    assert service["auto_incident"] == 1
    assert service["startup_grace_seconds"] == 60
    assert service["ignore_in_overall_status"] == 1
    assert service["api_health_mode"] == "degrade"
    assert service["sort_order"] == 5
    assert service["run_target"] == "host"
    assert service["show_run_target_public"] == 1
    assert service["show_dependencies_public"] == 1

    integs = db.list_integrations_for_service(service["id"])
    assert len(integs) == 1
    assert integs[0]["auto_incident"] == 1


def test_public_page_never_fetches_integrations_live(client, monkeypatch):
    """Regression test for a real bug: the public page used to call
    integrations.fetch_integration_status() directly on every request, so a slow or
    unreachable integration (confirmed: ~10s for the *Arr v3->v1 fallback alone) could
    block every single page load, including every auto-refresh cycle. Status must only
    ever come from the background-refreshed cache (health._integration_status_cache)."""
    import integrations as integrations_module

    def _boom(*args, **kwargs):
        raise AssertionError("index() must not call fetch_integration_status directly")

    monkeypatch.setattr(integrations_module, "fetch_integration_status", _boom)

    sid = db.create_service({"name": "Sonarr", "url": "http://unreachable.example"})
    db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://unreachable.example",
                            "api_key": "x", "enabled": 1, "service_id": sid, "show_on_public": 1})

    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Sonarr" in resp.data


def test_integration_status_cache_populates_public_display(isolated_db):
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    iid = db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr.example",
                                  "api_key": "x", "enabled": 1, "service_id": sid, "show_on_public": 1})

    services = app_module._attach_integration_status(db.list_services())
    service = [s for s in services if s["id"] == sid][0]
    assert service["integration_status"] is None  # nothing cached yet

    health_module._integration_status_cache[iid] = {
        "status": {"reachable": True, "version": "3.0", "issues": [], "error": None},
        "checked_at": "2026-01-01T00:00:00",
    }
    services = app_module._attach_integration_status(db.list_services())
    service = [s for s in services if s["id"] == sid][0]
    assert service["integration_status"]["reachable"] is True
    assert service["integration_severity"] == "ok"


def test_integration_auto_incident_opens_and_resolves(isolated_db):
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    integ = db.get_integration(db.create_integration({
        "name": "Sonarr", "kind": "arr", "base_url": "http://sonarr.example",
        "api_key": "x", "enabled": 1, "service_id": sid, "auto_incident": 1,
    }))

    health_module._handle_integration_incident_lifecycle(integ, previous_reachable=True, new_reachable=False)
    incident = db.get_open_auto_incident_for_service(sid)
    assert incident is not None

    health_module._handle_integration_incident_lifecycle(integ, previous_reachable=False, new_reachable=True)
    assert db.get_incident(incident["id"])["status"] == "resolved"


def test_integration_auto_incident_disabled_by_default(isolated_db):
    """auto_incident defaults to 0 - a failing integration shouldn't silently start
    opening incidents unless explicitly opted into, to avoid noise from flaky checks."""
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    iid = db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr.example",
                                  "api_key": "x", "enabled": 1, "service_id": sid})
    assert db.get_integration(iid)["auto_incident"] == 0


def test_integration_auto_incident_no_transition_on_first_check(isolated_db):
    """_refresh_integration_cache must not fire the lifecycle on an integration's very
    first check (no previous cache entry) - there's no real transition to react to."""
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr.example",
                            "api_key": "x", "enabled": 1, "service_id": sid, "auto_incident": 1})

    import pytest as _pytest

    import integrations as integrations_module
    with _pytest.MonkeyPatch.context() as mp:
        mp.setattr(integrations_module, "fetch_integration_status",
                   lambda integ: {"reachable": False, "version": None, "issues": [], "error": "down"})
        health_module._refresh_integration_cache()
    assert db.get_open_auto_incident_for_service(sid) is None


def _slow_arr_server(delay):
    """A real threaded HTTP server answering *Arr health checks after `delay` seconds -
    real sockets and real waiting, no mocked fetcher."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(delay)
            body = b"[]"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def _closed_port_url():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


def test_integration_checks_run_in_parallel_in_real_time(isolated_db):
    """Real timing, not mocks: three integrations that each take 1s to answer cost
    about one second of the health-check cycle, not three."""
    server, url = _slow_arr_server(1.0)
    try:
        for n in range(3):
            db.create_integration({"name": f"Arr {n}", "kind": "arr", "base_url": url,
                                    "api_key": "k", "enabled": 1})
        started = time.monotonic()
        health_module._refresh_integration_cache()
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
    assert elapsed < 2.5, f"took {elapsed:.1f}s - the checks ran one after another"
    assert len(health_module._integration_status_cache) == 3
    assert all(e["status"]["reachable"] for e in health_module._integration_status_cache.values())


def test_an_integration_check_uses_the_linked_services_retries(isolated_db, monkeypatch):
    """Before 2.1.0 the service's retry settings only covered its web check: one failed
    API call opened an incident regardless. Now an unreachable answer is retried like
    the web check is, and a recovery within the retries is not an outage."""
    import integrations as integrations_module
    answers = iter([{"reachable": False, "error": "timeout"},
                    {"reachable": True, "version": "1", "issues": []}])
    calls = []

    def fake_fetch(integ):
        calls.append(integ["id"])
        return next(answers)

    monkeypatch.setattr(integrations_module, "fetch_integration_status", fake_fetch)
    monkeypatch.setattr(health_module.time, "sleep", lambda s: None)
    sid = db.create_service({"name": "Jellyfin", "url": "http://j.example",
                             "retry_count": 2, "retry_interval_seconds": 1})
    db.create_integration({"name": "Jellyfin", "kind": "arr", "base_url": "http://j.example",
                            "api_key": "k", "enabled": 1, "service_id": sid, "auto_incident": 1})
    health_module._refresh_integration_cache()
    assert len(calls) == 2
    assert all(e["status"]["reachable"] for e in health_module._integration_status_cache.values())


def test_an_integration_without_retries_is_checked_once(isolated_db, monkeypatch):
    import integrations as integrations_module
    calls = []
    monkeypatch.setattr(integrations_module, "fetch_integration_status",
                        lambda integ: calls.append(1) or {"reachable": False, "error": "x"})
    monkeypatch.setattr(health_module.time, "sleep", lambda s: None)
    sid = db.create_service({"name": "Sonarr", "url": "http://s.example"})
    db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://s.example",
                            "api_key": "k", "enabled": 1, "service_id": sid})
    health_module._refresh_integration_cache()
    assert calls == [1]


def test_integration_lifecycle_stays_level_triggered_with_real_fetches(isolated_db):
    """CLAUDE.md: touching the integration lifecycle's caller needs a real-timing test
    beside the mocked ones. Against a genuinely closed port: no incident on the first
    check (nothing to compare with), one on the second even though the previous
    answer was *also* unreachable - level-triggered, not edge - and it resolves once
    the integration answers again."""
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    iid = db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": _closed_port_url(),
                                  "api_key": "k", "enabled": 1, "service_id": sid,
                                  "auto_incident": 1})
    health_module._refresh_integration_cache()
    assert db.get_open_auto_incident_for_service(sid) is None

    health_module._refresh_integration_cache()
    incident = db.get_open_auto_incident_for_service(sid)
    assert incident is not None
    health_module._refresh_integration_cache()
    assert db.get_open_auto_incident_for_service(sid)["id"] == incident["id"]  # not a second one

    server, url = _slow_arr_server(0)
    try:
        integ = db.get_integration(iid)
        conn = db.get_db()
        conn.execute("UPDATE integrations SET base_url=? WHERE id=?", (url, integ["id"]))
        conn.commit()
        conn.close()
        health_module._refresh_integration_cache()
    finally:
        server.shutdown()
    assert db.get_incident(incident["id"])["status"] == "resolved"


def _maintenance_window_around_now(service_id):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    return db.create_maintenance_window({
        "title": "Planned work",
        "starts_at": (now - timedelta(minutes=5)).isoformat(),
        "ends_at": (now + timedelta(hours=1)).isoformat(),
    }, [service_id])


def _end_maintenance_window_now(window_id):
    from datetime import datetime, timedelta, timezone
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    conn = db.get_db()
    conn.execute("UPDATE maintenance_windows SET ends_at=? WHERE id=?", (past, window_id))
    conn.commit()
    conn.close()
    db.process_maintenance_windows()


def test_an_integration_opens_no_incident_while_its_service_is_in_maintenance(isolated_db):
    """The Bazarr bug: a scheduled maintenance put the service in maintenance, so its
    web check stood down - but its integration kept checking and opened "Bazarr is
    unreachable" the moment Bazarr went down for the work. Real closed port, real
    maintenance window. Once the window ends and it is still down, the incident does
    open, on the very next cycle - the lifecycle stays level-triggered."""
    sid = db.create_service({"name": "Bazarr", "url": "http://bazarr.example"})
    db.create_integration({"name": "Bazarr", "kind": "arr", "base_url": _closed_port_url(),
                            "api_key": "k", "enabled": 1, "service_id": sid, "auto_incident": 1})
    window_id = _maintenance_window_around_now(sid)
    db.process_maintenance_windows()
    assert db.get_service(sid)["status"] == "maintenance"

    health_module._refresh_integration_cache()
    health_module._refresh_integration_cache()
    health_module._refresh_integration_cache()
    assert db.get_open_auto_incident_for_service(sid) is None

    _end_maintenance_window_now(window_id)
    assert not db.get_service(sid)["in_maintenance"]
    health_module._refresh_integration_cache()
    assert db.get_open_auto_incident_for_service(sid) is not None


def test_an_incident_open_before_maintenance_still_resolves_during_it(isolated_db):
    """Only the open side is held back during maintenance. An incident that was already
    open when the window started must still resolve when the integration answers
    again - skipping the whole lifecycle would miss that recovery edge, and the
    incident would then stay open for good."""
    sid = db.create_service({"name": "Bazarr", "url": "http://bazarr.example"})
    iid = db.create_integration({"name": "Bazarr", "kind": "arr", "base_url": _closed_port_url(),
                                  "api_key": "k", "enabled": 1, "service_id": sid,
                                  "auto_incident": 1})
    health_module._refresh_integration_cache()
    health_module._refresh_integration_cache()
    incident = db.get_open_auto_incident_for_service(sid)
    assert incident is not None

    _maintenance_window_around_now(sid)
    db.process_maintenance_windows()
    server, url = _slow_arr_server(0)
    try:
        conn = db.get_db()
        conn.execute("UPDATE integrations SET base_url=? WHERE id=?", (url, iid))
        conn.commit()
        conn.close()
        health_module._refresh_integration_cache()
    finally:
        server.shutdown()
    assert db.get_incident(incident["id"])["status"] == "resolved"


def test_merge_api_health_off_passes_through_unchanged():
    assert health_module._merge_api_health("operational", "off", False) == "operational"
    assert health_module._merge_api_health("operational", "degrade", None) == "operational"


def test_merge_api_health_ignored_while_integration_reachable():
    assert health_module._merge_api_health("operational", "down", True) == "operational"


def test_merge_api_health_degrade_mode_raises_operational_and_slow():
    assert health_module._merge_api_health("operational", "degrade", False) == "degraded"
    assert health_module._merge_api_health("slow", "degrade", False) == "degraded"


def test_merge_api_health_degrade_mode_never_overrides_down():
    assert health_module._merge_api_health("down", "degrade", False) == "down"


def test_merge_api_health_down_mode_always_wins():
    assert health_module._merge_api_health("operational", "down", False) == "down"
    assert health_module._merge_api_health("degraded", "down", False) == "down"


def test_merge_dependency_health_raises_operational_and_slow_on_down_dependency():
    assert health_module._merge_dependency_health("operational", ["down"]) == "degraded"
    assert health_module._merge_dependency_health("slow", ["down"]) == "degraded"


def test_merge_dependency_health_ignores_merely_degraded_dependency():
    assert health_module._merge_dependency_health("operational", ["degraded"]) == "operational"


def test_merge_dependency_health_never_overrides_down_or_maintenance():
    assert health_module._merge_dependency_health("down", ["down"]) == "down"
    assert health_module._merge_dependency_health("maintenance", ["down"]) == "maintenance"


def test_merge_dependency_health_passes_through_with_no_dependencies():
    assert health_module._merge_dependency_health("operational", []) == "operational"


def test_admin_service_edit_saves_dependencies(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    seerr_id = db.create_service({"name": "Seerr", "url": ""})
    radarr_id = db.create_service({"name": "Radarr", "url": ""})
    sonarr_id = db.create_service({"name": "Sonarr", "url": ""})

    resp = client.post(f"/admin/services/{seerr_id}/edit", data={
        "name": "Seerr", "url": "", "depends_on": [str(radarr_id), str(sonarr_id)],
    })
    assert resp.status_code == 302
    assert sorted(db.get_service_dependencies(seerr_id)) == sorted([radarr_id, sonarr_id])

    form_html = client.get(f"/admin/services/{seerr_id}/edit").data.decode()
    assert "Depends on" in form_html
    assert "Radarr" in form_html and "Sonarr" in form_html


def test_a_junk_dependency_id_is_skipped_not_a_500(client):
    """Same skip-what-isn't-an-id rule as before, but "²" used to pass isdigit() and
    then fail int() with a 500."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    seerr_id = db.create_service({"name": "Seerr", "url": ""})
    radarr_id = db.create_service({"name": "Radarr", "url": ""})
    resp = client.post(f"/admin/services/{seerr_id}/edit", data={
        "name": "Seerr", "url": "", "depends_on": ["²", "abc", "", str(radarr_id)],
    })
    assert resp.status_code == 302
    assert db.get_service_dependencies(seerr_id) == [radarr_id]


def test_linked_integration_reachable_none_when_no_integration(isolated_db):
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    assert health_module._linked_integration_reachable(sid) is None


def test_linked_integration_reachable_none_when_not_yet_checked(isolated_db):
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr.example",
                            "api_key": "x", "enabled": 1, "service_id": sid, "show_on_public": 1})
    assert health_module._linked_integration_reachable(sid) is None


def test_linked_integration_reachable_reads_cached_status(isolated_db):
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    iid = db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr.example",
                                  "api_key": "x", "enabled": 1, "service_id": sid, "show_on_public": 1})
    health_module._integration_status_cache[iid] = {
        "status": {"reachable": False, "version": None, "issues": [], "error": "down"},
        "checked_at": "2026-01-01T00:00:00",
    }
    assert health_module._linked_integration_reachable(sid) is False


def test_linked_integration_reachable_ignores_hidden_integration(isolated_db):
    """api_health_mode only reacts to an integration a visitor can actually see the
    sub-badge for (enabled + show_on_public) - a hidden one is ignored, same as
    list_integrations_for_service already filters for the public card itself."""
    sid = db.create_service({"name": "Sonarr", "url": "http://sonarr.example"})
    iid = db.create_integration({"name": "Sonarr", "kind": "arr", "base_url": "http://sonarr.example",
                                  "api_key": "x", "enabled": 1, "service_id": sid, "show_on_public": 0})
    health_module._integration_status_cache[iid] = {
        "status": {"reachable": False, "version": None, "issues": [], "error": "down"},
        "checked_at": "2026-01-01T00:00:00",
    }
    assert health_module._linked_integration_reachable(sid) is None


def test_admin_service_form_saves_api_health_mode(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/services/new", data={
        "name": "Sonarr", "status": "operational", "api_health_mode": "down",
    })
    assert resp.status_code == 302
    service = [s for s in db.list_services() if s["name"] == "Sonarr"][0]
    assert service["api_health_mode"] == "down"


def test_admin_service_form_saves_public_visibility_checkboxes(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/services/new", data={
        "name": "Overseerr", "url": "", "run_target": "host",
        "show_run_target_public": "on", "show_dependencies_public": "on",
    })
    assert resp.status_code == 302
    service = [s for s in db.list_services() if s["name"] == "Overseerr"][0]
    assert service["show_run_target_public"] == 1
    assert service["show_dependencies_public"] == 1

    # Unchecked on the next save -> both go back to off.
    resp = client.post(f"/admin/services/{service['id']}/edit", data={"name": "Overseerr", "url": ""})
    assert resp.status_code == 302
    service = db.get_service(service["id"])
    assert service["show_run_target_public"] == 0
    assert service["show_dependencies_public"] == 0


def test_run_target_label_formats_host_and_vm():
    assert app_module._run_target_label("") is None
    assert app_module._run_target_label("host") == f"Host ({app_module.platform.node()})"
    assert app_module._run_target_label("vm:VM-Media02") == "VM: VM-Media02"


def test_enrich_services_exposes_run_target_and_dependencies_only_when_opted_in(isolated_db):
    radarr = db.create_service({"name": "Radarr", "url": ""})
    seerr = db.create_service({
        "name": "Seerr", "url": "", "run_target": "host",
        "show_run_target_public": 1, "show_dependencies_public": 1,
    })
    db.set_service_dependencies(seerr, [radarr])

    enriched = {s["id"]: s for s in app_module._enrich_services(db.list_services())}
    assert enriched[seerr]["run_target_label"] == f"Host ({app_module.platform.node()})"
    assert enriched[seerr]["dependency_names"] == ["Radarr"]
    # Radarr itself never opted in - both stay empty/off.
    assert enriched[radarr]["run_target_label"] is None
    assert enriched[radarr]["dependency_names"] == []


def test_public_page_renders_run_target_and_dependencies_when_opted_in(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    radarr_id = db.create_service({"name": "Radarr", "url": ""})
    seerr_id = db.create_service({
        "name": "Seerr", "url": "", "run_target": "host",
        "show_run_target_public": 1, "show_dependencies_public": 1,
    })
    db.set_service_dependencies(seerr_id, [radarr_id])

    html = client.get("/").data.decode()
    assert "Runs on:" in html
    assert "Depends on: Radarr" in html


def test_service_api_health_mode_defaults_to_off_for_invalid_value(isolated_db):
    sid = db.create_service({"name": "Sonarr", "url": "x", "api_health_mode": "bogus"})
    assert db.get_service(sid)["api_health_mode"] == "off"


def test_report_problem_get_renders_form(client):
    resp = client.get("/report")
    assert resp.status_code == 200
    assert b'name="message"' in resp.data
    assert b'name="website"' in resp.data  # honeypot


def test_report_problem_page_shows_site_name(client):
    """Regression test: the initial version of this route forgot to pass site_name
    to the template at all, leaving the topbar brand text and page title silently
    blank - caught by live-testing in a real browser, not by the route-level tests
    above (which only checked for the presence of form fields, not branding)."""
    db.set_setting("site_name", "My Home Server")
    resp = client.get("/report")
    html = resp.data.decode()
    assert "My Home Server" in html
    assert "<title>Report a problem — My Home Server</title>" in html

    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 10
    resp = client.post("/report", data={"message": ""})  # re-renders the form inline
    assert b"My Home Server" in resp.data


def test_report_problem_post_creates_report_and_notifies(client, monkeypatch):
    notified = []
    monkeypatch.setattr(notifications, "notify",
                        lambda title, msg, **kw: notified.append((title, msg, kw)))
    sid = db.list_services()[0]["id"]

    client.get(f"/report?service_id={sid}")  # sets the anti-spam timing session value
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 10

    resp = client.post("/report", data={
        "message": "The Jellyfin card shows the wrong icon.", "service_id": str(sid), "contact": "me@example.com",
    })
    assert resp.status_code == 302
    reports = db.list_problem_reports()
    assert len(reports) == 1
    assert reports[0]["message"] == "The Jellyfin card shows the wrong icon."
    assert reports[0]["service_id"] == sid
    assert reports[0]["status"] == "new"
    assert notified and "Jellyfin card" in notified[0][1]
    # Visitor-written text: the webhook post must not be able to ping anyone.
    assert notified[0][2]["allow_mentions"] is False and notified[0][2]["kind"] == "report"


def test_report_problem_honeypot_silently_discards(client):
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 10
    resp = client.post("/report", data={"message": "spam", "website": "http://spam.example"})
    assert resp.status_code == 302
    assert db.list_problem_reports() == []


def test_report_problem_rejects_too_fast_submission(client):
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time()  # submitted instantly
    resp = client.post("/report", data={"message": "too fast"})
    assert resp.status_code == 302
    assert db.list_problem_reports() == []


def test_report_problem_rate_limit(client, monkeypatch):
    monkeypatch.setattr(app_module, "_report_throttle",
                        app_module.throttle.Limiter(2, app_module.REPORT_RATE_WINDOW_SECONDS,
                                                    global_limit=100))
    for n in range(2):
        with client.session_transaction() as sess:
            sess["report_form_rendered_at"] = time.time() - 10
        client.post("/report", data={"message": f"report {n}"})
    assert len(db.list_problem_reports()) == 2

    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 10
    client.post("/report", data={"message": "one too many"})
    assert len(db.list_problem_reports()) == 2


def test_admin_reports_page_lists_and_updates_status(client):
    db.create_problem_report("Something broke", "", None)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/reports")
    assert resp.status_code == 200
    assert b"Something broke" in resp.data

    rid = db.list_problem_reports()[0]["id"]
    resp = client.post(f"/admin/reports/{rid}/status", data={"status": "resolved"})
    assert resp.status_code == 302
    assert db.get_problem_report(rid)["status"] == "resolved"


def test_admin_reports_unread_badge_shows_in_nav(client):
    db.create_problem_report("Unread one", "", None)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    html = client.get("/admin/services").data.decode()
    assert 'class="nav-badge"' in html
    assert ">1<" in html


def test_public_service_card_shows_open_reports_count(client):
    sid = db.list_services()[0]["id"]
    other_sid = db.list_services()[1]["id"]
    db.create_problem_report("First issue", "", sid)
    db.create_problem_report("Second issue", "", sid)
    db.create_problem_report("General, no service", "", None)
    resolved_rid = db.create_problem_report("Old, already handled", "", sid)
    db.update_problem_report_status(resolved_rid, "resolved")

    html = client.get("/").data.decode()
    assert "2 open reports" in html  # resolved one excluded, general one not counted here

    other_html_section = html[html.index(f'href="/report?service_id={other_sid}"') - 400:
                               html.index(f'href="/report?service_id={other_sid}"')]
    assert "open report" not in other_html_section


def test_public_service_card_singular_report_wording(client):
    sid = db.list_services()[0]["id"]
    db.create_problem_report("Just one issue", "", sid)
    html = client.get("/").data.decode()
    assert "1 open report" in html
    assert "1 open reports" not in html


def test_public_service_card_no_indicator_with_zero_open_reports(client):
    html = client.get("/").data.decode()
    assert "open report" not in html


def test_api_status_includes_open_reports_count(client):
    sid = db.list_services()[0]["id"]
    db.create_problem_report("Issue", "", sid)
    data = client.get("/api/status").get_json()
    service = next(s for s in data["services"] if s["id"] == sid)
    assert service["open_reports_count"] == 1


def test_api_status_never_leaks_check_urls_or_unpublished_run_targets(client):
    """/api/status is public and used to serialise whole services rows: every
    internal check_url, and raw VM names for services that never opted in. The HTML
    page showed neither."""
    hidden = db.create_service({"name": "Private", "url": "https://p.example",
                                 "check_url": "http://192.168.1.50:8096/health",
                                 "run_target": "vm:MEDIA-VM-01", "show_run_target_public": 0})
    shown = db.create_service({"name": "Opted in", "url": "https://o.example",
                                "check_url": "http://10.0.0.7:7878/ping",
                                "run_target": "vm:ARR-VM", "show_run_target_public": 1})
    resp = client.get("/api/status")
    body = resp.get_data(as_text=True)
    services = {s["id"]: s for s in resp.get_json()["services"]}

    for s in services.values():
        assert "check_url" not in s
    assert "192.168.1.50" not in body and "10.0.0.7" not in body
    assert "run_target" not in services[hidden]
    assert "MEDIA-VM-01" not in body
    # Opted in: published exactly as before, raw and as a label.
    assert services[shown]["run_target"] == "vm:ARR-VM"
    assert services[shown]["run_target_label"]


# Added by db.list_services()/get_service(), not columns. Not published on purpose:
# during a window visitors see "maintenance" and nothing else, and what the checks
# really say is for the admin (2.1.1, decided with the owner).
_ADMIN_ONLY_DERIVED = {"checked_status", "in_maintenance"}


def test_api_status_keeps_every_other_service_field(client):
    """External devices read this endpoint, so the trim is exactly those keys (the
    probe address and how it is probed stay private) - nothing else may disappear."""
    sid = db.create_service({"name": "Svc", "url": "https://s.example", "check_url": "http://h/",
                              "run_target": "host"})
    row = db.get_service(sid)
    published = next(s for s in client.get("/api/status").get_json()["services"] if s["id"] == sid)
    expected = (set(row) - {"check_url", "check_type", "run_target"} - _ADMIN_ONLY_DERIVED) | {
        "links", "uptime", "in_grace_period", "retrying", "open_reports_count",
        "run_target_label", "dependency_names"}
    assert set(published) == expected


def test_api_status_publishes_only_the_allow_listed_keys(client):
    """A column added to `services` must not reach /api/status by accident: the
    published keys are an explicit list, so a new one fails here until someone decides."""
    sid = db.create_service({"name": "Svc", "url": "https://s.example", "check_url": "http://h/",
                              "run_target": "host", "show_run_target_public": 1})
    published = next(s for s in client.get("/api/status").get_json()["services"] if s["id"] == sid)
    assert set(published) == routes_api._API_SERVICE_KEYS | {"run_target"}
    row = db.get_service(sid)
    assert set(row) - {"check_url", "check_type", "run_target"} - _ADMIN_ONLY_DERIVED \
        <= routes_api._API_SERVICE_KEYS


def test_hsts_is_sent_only_once_https_cookies_are_switched_on(client, monkeypatch):
    """On a plain-HTTP LAN install HSTS would lock browsers out of its http:// address,
    so it follows the same switch that marks the cookie Secure."""
    assert "Strict-Transport-Security" not in client.get("/").headers
    monkeypatch.setattr(app_module.config, "FORCE_HTTPS_COOKIES", True)
    hsts = client.get("/").headers["Strict-Transport-Security"]
    assert hsts == f"max-age={app_module.HSTS_MAX_AGE_SECONDS}"
    assert "includeSubDomains" not in hsts


def test_first_run_rejects_a_password_shorter_than_the_minimum(client):
    short = "x" * (app_module.MIN_ADMIN_PASSWORD_LENGTH - 1)
    resp = client.post("/admin/login", data={"password": short, "confirm": short},
                       follow_redirects=True)
    assert f"at least {app_module.MIN_ADMIN_PASSWORD_LENGTH} characters".encode() in resp.data
    assert db.get_setting("admin_password_hash") is None
    ok = "x" * app_module.MIN_ADMIN_PASSWORD_LENGTH
    assert client.post("/admin/login", data={"password": ok, "confirm": ok}).status_code == 302


def test_security_headers_cover_base_uri_forms_objects_and_browser_features(client):
    resp = client.get("/")
    csp = resp.headers["Content-Security-Policy"]
    for directive in ("base-uri 'self'", "form-action 'self'", "object-src 'none'"):
        assert directive in csp
    assert "camera=()" in resp.headers["Permissions-Policy"]
    assert resp.headers["Cross-Origin-Opener-Policy"] == "same-origin"


def test_uploaded_files_are_served_sandboxed_but_other_static_files_are_not(client):
    upload_dir = os.path.join(app_module.app.root_path, "static", "uploads")
    os.makedirs(upload_dir, exist_ok=True)
    path = os.path.join(upload_dir, "test-sandbox.svg")
    with open(path, "w") as f:
        f.write('<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>')
    try:
        resp = client.get("/static/uploads/test-sandbox.svg")
        assert resp.status_code == 200
        assert resp.headers["Content-Security-Policy"] == "sandbox"
    finally:
        os.remove(path)
    assert client.get("/").headers["Content-Security-Policy"] != "sandbox"


def _statements_for(client, path, monkeypatch):
    """How many SQL statements one request runs, counted with SQLite's own trace hook
    on every connection it opens."""
    real_connect = sqlite3.connect
    statements = []

    def tracing_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", tracing_connect)
        assert client.get(path).status_code == 200
    return len(statements)


def test_the_public_page_query_count_does_not_grow_with_the_data(client, monkeypatch):
    """Every per-item lookup on the public page is a grouped query now - dependencies,
    each maintenance window's services - so five times the services, windows and
    reports must cost the same number of statements. A new per-item query in a loop
    shows up here as a difference."""
    def add(n, start):
        ids = [db.create_service({"name": f"S{start + i}", "url": "", "show_dependencies_public": 1})
               for i in range(n)]
        for sid in ids[1:]:
            db.set_service_dependencies(sid, [ids[0]])
        for i, sid in enumerate(ids):
            db.create_maintenance_window({"title": f"W{start + i}", "starts_at": "2099-01-01T00:00",
                                           "ends_at": "2099-01-02T00:00"}, service_ids=[sid])
            db.create_problem_report("x", "", sid)

    add(3, 0)
    _statements_for(client, "/", monkeypatch)       # warm the uptime cache
    few = _statements_for(client, "/", monkeypatch)
    add(12, 100)
    many = _statements_for(client, "/", monkeypatch)
    assert many == few, f"{few} statements for 3 services, {many} for 15"


def test_grouped_lookups_return_what_the_per_item_ones_did(isolated_db):
    a, b, c = (db.create_service({"name": n, "url": "", "sort_order": i})
               for i, n in enumerate(("A", "B", "C")))
    db.set_service_dependencies(a, [c, b])
    assert db.list_dependencies_for_services([a, b]) == {a: db.get_service_dependencies(a), b: []}

    mid = db.create_maintenance_window({"title": "W", "starts_at": "2099-01-01T00:00",
                                         "ends_at": "2099-01-02T00:00"}, service_ids=[c, a])
    window = next(w for w in db.list_maintenance_windows() if w["id"] == mid)
    assert window["services"] == db._get_window_services(mid)
    assert window["service_names"] == "A, C"

    db.create_problem_report("general", "", None)
    db.create_problem_report("about b", "", b)
    gone = db.create_service({"name": "Gone", "url": ""})
    db.create_problem_report("orphan", "", gone)
    db.delete_service(gone)
    names = {r["message"]: r["service_name"] for r in db.list_problem_reports()}
    assert names == {"general": None, "about b": "B", "orphan": None}


def test_admin_report_create_incident(client):
    sid = db.list_services()[0]["id"]
    rid = db.create_problem_report("Jellyfin login is broken", "", sid)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post(f"/admin/reports/{rid}/create-incident")
    assert resp.status_code == 302
    incidents = db.list_incidents()
    assert len(incidents) == 1
    assert "Jellyfin login is broken" in incidents[0]["title"]
    assert {s["id"] for s in incidents[0]["services"]} == {sid}
    assert db.get_problem_report(rid)["status"] == "resolved"


def test_admin_report_delete(client):
    rid = db.create_problem_report("To delete", "", None)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post(f"/admin/reports/{rid}/delete")
    assert resp.status_code == 302
    assert db.get_problem_report(rid) is None


def test_public_service_card_links_to_report_form(client):
    sid = db.list_services()[0]["id"]
    html = client.get("/").data.decode()
    assert f"/report?service_id={sid}" in html


def test_public_service_card_hides_report_button_when_disabled_for_service(client):
    service = db.list_services()[0]
    db.update_service(service["id"], {**service, "show_report_button": 0})

    html = client.get("/").data.decode()
    assert f"/report?service_id={service['id']}" not in html


def test_admin_maintenance_window_crud(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.list_services()[0]["id"]

    resp = client.post("/admin/maintenance/new", data={
        "service_id": sid, "title": "Upgrade", "description": "Disk swap",
        "starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00",
    })
    assert resp.status_code == 302
    windows = db.list_maintenance_windows()
    assert len(windows) == 1
    assert windows[0]["service_names"] == db.get_service(sid)["name"]

    resp = client.post(f"/admin/maintenance/{windows[0]['id']}/delete")
    assert resp.status_code == 302
    assert db.list_maintenance_windows() == []


def _checked_service_checkbox_values(html):
    """Every <input type="checkbox" name="service_id" value="N" ...> tag's value,
    keyed to whether that specific tag carries the "checked" attribute - avoids
    false positives from unrelated "checked" substrings elsewhere on the page
    (e.g. field-hint prose)."""
    checked = set()
    for m in re.finditer(r'<input type="checkbox" name="service_id" value="(\d+)"([^>]*)>', html):
        if re.search(r'(?<![\w-])checked(?![\w-])', m.group(2)):
            checked.add(int(m.group(1)))
    return checked


def test_admin_maintenance_new_form_has_no_services_preselected(client):
    """Regression test for the operator-precedence bug where the "new" form's
    checkbox/option list defaulted every service to selected/checked regardless
    of what the admin actually wanted (see admin_maintenance_form.html)."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/maintenance/new")
    assert resp.status_code == 200
    assert _checked_service_checkbox_values(resp.data.decode()) == set()


def test_admin_maintenance_edit_form_preselects_only_its_own_services(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    services = db.list_services()
    s1 = services[0]["id"]

    client.post("/admin/maintenance/new", data={
        "service_id": [str(s1)], "title": "Upgrade",
        "starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00",
    })
    mid = db.list_maintenance_windows()[0]["id"]

    resp = client.get(f"/admin/maintenance/{mid}/edit")
    assert _checked_service_checkbox_values(resp.data.decode()) == {s1}


def test_admin_maintenance_form_offers_each_mapped_machine_with_its_services(client):
    """The "Whole machine" shortcut: one button per host/VM that has services mapped
    to it (services.run_target), carrying exactly those services' ids. Built from the
    services, not the live VM snapshot, so it works in this sandbox (no Hyper-V)."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    for svc in db.list_services():
        db.update_service(svc["id"], {**svc, "run_target": ""})
    a = db.get_service(db.create_service({"name": "Jellyfin", "run_target": "vm:Media"}))
    b = db.get_service(db.create_service({"name": "Sonarr", "run_target": "vm:Media"}))
    c = db.get_service(db.create_service({"name": "SMB", "run_target": "host"}))

    html = client.get("/admin/maintenance/new").data.decode()
    buttons = dict((label.strip(), ids) for ids, label in re.findall(
        r'data-service-ids="([\d,]*)">([^<]*)<span', html))
    assert buttons[f"Host ({platform.node()})"] == str(c["id"])
    assert sorted(buttons["VM: Media"].split(",")) == sorted([str(a["id"]), str(b["id"])])
    assert len(buttons) == 2
    # A shortcut only - nothing is ticked until the admin clicks.
    assert _checked_service_checkbox_values(html) == set()


def test_admin_maintenance_form_has_no_machine_buttons_when_nothing_is_mapped(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    for svc in db.list_services():
        db.update_service(svc["id"], {**svc, "run_target": ""})
    html = client.get("/admin/maintenance/new").data.decode()
    assert "device-pick" not in html


def test_admin_maintenance_new_rejects_zero_services(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/maintenance/new", data={
        "title": "Upgrade", "starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00",
    })
    assert resp.status_code == 200
    assert db.list_maintenance_windows() == []


def test_admin_incident_new_accepts_multiple_services(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    services = db.list_services()
    s1, s2 = services[0]["id"], services[1]["id"]

    resp = client.post("/admin/incidents/new", data={
        "title": "Storage outage", "status": "investigating", "service_id": [str(s1), str(s2)],
    })
    assert resp.status_code == 302
    incident = db.list_incidents()[0]
    assert {s["id"] for s in incident["services"]} == {s1, s2}


def test_admin_maintenance_edit_route(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    services = db.list_services()
    s1, s2 = services[0]["id"], services[1]["id"]

    client.post("/admin/maintenance/new", data={
        "service_id": s1, "title": "Upgrade", "starts_at": "2099-01-01T00:00", "ends_at": "2099-01-02T00:00",
    })
    mid = db.list_maintenance_windows()[0]["id"]

    resp = client.get(f"/admin/maintenance/{mid}/edit")
    assert resp.status_code == 200

    resp = client.post(f"/admin/maintenance/{mid}/edit", data={
        "service_id": [str(s1), str(s2)], "title": "Upgrade (rescheduled)",
        "starts_at": "2099-02-01T00:00", "ends_at": "2099-02-02T00:00",
    })
    assert resp.status_code == 302
    window = db.get_maintenance_window(mid)
    assert window["title"] == "Upgrade (rescheduled)"
    assert {s["id"] for s in window["services"]} == {s1, s2}


def test_admin_maintenance_edit_keeps_services_once_applied(client):
    """Once a window is applied (currently forcing maintenance), its service
    selector is disabled client-side and submits nothing - the route must treat a
    missing service_id list as "leave services alone", not "clear them"."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.list_services()[0]["id"]

    client.post("/admin/maintenance/new", data={
        "service_id": sid, "title": "Ongoing", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    })
    mid = db.list_maintenance_windows()[0]["id"]
    assert db.get_maintenance_window(mid)["applied"] == 1

    resp = client.post(f"/admin/maintenance/{mid}/edit", data={
        "title": "Ongoing (renamed)", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    })
    assert resp.status_code == 302
    window = db.get_maintenance_window(mid)
    assert window["title"] == "Ongoing (renamed)"
    assert [s["id"] for s in window["services"]] == [sid]


def test_admin_maintenance_window_with_past_start_applies_immediately(client):
    """Regression test: scheduling a window with a start time already in the past
    (e.g. logging maintenance that started two days ago and is still ongoing) must
    flip the service to 'maintenance' right away, not wait for the next background
    health-check cycle (which could be minutes away)."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.list_services()[0]["id"]

    resp = client.post("/admin/maintenance/new", data={
        "service_id": sid, "title": "Ongoing disk swap",
        "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    })
    assert resp.status_code == 302
    assert db.get_service(sid)["status"] == "maintenance"
    assert db.get_service(sid)["in_maintenance"] is True


def test_auto_incident_lifecycle_fires_notifications(isolated_db, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_async", lambda title, msg, **kw: calls.append((title, msg)))
    service = db.list_services()[0]

    health_module._handle_incident_lifecycle(service, previous_status="operational", new_status="down")
    assert calls == []  # queued for the end of the cycle, not sent from the worker
    health_module._flush_incident_alerts()
    health_module._handle_incident_lifecycle(service, previous_status="down", new_status="operational")
    health_module._flush_incident_alerts()

    assert calls[0][0] == f"{service['name']} is down"
    assert calls[1][0] == f"{service['name']} has recovered"


def test_services_going_down_in_the_same_cycle_make_one_alert(isolated_db, monkeypatch):
    """A crashed server takes every service down in one cycle: that is one event, and
    it used to be one email, Discord post and push per service."""
    calls = []
    monkeypatch.setattr(notifications, "notify_async",
                        lambda title, msg, **kw: calls.append((title, msg, kw)))
    names = ["Alpha", "Beta", "Gamma"]
    services = [db.get_service(db.create_service({"name": n, "url": "", "description": ""}))
                for n in names]
    for s in services:
        health_module._handle_incident_lifecycle(s, previous_status="operational", new_status="down")
    health_module._flush_incident_alerts()
    assert len(calls) == 1
    title, message, kw = calls[0]
    assert title == "3 services are down" and kw["kind"] == "down"
    assert all(f"**{n}**" in message for n in names)

    calls.clear()
    for s in services:
        health_module._handle_incident_lifecycle(s, previous_status="down", new_status="operational")
    health_module._flush_incident_alerts()
    assert [c[0] for c in calls] == ["3 services have recovered"]
    assert "down for" in calls[0][1]

    health_module._flush_incident_alerts()  # nothing left over
    assert len(calls) == 1


def test_a_recovery_says_how_long_it_was_down(isolated_db, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_async",
                        lambda title, msg, **kw: calls.append(kw))
    health_module._queue_incident_alert("recovered", "Jellyfin", since="2000-01-01T00:00:00+00:00")
    health_module._flush_incident_alerts()
    assert calls[0]["facts"][1][0] == "Down for" and calls[0]["facts"][1][1].endswith("days")


def test_humanize_duration():
    h = health_module._humanize_duration
    assert h(20) == "less than a minute" and h(12 * 60) == "12 min"
    assert h(125 * 60) == "2 h 5 min" and h(3 * 3600) == "3 h" and h(5 * 86400) == "5 days"


def test_incident_update_fires_notification(client, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify", lambda title, msg, **kw: calls.append((title, msg)))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.create_incident({"title": "Test outage", "status": "investigating"})
    iid = db.list_incidents()[0]["id"]

    client.post(f"/admin/incidents/{iid}/updates", data={"message": "Looking into it", "status": "identified"})

    assert len(calls) == 1
    assert "identified" in calls[0][0]
    assert "Looking into it" in calls[0][1]


def test_the_health_check_never_waits_on_a_notification(isolated_db, monkeypatch):
    """Audit #P4: notify() makes up to three outbound calls in a row (Discord, ntfy,
    SMTP, each with its own timeout), and the incident, TLS and low-disk alerts used to
    call it on the check worker itself - so a slow channel held a check slot exactly when
    many services were going down at once. They go through notify_async() now."""
    import threading
    release = threading.Event()
    monkeypatch.setattr(notifications, "notify", lambda *a, **k: release.wait(timeout=10))
    service = db.list_services()[0]
    started = time.monotonic()
    try:
        health_module._handle_incident_lifecycle(service, previous_status="operational",
                                                 new_status="down")
        assert time.monotonic() - started < 2
    finally:
        release.set()


def test_maintenance_events_fire_notifications(isolated_db, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_async", lambda title, msg, **kw: calls.append((title, msg)))
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Upgrade", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })
    health_module._process_maintenance_and_notify()

    # Both start and end are due at once here (window fully in the past) - both fire.
    titles = [c[0] for c in calls]
    assert any(t.startswith("Maintenance started") for t in titles)
    assert any(t.startswith("Maintenance ended") for t in titles)


def test_multi_service_maintenance_sends_one_notification_not_one_per_service(
        isolated_db, monkeypatch):
    """A window covering several services is one thing that happened. It used to send
    one admin notification (Discord webhook + ntfy + email) and queue one per-user
    notification per *service*, so ticking five services meant five near-identical
    emails and five DMs in a row - reported 2026-09-05."""
    admin_calls = []
    subscriber_calls = []
    monkeypatch.setattr(notifications, "notify_async",
                        lambda title, msg, **kw: admin_calls.append((title, msg)))
    monkeypatch.setattr(app_module.user_notify, "notify_service_subscribers",
                        lambda event, subject, body, **kw:
                            subscriber_calls.append((event, subject, body)))

    ids = [db.create_service({"name": n, "url": "", "description": ""})
           for n in ("Alpha", "Beta", "Gamma")]
    db.create_maintenance_window({
        "title": "Upgrade", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    }, service_ids=ids)

    health_module._process_maintenance_and_notify()

    # Both transitions are due at once (the window is entirely in the past), so this
    # is exactly two notifications - one per transition - not two per service.
    assert len(admin_calls) == 2, admin_calls
    assert len(subscriber_calls) == 2, subscriber_calls
    assert [c[0] for c in admin_calls] == ["Maintenance started: Alpha, Beta, Gamma",
                                           "Maintenance ended: Alpha, Beta, Gamma"]

    # And every covered service is named in the one message that gets sent.
    for name in ("Alpha", "Beta", "Gamma"):
        assert name in admin_calls[0][1]
        assert name in subscriber_calls[0][1]
        assert name in subscriber_calls[0][2]
    assert "Alpha, Beta and Gamma are now under maintenance" in subscriber_calls[0][2]
    assert "Maintenance on Alpha, Beta and Gamma has finished" in subscriber_calls[1][2]


def test_single_service_maintenance_wording_is_unchanged(isolated_db, monkeypatch):
    """The grouping above must not turn a one-service window's message into a plural."""
    subscriber_calls = []
    monkeypatch.setattr(notifications, "notify_async", lambda title, msg, **kw: None)
    monkeypatch.setattr(app_module.user_notify, "notify_service_subscribers",
                        lambda event, subject, body, **kw:
                            subscriber_calls.append((event, subject, body)))
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Upgrade",
        "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })

    health_module._process_maintenance_and_notify()

    name = db.get_service(sid)["name"]
    assert subscriber_calls[0][1] == f"Maintenance started: {name}"
    assert subscriber_calls[0][2] == f"{name} is now under maintenance (Upgrade)."
    assert subscriber_calls[1][2] == f"Maintenance on {name} has finished (Upgrade)."


def test_two_separate_windows_still_notify_separately(isolated_db, monkeypatch):
    """Grouping is per window, not per run - two unrelated windows starting in the
    same cycle are two different things and must stay two notifications."""
    admin_calls = []
    monkeypatch.setattr(notifications, "notify_async",
                        lambda title, msg, **kw: admin_calls.append((title, msg)))
    monkeypatch.setattr(app_module.user_notify, "notify_service_subscribers",
                        lambda *a, **kw: None)
    a = db.create_service({"name": "Alpha", "url": "", "description": ""})
    b = db.create_service({"name": "Beta", "url": "", "description": ""})
    for title, sid in (("Upgrade A", a), ("Upgrade B", b)):
        db.create_maintenance_window({
            "service_id": sid, "title": title,
            "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
        })

    health_module._process_maintenance_and_notify()

    assert len(admin_calls) == 2
    assert {c[1] for c in admin_calls} == {"Alpha: Upgrade A", "Beta: Upgrade B"}


def test_service_list_phrase_reads_as_prose():
    assert health_module._service_list_phrase([]) == ""
    assert health_module._service_list_phrase(["Alpha"]) == "Alpha"
    assert health_module._service_list_phrase(["Alpha", "Beta"]) == "Alpha and Beta"
    assert health_module._service_list_phrase(["A", "B", "C"]) == "A, B and C"


def test_lowdisk_threshold_blank_means_disabled(isolated_db):
    assert health_module._lowdisk_threshold() is None
    db.set_setting("lowdisk_percent_threshold", "90")
    assert health_module._lowdisk_threshold() == 90


def test_check_low_disk_space_fires_once_on_cross_and_once_on_recovery(isolated_db, monkeypatch):
    db.set_setting("lowdisk_percent_threshold", "90")
    calls = []
    monkeypatch.setattr(notifications, "notify_async", lambda title, msg, **kw: calls.append((title, msg)))

    low = {"disks": [{"path": "/", "display_name": "/", "percent": 95, "free_gb": 2}]}
    health_module._check_low_disk_space(low)
    assert [c[0] for c in calls] == ["Low disk space on /"]

    # Still low on the next cycle - no repeat notification.
    health_module._check_low_disk_space(low)
    assert [c[0] for c in calls] == ["Low disk space on /"]

    recovered = {"disks": [{"path": "/", "display_name": "/", "percent": 50, "free_gb": 40}]}
    health_module._check_low_disk_space(recovered)
    assert [c[0] for c in calls] == ["Low disk space on /", "Disk space back to normal on /"]


def test_check_low_disk_space_noop_when_threshold_unset(isolated_db, monkeypatch):
    calls = []
    monkeypatch.setattr(notifications, "notify_async", lambda title, msg, **kw: calls.append((title, msg)))
    health_module._check_low_disk_space({"disks": [{"path": "/", "display_name": "/", "percent": 99, "free_gb": 1}]})
    assert calls == []


def test_low_disk_alert_state_survives_restart_no_duplicate_notification(isolated_db, monkeypatch):
    """Regression test: state must be read from the DB, not an in-process cache -
    a restart while a disk is still low must not re-send the notification. Simulated
    here by writing the "already low" state directly via db.set_low_disk_alert_state
    (standing in for a previous process's cycle) rather than going through
    _check_low_disk_space first, since there's no module-level state left to reset."""
    db.set_setting("lowdisk_percent_threshold", "90")
    db.set_low_disk_alert_state("/", True)
    calls = []
    monkeypatch.setattr(notifications, "notify_async", lambda title, msg, **kw: calls.append((title, msg)))

    still_low = {"disks": [{"path": "/", "display_name": "/", "percent": 95, "free_gb": 2}]}
    health_module._check_low_disk_space(still_low)

    assert calls == []


def test_admin_settings_general_saves_lowdisk_threshold(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/monitoring", data={"lowdisk_percent_threshold": "85"})
    assert resp.status_code == 302
    assert db.get_setting("lowdisk_percent_threshold") == "85"


def test_overall_badge_renders_svg(client):
    resp = client.get("/badge.svg")
    assert resp.status_code == 200
    assert resp.mimetype == "image/svg+xml"
    assert b"operational" in resp.data


def test_service_badge_renders_svg(client):
    sid = db.list_services()[0]["id"]
    resp = client.get(f"/badge/{sid}.svg")
    assert resp.status_code == 200
    assert b"Jellyfin" in resp.data


def test_service_badge_404s_for_unknown_service(client):
    resp = client.get("/badge/99999.svg")
    assert resp.status_code == 404


def test_badge_escapes_service_name(client):
    """A service name containing XML-special characters must not break the SVG or
    allow markup injection - this is admin-controlled input, but still worth guarding."""
    sid = db.create_service({"name": "<script>&\"'", "url": "http://example.com"})
    resp = client.get(f"/badge/{sid}.svg")
    assert resp.status_code == 200
    assert b"<script>" not in resp.data
    assert b"&lt;script&gt;" in resp.data


def test_feed_renders_valid_rss(client):
    db.create_announcement({"title": "Heads up", "message": "Doing some work tonight."})
    db.create_incident({"title": "Test outage", "status": "resolved"})

    resp = client.get("/feed.xml")
    assert resp.status_code == 200
    assert resp.mimetype == "application/rss+xml"

    import xml.etree.ElementTree as ET
    root = ET.fromstring(resp.data)
    items = root.findall("./channel/item")
    titles = [item.findtext("title") for item in items]
    assert any("Heads up" in t for t in titles)
    assert any("Test outage" in t for t in titles)


def test_feed_escapes_special_characters(client):
    db.create_announcement({"title": "<script>alert(1)</script>", "message": "A & B"})
    resp = client.get("/feed.xml")
    assert resp.status_code == 200
    assert b"<script>alert" not in resp.data
    import xml.etree.ElementTree as ET
    ET.fromstring(resp.data)  # must still parse as valid XML


def test_admin_discord_bot_page_shows_unconfigured_state(client, monkeypatch):
    import config
    monkeypatch.setattr(config, "DISCORD_BOT_TOKEN", "")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/discord-bot")
    assert resp.status_code == 200
    assert b"Not configured" in resp.data


def test_admin_discord_bot_settings_persist(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/discord-bot", data={
        "command_name": "!Portal Status", "update_presence": "on", "channel_command_enabled": "on",
        "include_services": "on", "include_incidents": "on", "resource_cpu": "on",
        "allowed_user_ids": "123,456\n789",
    })
    assert resp.status_code == 302
    assert db.get_setting("discordbot_command_name") == "portalstatus"  # sanitized on save
    assert db.get_setting("discordbot_update_presence") == "1"
    assert db.get_setting("discordbot_channel_command_enabled") == "1"
    assert db.get_setting("discordbot_include_announcements") == "0"  # omitted -> off
    assert db.get_setting("discordbot_resource_cpu") == "1"
    assert db.get_setting("discordbot_resource_memory") == "0"  # omitted -> off
    assert db.get_setting("discordbot_allowed_user_ids") == "123, 456, 789"  # normalized on save


def test_admin_discord_bot_guilds_page(client, monkeypatch):
    import config
    import discord_bot
    monkeypatch.setattr(config, "DISCORD_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(discord_bot, "_state", {
        "connected": True, "user": "TestBot#0001", "last_error": None,
        "guilds": [{"id": "111", "name": "Home Lab", "channels": [{"id": "555", "name": "general"}]}],
    })
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/discord-bot/guilds")
    assert resp.status_code == 200
    assert b"Home Lab" in resp.data
    assert b"general" in resp.data

    resp = client.post("/admin/discord-bot/guilds", data={"channel_whitelist": "555,666"})
    assert resp.status_code == 302
    assert db.get_setting("discordbot_channel_whitelist") == "555, 666"


def test_admin_resources_vm_table_does_not_use_inline_onsubmit_with_vm_name(client, monkeypatch):
    """Regression test for a real XSS finding from this session's security review:
    a Hyper-V VM name (not necessarily set by the portal's own admin - anyone able
    to create/rename a VM on the host) used to be interpolated directly into an
    inline onsubmit="confirm('...')" handler. Jinja's HTML-attribute escaping
    doesn't protect a value that's re-parsed as JS after the browser HTML-decodes
    the attribute, so a name containing a quote could break out and inject script.
    Confirmation must be wired up from a plain data-* attribute + a JS listener
    instead, never string-built into an executable JS context server-side."""
    monkeypatch.setattr(app_module.monitoring, "get_cached_vm_snapshot", lambda: [
        {"name": "evil'); alert(1); //", "state": "Running", "uptime": "1h"},
    ])
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/resources")

    assert resp.status_code == 200
    assert b"onsubmit" not in resp.data
    assert b"vm-control-trigger" in resp.data
    assert b'data-vm-name="evil' in resp.data


def test_admin_host_control_route_rejects_unknown_action(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/resources/host-control", data={"action": "format-drive"})
    assert resp.status_code == 302
    resp = client.get("/admin/resources")
    assert b"Unknown host action" in resp.data


def test_admin_host_control_route_calls_monitoring_and_flashes_result(client, monkeypatch):
    """Only ever exercises this through a mocked monitoring.control_host() - never
    the real function, which would actually try to run a shutdown/restart command
    on whatever machine runs the test suite."""
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_host",
                         lambda action: calls.append(action) or (True, f"Host {action} command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post("/admin/resources/host-control", data={"action": "restart"})

    assert resp.status_code == 302
    assert calls == ["restart"]
    resp = client.get("/admin/resources")
    assert b"Host restart command sent" in resp.data


def test_admin_host_control_requires_login(client):
    resp = client.post("/admin/resources/host-control", data={"action": "restart"})
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


# ---------------------------------------------------------------------------
# /admin/logs
# ---------------------------------------------------------------------------
def _seed_logs(tmp_path, monkeypatch, files=None):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    files = files or {"app.log": (
        "2026-09-03 10:00:00,000 INFO [app] portal started\n"
        "2026-09-03 10:00:01,000 ERROR [monitoring] disk read failed\n"
        "Traceback (most recent call last):\n"
        "RuntimeError: boom\n")}
    for name, content in files.items():
        (log_dir / name).write_text(content, encoding="utf-8")
    monkeypatch.setattr(app_module.logging_setup, "LOG_DIR", str(log_dir))
    monkeypatch.setattr(app_module.logging_setup, "LOG_FILE", str(log_dir / "app.log"))
    return log_dir


def test_admin_logs_requires_login(client):
    resp = client.get("/admin/logs")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


def test_admin_logs_download_requires_login(client):
    resp = client.get("/admin/logs/download")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


def test_admin_logs_page_shows_recent_entries(client, tmp_path, monkeypatch):
    _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/logs")

    assert resp.status_code == 200
    assert b"portal started" in resp.data
    assert b"disk read failed" in resp.data
    assert b"RuntimeError: boom" in resp.data  # the traceback stays with its error


def test_admin_logs_level_filter_hides_lower_levels(client, tmp_path, monkeypatch):
    _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/logs?level=ERROR")

    assert b"disk read failed" in resp.data
    assert b"portal started" not in resp.data


def test_admin_logs_ignores_a_junk_limit_or_level(client, tmp_path, monkeypatch):
    """Both come straight from the query string, so both are validated against a
    fixed set rather than trusted - an unbounded limit is a way to ask the server
    for arbitrarily much work."""
    _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/logs?limit=999999&level=../etc/passwd")

    assert resp.status_code == 200
    # The page-size control shows what was actually applied, so this asserts the
    # clamp itself rather than merely that the option exists in the dropdown.
    assert b'value="200" selected' in resp.data
    assert b'value="999999"' not in resp.data


def test_admin_logs_page_renders_with_no_log_file_yet(client, tmp_path, monkeypatch):
    """init_logging() only runs from the __main__ blocks, so under the test client -
    and on a portal started some other way - there is genuinely no file."""
    monkeypatch.setattr(app_module.logging_setup, "LOG_DIR", str(tmp_path / "nope"))
    monkeypatch.setattr(app_module.logging_setup, "LOG_FILE", str(tmp_path / "nope" / "app.log"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/logs")

    assert resp.status_code == 200
    assert b"No log file yet" in resp.data


def test_admin_logs_tail_requires_login(client):
    resp = client.get("/admin/logs/tail")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


def test_admin_logs_tail_returns_only_what_was_appended(client, tmp_path, monkeypatch):
    """The whole point of the byte cursor: a poll on an idle portal transfers no
    entries at all, and one after a new line transfers exactly that line."""
    log_dir = _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    offset = app_module.logging_setup.log_size()

    quiet = client.get(f"/admin/logs/tail?since={offset}")
    assert quiet.status_code == 200
    assert b"log-entry" not in quiet.data
    assert f'data-log-offset="{offset}"'.encode() in quiet.data

    with open(log_dir / "app.log", "a", encoding="utf-8") as fh:
        fh.write("2026-09-03 11:00:00,000 WARNING [app] something new\n")

    resp = client.get(f"/admin/logs/tail?since={offset}")
    assert b"something new" in resp.data
    assert resp.data.count(b"log-entry") == 1  # not the entries that were already shown
    assert b'data-log-reset="0"' in resp.data


def test_admin_logs_tail_says_to_reset_when_the_file_rotated(client, tmp_path, monkeypatch):
    """Midnight rotation leaves a shorter file, so the caller's cursor points past the
    end of it - answering with a partial read would silently drop entries."""
    log_dir = _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    (log_dir / "app.log").write_text(
        "2026-09-04 00:00:01,000 INFO [app] fresh day\n", encoding="utf-8")

    resp = client.get("/admin/logs/tail?since=999999")

    assert b'data-log-reset="1"' in resp.data
    assert b"fresh day" in resp.data


def test_admin_logs_tail_applies_the_same_level_filter(client, tmp_path, monkeypatch):
    log_dir = _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    offset = app_module.logging_setup.log_size()
    with open(log_dir / "app.log", "a", encoding="utf-8") as fh:
        fh.write("2026-09-03 11:00:00,000 INFO [app] chatter\n"
                  "2026-09-03 11:00:01,000 ERROR [app] real problem\n")

    resp = client.get(f"/admin/logs/tail?since={offset}&level=ERROR")

    assert b"real problem" in resp.data
    assert b"chatter" not in resp.data


def test_admin_logs_tail_ignores_a_junk_cursor(client, tmp_path, monkeypatch):
    _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    for cursor in ("", "abc", "-5", "../../etc/passwd"):
        resp = client.get("/admin/logs/tail", query_string={"since": cursor})
        assert resp.status_code == 200, cursor
        assert b'data-log-reset="1"' in resp.data, cursor


def test_admin_logs_page_carries_the_starting_offset(client, tmp_path, monkeypatch):
    """Without it the first poll has no cursor, resets, and re-renders everything
    that is already on screen."""
    _seed_logs(tmp_path, monkeypatch)
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/logs")

    assert f'data-log-offset="{app_module.logging_setup.log_size()}"'.encode() in resp.data


def test_admin_logs_download_streams_every_file_oldest_first(client, tmp_path, monkeypatch):
    _seed_logs(tmp_path, monkeypatch, {"app.log": "newest\n", "app.log.1": "older\n"})
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/logs/download")

    assert resp.status_code == 200
    assert resp.data == b"older\nnewest\n"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert resp.headers["Content-Disposition"].endswith('.log"')


def test_admin_logs_download_one_named_file(client, tmp_path, monkeypatch):
    _seed_logs(tmp_path, monkeypatch, {"app.log": "newest\n", "app.log.1": "older\n"})
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.get("/admin/logs/download?name=app.log.1")

    assert resp.status_code == 200
    assert resp.data == b"older\n"


def test_admin_logs_download_refuses_anything_that_is_not_a_log_file(client, tmp_path, monkeypatch):
    """The name is matched against a generated list, never joined onto a path - so
    this can't be pointed at the database sitting one directory up."""
    log_dir = _seed_logs(tmp_path, monkeypatch)
    (log_dir.parent / "portal.db").write_text("secret", encoding="utf-8")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    for name in ("../portal.db", "portal.db", "app.log.9", "/etc/passwd"):
        resp = client.get("/admin/logs/download", query_string={"name": name})
        assert resp.status_code == 404, name


def test_admin_system_page_renders(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/system")
    assert resp.status_code == 200
    assert b"Restart app" in resp.data
    assert b"Restart Discord bot" in resp.data


def test_admin_system_restart_app_calls_restart_process(client, monkeypatch):
    """Only ever exercises this through a mocked _restart_process() - never the
    real function, which would actually os.execv the running test-suite process."""
    calls = []
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post("/admin/system/restart", data={"component": "app"})
    assert resp.status_code == 302
    assert calls == ["restart"]


def test_admin_system_restart_discord_bot_calls_discord_bot_restart(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.config, "DISCORD_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(app_module.discord_bot, "restart", lambda: calls.append("restart"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post("/admin/system/restart", data={"component": "discord-bot"})
    assert resp.status_code == 302
    assert calls == ["restart"]


def test_admin_system_restart_discord_bot_requires_configured_token(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.config, "DISCORD_BOT_TOKEN", "")
    monkeypatch.setattr(app_module.discord_bot, "restart", lambda: calls.append("restart"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post("/admin/system/restart", data={"component": "discord-bot"}, follow_redirects=True)
    assert b"not configured" in resp.data
    assert calls == []


def test_admin_system_restart_rejects_unknown_component(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post("/admin/system/restart", data={"component": "bogus"}, follow_redirects=True)
    assert b"Unknown restart target" in resp.data
    assert calls == []


def test_admin_system_restart_requires_login(client):
    resp = client.post("/admin/system/restart", data={"component": "app"})
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


def test_admin_system_restart_step_up_2fa_blocks_without_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    _enable_totp_directly()

    resp = client.post("/admin/system/restart", data={"component": "app"}, follow_redirects=True)
    assert b"2FA code" in resp.data
    assert calls == []


def test_admin_system_restart_step_up_2fa_allows_with_correct_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    resp = client.post("/admin/system/restart",
                        data={"component": "app", "totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    assert calls == ["restart"]


# ---------------------------------------------------------------------------
# About page / in-app update
# ---------------------------------------------------------------------------
# Every test here mocks updater.perform_update() and app._restart_process(). A real
# update is never downloaded and the test-suite process is never os.execv'd - same
# standing rule as monitoring.control_host().
def _login(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})


def _fake_update_available(latest="9.9.9"):
    app_module.updater._update_cache["result"] = {
        "ok": True, "error": None, "channel": "stable", "current": app_module.config.VERSION,
        "current_display": app_module.config.VERSION_DISPLAY, "latest": latest,
        "latest_url": "https://example.invalid/release", "latest_name": f"v{latest}",
        "published_at": "2026-08-10T12:00:00Z", "prerelease": False,
        "update_available": True, "ahead": False, "checked_at": "2026-08-10T12:00:00+00:00",
    }


@pytest.fixture(autouse=True)
def _update_test_environment(monkeypatch):
    """Two module-level globals that would otherwise leak between tests:

    * the update cache - one test's fake result must not show up in the next (or in
      the admin nav's "update available" badge);
    * config.IS_GIT_CHECKOUT, which is genuinely True while running the suite from
      this repo. Every update route and the About page's button correctly refuse in
      that state, so tests exercising them have to stand in for a normal install
      (an extracted release zip, no .git). The dedicated
      test_update_route_refuses_on_a_git_checkout sets it back to True.
    """
    monkeypatch.setattr(app_module.config, "IS_GIT_CHECKOUT", False)
    app_module.updater._update_cache["result"] = None
    app_module.updater._update_cache["refreshed_monotonic"] = None
    yield
    app_module.updater._update_cache["result"] = None
    app_module.updater._update_cache["refreshed_monotonic"] = None


def test_about_page_renders_version_and_paths(client):
    _login(client)
    resp = client.get("/admin/about")
    assert resp.status_code == 200
    assert app_module.config.VERSION_DISPLAY.encode() in resp.data
    assert b"AGPL" in resp.data
    assert b"portal.db" in resp.data


def test_about_page_requires_login(client):
    resp = client.get("/admin/about")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


def test_about_page_does_not_check_github_inline(client, monkeypatch):
    """The standing no-slow-I/O-in-a-request-handler rule: rendering the page must
    never make an outbound call, only read the cache the background loop fills."""
    def boom(*a, **k):
        raise AssertionError("the About page made an outbound HTTP call")
    monkeypatch.setattr(app_module.updater.requests, "get", boom)
    _login(client)
    resp = client.get("/admin/about")
    assert resp.status_code == 200
    assert b"Not checked yet" in resp.data


def test_about_page_degrades_gracefully_when_the_check_failed(client):
    app_module.updater._update_cache["result"] = {
        "ok": False, "error": "Could not reach GitHub: timed out", "channel": "stable",
        "current": "1.0.0", "current_display": "1.0.0", "latest": None,
        "latest_url": "", "published_at": None, "prerelease": None,
        "update_available": False, "ahead": False, "checked_at": "2026-08-10T12:00:00+00:00",
    }
    _login(client)
    resp = client.get("/admin/about")
    assert resp.status_code == 200
    assert "Couldn’t check".encode() in resp.data
    assert b"timed out" in resp.data


def test_about_check_now_refreshes_the_cache(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.updater, "refresh_update_cache_if_stale",
                        lambda **k: calls.append(k) or {"ok": True, "update_available": False,
                                                        "ahead": False, "current": "1.0.0",
                                                        "channel": "stable", "latest": "1.0.0"})
    _login(client)
    resp = client.post("/admin/about/check", follow_redirects=True)
    assert b"Up to date" in resp.data
    assert calls == [{"force": True}]


def test_about_settings_saves_channel_and_clears_the_stale_cache(client):
    _fake_update_available()
    _login(client)
    resp = client.post("/admin/about/settings",
                        data={"update_channel": "unstable", "update_check_enabled": "on"},
                        follow_redirects=True)
    assert b"Update preferences saved" in resp.data
    assert db.get_setting("update_channel") == "unstable"
    # Automatic checking is the `update_check` scheduled task's own enabled flag now,
    # not a second setting beside it - /admin/about and /admin/tasks are two views of
    # one row, so they can't drift into disagreeing.
    assert db.get_task_row(app_module.updater.TASK_NAME)["enabled"] == 1
    assert app_module.updater.update_check_enabled() is True
    # The cached "latest" belonged to the old channel.
    assert app_module.updater.get_cached_update_status() is None


def test_about_settings_can_turn_automatic_checking_off(client):
    _login(client)
    client.post("/admin/about/settings", data={"update_channel": "stable"},
                 follow_redirects=True)
    assert db.get_task_row(app_module.updater.TASK_NAME)["enabled"] == 0
    assert app_module.updater.update_check_enabled() is False


def test_turning_checking_off_leaves_the_schedule_alone(client):
    """The About page's checkbox is an on/off switch, not a reschedule - an admin who
    set the check to run daily at 04:00 must not silently get it back on the default
    interval just for unticking and re-ticking the box."""
    _login(client)
    scheduler.save_schedule(app_module.updater.TASK_NAME, enabled=True,
                             schedule_kind="daily", interval_minutes=360, daily_at="04:00")
    client.post("/admin/about/settings", data={"update_channel": "stable"},
                 follow_redirects=True)
    row = db.get_task_row(app_module.updater.TASK_NAME)
    assert (row["enabled"], row["schedule_kind"], row["daily_at"]) == (0, "daily", "04:00")


def test_about_settings_rejects_an_unknown_channel(client):
    _login(client)
    resp = client.post("/admin/about/settings", data={"update_channel": "nightly"},
                        follow_redirects=True)
    assert b"Unknown update channel" in resp.data


def test_update_route_runs_the_update_and_restarts(client, monkeypatch):
    updates, restarts, markers = [], [], []
    monkeypatch.setattr(app_module.updater, "perform_update",
                        lambda **k: updates.append(k) or {"applied": True, "current": "1.0.0",
                                                          "latest": "9.9.9", "backup": "bk1"})
    monkeypatch.setattr(app_module.updater, "write_pending_marker",
                        lambda backup, version: markers.append((backup, version)))
    monkeypatch.setattr(app_module, "_restart_process", lambda: restarts.append("restart"))
    _login(client)

    resp = client.post("/admin/about/update")
    assert resp.status_code == 302
    assert len(updates) == 1
    assert restarts == ["restart"]
    # The marker is written BEFORE the restart, so the next start can confirm it.
    assert markers == [("bk1", "9.9.9")]


def test_update_route_does_not_restart_when_there_was_nothing_to_do(client, monkeypatch):
    restarts = []
    monkeypatch.setattr(app_module.updater, "perform_update",
                        lambda **k: {"applied": False, "reason": "already up to date"})
    monkeypatch.setattr(app_module, "_restart_process", lambda: restarts.append("restart"))
    _login(client)

    resp = client.post("/admin/about/update", follow_redirects=True)
    assert b"Nothing to update" in resp.data
    assert restarts == []


def test_update_route_reports_a_failure_without_restarting(client, monkeypatch):
    restarts = []

    def boom(**k):
        raise app_module.updater.UpdateError("SHA-256 mismatch against the release metadata.")
    monkeypatch.setattr(app_module.updater, "perform_update", boom)
    monkeypatch.setattr(app_module, "_restart_process", lambda: restarts.append("restart"))
    _login(client)

    resp = client.post("/admin/about/update", follow_redirects=True)
    assert b"SHA-256 mismatch" in resp.data
    assert restarts == []


def test_update_route_requires_login(client):
    resp = client.post("/admin/about/update")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


def test_update_route_step_up_2fa_blocks_without_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.updater, "perform_update", lambda **k: calls.append(k))
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    _login(client)
    _enable_totp_directly()

    resp = client.post("/admin/about/update", follow_redirects=True)
    assert b"2FA code" in resp.data
    assert calls == []


def test_update_route_step_up_2fa_allows_with_correct_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.updater, "perform_update",
                        lambda **k: {"applied": True, "current": "1.0.0", "latest": "9.9.9",
                                     "backup": "bk1"})
    monkeypatch.setattr(app_module.updater, "write_pending_marker", lambda *a: None)
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    _login(client)
    secret = _enable_totp_directly()

    resp = client.post("/admin/about/update", data={"totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    assert calls == ["restart"]


def test_update_route_honours_the_env_kill_switch(client, monkeypatch):
    """PORTAL_ENABLE_INAPP_UPDATE=false must block the button even for a fully
    authenticated admin - the whole point is that it isn't flippable from the panel."""
    calls = []
    monkeypatch.setattr(app_module.config, "ENABLE_INAPP_UPDATE", False)
    monkeypatch.setattr(app_module.updater, "perform_update", lambda **k: calls.append(k))
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    _login(client)

    resp = client.post("/admin/about/update", follow_redirects=True)
    assert b"In-app updates are disabled" in resp.data
    assert calls == []


def test_update_route_refuses_on_a_git_checkout(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.config, "IS_GIT_CHECKOUT", True)
    monkeypatch.setattr(app_module.updater, "perform_update", lambda **k: calls.append(k))
    monkeypatch.setattr(app_module, "_restart_process", lambda: calls.append("restart"))
    _login(client)

    resp = client.post("/admin/about/update", follow_redirects=True)
    assert b"git checkout" in resp.data
    assert calls == []


def test_admin_nav_shows_a_badge_only_when_an_update_is_available(client):
    _login(client)
    assert b'href="/admin/about"' in client.get("/admin/services").data

    _fake_update_available()
    data = client.get("/admin/services").data
    about_link = data.split(b'href="/admin/about"')[1][:120]
    assert b"nav-badge" in about_link


def test_admin_update_button_is_disabled_until_a_check_finds_something(client):
    _login(client)
    resp = client.get("/admin/about")
    assert b'id="update-trigger"' in resp.data
    button = resp.data.split(b'id="update-trigger"')[1][:200]
    assert b"disabled" in button


def test_admin_vm_control_route_calls_monitoring_and_flashes_result(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_vm",
                         lambda name, action: calls.append((name, action)) or (True, f"'{name}': {action} command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post("/admin/resources/vm-control", data={"name": "web01", "action": "restart"})

    assert resp.status_code == 302
    assert calls == [("web01", "restart")]
    resp = client.get("/admin/resources")
    assert b"web01" in resp.data and b"command sent" in resp.data


def test_admin_vm_control_route_rejects_unknown_action(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/resources/vm-control", data={"name": "web01", "action": "delete-everything"})
    assert resp.status_code == 302
    resp = client.get("/admin/resources")
    assert b"Unknown VM action" in resp.data


def test_admin_vm_control_step_up_2fa_blocks_without_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_vm",
                         lambda name, action: calls.append((name, action)) or (True, "VM command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    _enable_totp_directly()

    resp = client.post("/admin/resources/vm-control",
                        data={"name": "web01", "action": "restart"}, follow_redirects=True)
    assert b"2FA code" in resp.data
    assert calls == []  # control_vm must never have been called


def test_admin_vm_control_step_up_2fa_allows_with_correct_code(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.monitoring, "control_vm",
                         lambda name, action: calls.append((name, action)) or (True, "VM command sent."))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    secret = _enable_totp_directly()

    resp = client.post("/admin/resources/vm-control",
                        data={"name": "web01", "action": "restart", "totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 302
    assert calls == [("web01", "restart")]


def test_public_section_order_defaults_to_the_declared_order(isolated_db):
    """Derived from PUBLIC_SECTIONS rather than hardcoding the list, so adding a
    section doesn't fail this test for the wrong reason - what's being asserted is
    "the default order is the declared order", not which sections happen to exist."""
    assert app_module._public_section_order() == [k for k, _ in app_module.PUBLIC_SECTIONS]


def test_public_section_order_respects_stored_setting(isolated_db):
    db.set_setting("public_layout_order", "incidents,services")
    order = app_module._public_section_order()
    # Stored order first, then every other valid key appended in its default position -
    # so a section added after the admin last saved an order still appears, at the end,
    # rather than silently disappearing.
    assert order[:2] == ["incidents", "services"]
    assert set(order) == {k for k, _ in app_module.PUBLIC_SECTIONS}


def test_public_section_order_drops_unknown_keys(isolated_db):
    """Also covers the keys of blocks that have since moved to their own pages: an
    admin who saved an order back when "vms" was a main-page section keeps a working
    order rather than a broken one."""
    db.set_setting("public_layout_order", "incidents,not-a-real-section,vms,services")
    order = app_module._public_section_order()
    assert "not-a-real-section" not in order
    assert "vms" not in order
    assert order[:2] == ["incidents", "services"]


def test_admin_settings_general_saves_layout_order(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/general", data={"layout_order": "incidents,services,announcements"})
    assert resp.status_code == 302
    assert db.get_setting("public_layout_order") == "incidents,services,announcements"
    assert app_module._public_section_order()[0] == "incidents"


def test_admin_settings_general_saves_service_defaults(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/monitoring", data={
        "service_default_slow_threshold_ms": "1500",
        "service_default_startup_grace_seconds": "30",
        "service_default_retry_count": "2",
        "service_default_retry_interval_seconds": "10",
        # service_default_auto_incident intentionally omitted (unchecked)
    })
    assert resp.status_code == 302
    defaults = app_module._service_defaults()
    assert defaults == {
        "slow_threshold_ms": "1500", "startup_grace_seconds": "30",
        "retry_count": "2", "retry_interval_seconds": "10", "auto_incident": False,
        "api_health_mode": "off", "run_target": "",
        "show_run_target_public": False, "show_dependencies_public": False,
    }


def test_admin_service_new_form_prefills_from_defaults(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/monitoring", data={"service_default_slow_threshold_ms": "1500"})
    resp = client.get("/admin/services/new")
    assert b'id="slow_threshold_ms"' in resp.data
    assert b'value="1500"' in resp.data


def test_admin_service_new_defaults_do_not_affect_existing_services(client):
    """Pre-fill only, never live-cascading - changing defaults after a service
    already exists must not retroactively change that service's own values."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.list_services()[0]["id"]
    before = db.get_service(sid)["slow_threshold_ms"]
    client.post("/admin/settings/monitoring", data={"service_default_slow_threshold_ms": "9999"})
    assert db.get_service(sid)["slow_threshold_ms"] == before


def test_admin_settings_logo_upload_and_render(client, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "LOGO_UPLOAD_DIR", str(tmp_path / "uploads"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    resp = client.post("/admin/settings/logo", data={
        "logo": (io.BytesIO(b"fake-png-bytes"), "mylogo.png"),
    }, content_type="multipart/form-data")
    assert resp.status_code == 302
    assert db.get_setting("site_logo_filename") == "logo.png"
    assert os.path.exists(os.path.join(str(tmp_path / "uploads"), "logo.png"))

    # Both the public page and an admin page should render the logo <img>/favicon.
    public_html = client.get("/").data.decode()
    assert 'class="brand-logo"' in public_html
    assert "uploads/logo.png" in public_html
    admin_html = client.get("/admin/settings").data.decode()
    assert 'rel="icon"' in admin_html
    assert "uploads/logo.png" in admin_html


def test_admin_settings_logo_rejects_bad_extension(client, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "LOGO_UPLOAD_DIR", str(tmp_path / "uploads"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/logo", data={
        "logo": (io.BytesIO(b"#!/bin/sh\n"), "evil.sh"),
    }, content_type="multipart/form-data")
    assert resp.status_code == 302
    assert db.get_setting("site_logo_filename", "") == ""


def test_admin_settings_logo_remove(client, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "LOGO_UPLOAD_DIR", str(tmp_path / "uploads"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/logo", data={
        "logo": (io.BytesIO(b"fake-png-bytes"), "mylogo.png"),
    }, content_type="multipart/form-data")
    logo_path = os.path.join(str(tmp_path / "uploads"), "logo.png")
    assert os.path.exists(logo_path)

    resp = client.post("/admin/settings/logo/remove")
    assert resp.status_code == 302
    assert db.get_setting("site_logo_filename", "") == ""
    assert not os.path.exists(logo_path)

    public_html = client.get("/").data.decode()
    assert 'class="brand-logo"' not in public_html
    assert '<span class="dot-server">' in public_html


def test_admin_settings_logo_reupload_different_extension_removes_old_file(client, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "LOGO_UPLOAD_DIR", str(tmp_path / "uploads"))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/logo", data={
        "logo": (io.BytesIO(b"fake-png-bytes"), "mylogo.png"),
    }, content_type="multipart/form-data")
    png_path = os.path.join(str(tmp_path / "uploads"), "logo.png")
    assert os.path.exists(png_path)

    client.post("/admin/settings/logo", data={
        "logo": (io.BytesIO(b"<svg></svg>"), "mylogo.svg"),
    }, content_type="multipart/form-data")
    assert not os.path.exists(png_path)
    assert os.path.exists(os.path.join(str(tmp_path / "uploads"), "logo.svg"))
    assert db.get_setting("site_logo_filename") == "logo.svg"


def test_api_incidents_more_returns_html_fragment(client):
    sid = db.list_services()[0]["id"]
    ids = [db.create_incident({"service_id": sid, "title": f"Incident {n}", "status": "resolved"})
           for n in range(3)]

    resp = client.get(f"/api/incidents/more?seen={ids[2]}")
    assert resp.status_code == 200
    assert resp.content_type.startswith("text/html")
    html = resp.data.decode()
    assert "Incident 0" in html
    assert "Incident 1" in html
    assert "Incident 2" not in html  # already shown, must not come back
    # Not a full page - no <html>/<head>, just the item markup.
    assert "<html" not in html


def test_api_incidents_more_empty_past_the_end(client):
    sid = db.list_services()[0]["id"]
    for n in range(2):
        db.create_incident({"service_id": sid, "title": f"Incident {n}", "status": "resolved"})
    all_seen = ",".join(str(i) for i in db_all_incident_ids())
    resp = client.get(f"/api/incidents/more?seen={all_seen}")
    assert resp.status_code == 200
    assert resp.data.decode().strip() == ""


def test_api_incidents_more_never_repeats_a_visible_incident(client):
    """Regression test for the user-reported symptom that made "Load more" look
    completely broken: with nothing hidden, it re-appended the whole visible
    list on every click, indefinitely."""
    sid = db.list_services()[0]["id"]
    for n in range(3):
        db.create_incident({"service_id": sid, "title": f"Visible {n}", "status": "resolved"})

    visible = ",".join(str(i) for i in db_all_incident_ids())
    resp = client.get(f"/api/incidents/more?seen={visible}")
    assert resp.data.decode().strip() == ""


def test_api_incidents_more_fails_closed_without_seen_list(client):
    """A request with no `seen` key at all is never a real "load more" click -
    it's a stale cached copy of an older public_history.js still sending the
    previous release's ?offset= parameter. Answering it with the newest page is
    what made such a client append the same incidents forever, so it must return
    nothing. `?seen=` (key present, empty value) is a different, legitimate case
    now - see test_api_incidents_more_returns_content_for_empty_seen_when_hidden."""
    sid = db.list_services()[0]["id"]
    db.create_incident({"service_id": sid, "title": "Should not leak", "status": "resolved"})

    assert client.get("/api/incidents/more").data.decode().strip() == ""
    assert client.get("/api/incidents/more?offset=0").data.decode().strip() == ""
    assert client.get("/api/incidents/more?offset=10").data.decode().strip() == ""


def test_api_incidents_more_returns_content_for_empty_seen_when_hidden(client):
    """`?seen=` (key present, empty value) is what the real button sends when
    nothing is currently visible on the page - e.g. every incident is hidden by
    public_history_days (see index()'s incidents_hidden and the "elif
    incidents_hidden" branch in sections/incidents.html). Unlike a missing `seen`
    key entirely (the stale-client case above), this must return real content or
    the "all hidden" empty state's load-more button would be permanently dead."""
    sid = db.list_services()[0]["id"]
    old = db.create_incident({"service_id": sid, "title": "Old hidden incident", "status": "resolved"})
    conn = db.get_db()
    conn.execute("UPDATE incidents SET resolved_at='2000-01-01T00:00:00' WHERE id=?", (old,))
    conn.commit()
    conn.close()

    resp = client.get("/api/incidents/more?seen=")
    assert "Old hidden incident" in resp.data.decode()


def test_api_incidents_more_rejects_an_oversized_seen_list(client):
    too_many = ",".join(str(n) for n in range(app_module.SEEN_IDS_LIMIT + 1))
    assert client.get(f"/api/incidents/more?seen={too_many}").data.decode().strip() == ""


@pytest.mark.parametrize("junk", ["%C2%B2", "9" * 23, "-5", "abc", "%D9%A1"])
def test_api_incidents_more_skips_junk_ids_instead_of_500ing(client, junk):
    """Unauthenticated: "²" passed isdigit() and then failed int(), and a 23-digit id
    overflowed SQLite. Junk is skipped exactly like any other non-id, so the real ids
    beside it still paginate correctly."""
    sid = db.list_services()[0]["id"]
    shown = db.create_incident({"service_id": sid, "title": "Already shown", "status": "resolved"})
    db.create_incident({"service_id": sid, "title": "Next one", "status": "resolved"})
    resp = client.get(f"/api/incidents/more?seen={junk},{shown}")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "Next one" in html
    assert "Already shown" not in html
    # Junk alone is the same as an empty seen list: page one, not a failure.
    resp = client.get(f"/api/incidents/more?seen={junk}")
    assert resp.status_code == 200
    assert "Already shown" in resp.data.decode()


def test_api_incidents_more_oversized_list_still_fails_closed_with_junk_in_it(client):
    """SEEN_IDS_LIMIT still counts every parsed entry, clamped ones included."""
    too_many = ",".join(["9" * 23] * (app_module.SEEN_IDS_LIMIT + 1))
    resp = client.get(f"/api/incidents/more?seen={too_many}")
    assert resp.status_code == 200
    assert resp.data.decode().strip() == ""


def test_api_incidents_more_reveals_incidents_hidden_by_history_days(client):
    """Regression test for a real bug (2026-08-10): "load more" used to re-apply
    the same max_age_days filter as the initial view, so an incident older than
    the cutoff was hidden by the initial page AND by "load more" - permanently
    unreachable, defeating the entire point of the history feature. Reported by
    the user testing a 3-day cutoff with 2 old + 1 recent incident: only the
    recent one ever showed, "load more" always came back empty."""
    sid = db.list_services()[0]["id"]
    old = db.create_incident({"service_id": sid, "title": "Old one", "status": "resolved"})
    recent = db.create_incident({"service_id": sid, "title": "Recent one", "status": "resolved"})
    conn = db.get_db()
    conn.execute("UPDATE incidents SET resolved_at='2000-01-01T00:00:00' WHERE id=?", (old,))
    conn.commit()
    conn.close()
    db.set_setting("public_history_days", "30")

    index_html = client.get("/").data.decode()
    assert "Recent one" in index_html
    assert "Old one" not in index_html  # correctly hidden from the initial view

    resp = client.get(f"/api/incidents/more?seen={recent}")
    assert "Old one" in resp.data.decode()  # but reachable via "load more"


def test_index_shows_load_more_when_all_incidents_hidden_by_history_days(client):
    """Regression test: when EVERY incident is older than public_history_days,
    the initial filtered list is empty, but incidents still exist - the page
    must not claim "No incidents recorded. All clear." (that's only true when
    nothing exists at all), and the load-more button must still render so the
    hidden incidents are reachable, exactly as when only some are hidden."""
    sid = db.list_services()[0]["id"]
    old = db.create_incident({"service_id": sid, "title": "Old one", "status": "resolved"})
    conn = db.get_db()
    conn.execute("UPDATE incidents SET resolved_at='2000-01-01T00:00:00' WHERE id=?", (old,))
    conn.commit()
    conn.close()
    db.set_setting("public_history_days", "3")

    index_html = client.get("/").data.decode()
    assert "No incidents recorded. All clear." not in index_html
    assert 'id="incidents-load-more"' in index_html

    resp = client.get("/api/incidents/more?seen=")
    assert "Old one" in resp.data.decode()


def test_index_shows_all_clear_when_no_incidents_exist_at_all(client):
    db.set_setting("public_history_days", "3")
    index_html = client.get("/").data.decode()
    assert "No incidents recorded. All clear." in index_html
    assert 'id="incidents-load-more"' not in index_html


def test_api_maintenance_history_returns_ended_windows_only(client):
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Past window", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })
    db.process_maintenance_windows()

    resp = client.get("/api/maintenance/history?offset=0")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "Past window" in html
    assert "Ended" in html


def test_api_maintenance_history_ignores_history_days_setting(client):
    """Same fix as api_incidents_more() above: maintenance history must not be
    filtered by public_history_days either, or an old ended window would become
    permanently unreachable through "Show maintenance history"."""
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Long ago", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })
    db.process_maintenance_windows()
    db.set_setting("public_history_days", "1")

    resp = client.get("/api/maintenance/history?offset=0")
    assert "Long ago" in resp.data.decode()


@pytest.mark.parametrize("offset", ["%C2%B2", "9" * 23, "-5", "abc", ""])
def test_api_maintenance_history_never_500s_on_a_hostile_offset(client, offset):
    """Unauthenticated: "²" passed isdigit() and a 23-digit offset overflowed SQLite,
    both as 500s with a traceback in the log. Anything unparseable is page one."""
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Past window", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })
    db.process_maintenance_windows()
    resp = client.get(f"/api/maintenance/history?offset={offset}")
    assert resp.status_code == 200
    if offset == "9" * 23:
        assert "Past window" not in resp.data.decode()  # clamped past the end, not wrapped
    else:
        assert "Past window" in resp.data.decode()


@pytest.mark.parametrize("key", ["public_history_days", "highload_cpu_percent",
                                  "kiosk_rotation_seconds", "lowdisk_percent_threshold",
                                  "media_calendar_days", "status_history_retention_days",
                                  "admin_session_timeout_hours", "jellyfin_auth_integration_id",
                                  "seerr_integration_id", "tls_expiry_alert_days"])
def test_a_non_ascii_digit_setting_never_breaks_a_page(client, key):
    """A value like "²" stored before the write side was fixed (or edited in by hand)
    must read as unset, not raise on every page that reads it."""
    db.set_setting(key, "²")
    assert client.get("/").status_code == 200
    # Every reader answers exactly as it would for an unset value.
    assert app_module._public_history_days() is None
    assert app_module._history_retention_days() == app_module.DEFAULT_HISTORY_RETENTION_DAYS
    assert health_module._lowdisk_threshold() is None
    assert health_module._tls_alert_days() == health_module.DEFAULT_TLS_ALERT_DAYS
    assert app_module._kiosk_rotation_seconds() == app_module.KIOSK_DEFAULT_ROTATION_SECONDS
    assert app_module._session_timeout_seconds() == app_module.DEFAULT_SESSION_TIMEOUT_HOURS * 3600
    assert app_module.integrations.high_load_thresholds()["cpu_percent"] == 90
    assert app_module.integrations.calendar_days() == app_module.integrations.DEFAULT_CALENDAR_DAYS
    assert app_module.jellyfin_auth.auth_integration() is None
    assert app_module.integrations.seerr_integration() is None


def test_settings_save_refuses_non_ascii_digits(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/general", data={
        "public_history_days": "²", "kiosk_rotation_seconds": "30"})
    client.post("/admin/settings/monitoring", data={
        "lowdisk_percent_threshold": "١٢",
        "highload_cpu_percent": "²", "status_history_retention_days": "²"})
    client.post("/admin/settings/security", data={"admin_session_timeout_hours": "9" * 30})
    assert db.get_setting("public_history_days") == ""
    assert db.get_setting("lowdisk_percent_threshold") == ""
    assert db.get_setting("highload_cpu_percent") == "90"
    assert db.get_setting("status_history_retention_days") == str(app_module.DEFAULT_HISTORY_RETENTION_DAYS)
    assert db.get_setting("admin_session_timeout_hours") == str(db.MAX_SQLITE_INT)
    assert db.get_setting("kiosk_rotation_seconds") == "30"
    assert client.get("/").status_code == 200


def test_public_index_never_shows_ended_maintenance_by_default(client):
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Past window", "starts_at": "2000-01-01T00:00", "ends_at": "2000-01-02T00:00",
    })
    db.process_maintenance_windows()

    html = client.get("/").data.decode()
    assert "Past window" not in html
    assert "Maintenance history" in html


def test_admin_settings_general_saves_public_history_days(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/general", data={"public_history_days": "45"})
    assert resp.status_code == 302
    assert db.get_setting("public_history_days") == "45"
    assert app_module._public_history_days() == 45


def test_admin_settings_saves_the_public_address_normalised(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/general", data={"public_url": " status.example.com/ "})
    assert db.get_setting("public_url") == "https://status.example.com"
    assert db.public_url() == "https://status.example.com"
    assert 'value="https://status.example.com"' in client.get("/admin/settings").data.decode()


def test_an_invalid_public_address_is_refused_but_the_rest_of_the_form_saves(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.set_setting("public_url", "https://old.example")
    resp = client.post("/admin/settings/general", data={
        "public_url": "javascript:alert(1)", "site_name": "Renamed"}, follow_redirects=True)
    assert b"public address" in resp.data
    assert db.get_setting("public_url") == "https://old.example"
    assert db.get_setting("site_name") == "Renamed"


def test_public_url_never_raises_and_rejects_a_bad_stored_value(monkeypatch):
    monkeypatch.setattr(db, "get_setting", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    assert db.public_url() == ""


@pytest.mark.parametrize("raw,expected", [
    ("", ""), ("status.example.com", "https://status.example.com"),
    ("http://host:8080/portal/", "http://host:8080/portal"),
    ("https://x.example/?q=1#frag", "https://x.example"),
    ("javascript:alert(1)", None), ("ftp://x.example", None), ("https://", None),
    ("https://a b.example", None), ("https://x.example:99999", None),
])
def test_normalize_public_url(raw, expected):
    assert db.normalize_public_url(raw) == expected


def test_public_history_days_blank_means_unlimited(client):
    assert app_module._public_history_days() is None


def test_notifications_test_button_sends_via_shared_dispatch(client, monkeypatch):
    monkeypatch.setattr(app_module.config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    calls = []
    monkeypatch.setattr(notifications, "notify", lambda title, msg, **kw: calls.append((title, msg)))
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/notifications/test", follow_redirects=True)
    assert resp.status_code == 200
    assert b"Test notification sent" in resp.data
    assert len(calls) == 1
    assert calls[0][0] == "Test notification"


def test_notifications_page_lists_every_channel_and_its_state(client, monkeypatch):
    monkeypatch.setattr(app_module.config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    monkeypatch.setattr(app_module.config, "NTFY_URL", "")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/notifications")
    assert resp.status_code == 200
    assert b"PORTAL_DISCORD_WEBHOOK_URL" in resp.data
    assert b"PORTAL_NTFY_URL" in resp.data
    assert b"configured" in resp.data


def test_admin_settings_backup_db_returns_zip_with_consistent_snapshot(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/backup-db")
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    assert "attachment" in resp.headers.get("Content-Disposition", "")
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        assert zf.namelist() == ["portal.db"]
        # A real, openable SQLite file, not just arbitrary bytes under that name -
        # confirms Connection.backup() actually produced a valid database.
        extracted = zf.read("portal.db")
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        f.write(extracted)
        f.flush()
        conn = sqlite3.connect(f.name)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
    assert "services" in tables
    assert "settings" in tables


def test_admin_settings_backup_db_is_post_only_and_needs_a_code_when_2fa_is_on(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    assert client.get("/admin/settings/backup-db").status_code == 405
    secret = _enable_totp_directly()

    resp = client.post("/admin/settings/backup-db", follow_redirects=True)
    assert resp.mimetype != "application/zip"
    assert b"Enter your 2FA code to download a backup" in resp.data
    resp = client.post("/admin/settings/backup-db", data={"totp_code": "000000"})
    assert resp.status_code == 302

    resp = client.post("/admin/settings/backup-db", data={"totp_code": pyotp.TOTP(secret).now()})
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"


def test_about_page_backup_button_is_a_form_with_a_code_field_under_2fa(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    html = client.get("/admin/about").data.decode()
    assert 'action="/admin/settings/backup-db"' in html
    assert 'id="backup-totp"' not in html
    _enable_totp_directly()
    assert 'id="backup-totp"' in client.get("/admin/about").data.decode()


def test_notifications_test_button_is_disabled_with_no_channels(client, monkeypatch):
    """Replaces an older test that asserted the route refused to send. It doesn't need
    to: notify() with nothing configured is a no-op, and the button is disabled in the
    template, so the refusal was a third place to keep in step for no benefit."""
    monkeypatch.setattr(app_module.config, "DISCORD_WEBHOOK_URL", "")
    monkeypatch.setattr(app_module.config, "NTFY_URL", "")
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get("/admin/notifications")
    assert b"Set up a channel above first" in resp.data


def test_admin_settings_backup_db_zip_contains_openable_database(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.post("/admin/settings/backup-db")
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    assert "attachment" in resp.headers.get("Content-Disposition", "")
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        assert zf.namelist() == ["portal.db"]
        # A real, openable SQLite file, not just arbitrary bytes under that name -
        # confirms Connection.backup() actually produced a valid database.
        extracted = zf.read("portal.db")
    with tempfile.NamedTemporaryFile(suffix=".db") as f:
        f.write(extracted)
        f.flush()
        conn = sqlite3.connect(f.name)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
    assert "services" in tables
    assert "settings" in tables


def test_public_page_renders_sections_in_configured_order(client):
    """End-to-end: the stored order must actually change relative position in the
    rendered HTML, not just the value _public_section_order() returns."""
    db.set_setting("public_layout_order", "info,services,incidents,vms,resources,jellyfin_activity,announcements")

    resp = client.get("/")
    html = resp.data.decode()
    # "Practical info" and "Services" both always render regardless of data present -
    # "info" was moved ahead of "services" in the order above (default order has it
    # the other way around).
    assert html.index("Practical info") < html.index(">Services<")


def test_public_page_footer_links_to_github_repo(client):
    resp = client.get("/")
    html = resp.data.decode()
    assert updater.REPO_URL in html
    assert "Check it out on GitHub" in html
    # Sits next to the RSS feed link at the bottom of the page, not somewhere else.
    assert html.index("RSS feed") < html.index(updater.REPO_URL)


def test_public_page_shows_active_maintenance_window(client):
    sid = db.list_services()[0]["id"]
    db.create_maintenance_window({
        "service_id": sid, "title": "Upgrade", "starts_at": "2000-01-01T00:00", "ends_at": "2099-01-01T00:00",
    })
    db.process_maintenance_windows()

    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Upgrade" in resp.data
    assert b"Scheduled maintenance" in resp.data
    # Raw UTC stays as a data attribute (JS fallback / no-JS clients) - the browser
    # converts it to local time client-side, the server can't know the visitor's zone.
    assert b'class="local-time" data-utc="2000-01-01T00:00"' in resp.data


def test_public_page_incident_and_announcement_times_carry_utc_data_attribute(client):
    db.create_announcement({"title": "Heads up", "message": "test"})
    db.create_incident({"title": "Test outage", "status": "resolved"})

    resp = client.get("/")
    assert b'class="local-time" data-utc="' in resp.data
    assert b' UTC</span>' in resp.data  # no-JS fallback text still reads as UTC


def test_public_page_service_last_checked_carries_utc_data_attribute(isolated_db, client):
    service = db.list_services()[0]
    db.update_service(service["id"], {**service, "auto_check": 1, "check_url": "http://x"})
    db.update_service_status_from_check(service["id"], "operational", 42)

    resp = client.get("/")
    assert b'class="local-time-short" data-utc="' in resp.data
    assert b"42 ms" in resp.data


def test_service_without_url_hides_open_button(client):
    db.create_service({"name": "NoLinkService", "url": ""})
    resp = client.get("/")
    assert b"NoLinkService" in resp.data
    # crude but sufficient: no service card should render an Open link with an empty href
    assert b'href="" target="_blank" rel="noopener">Open' not in resp.data


def test_public_page_shows_jellyfin_tasks_when_enabled(client):
    """Jellyfin activity is a section of the Server tab; the main page doesn't carry it."""
    import integrations as integrations_module
    db.set_setting("show_public_jellyfin_tasks", "1")
    integrations_module._jellyfin_activity_cache["running_tasks"] = ["Trickplay Image Extraction"]

    page = client.get("/server")
    assert b'id="activity"' in page.data
    assert b"Trickplay Image Extraction" in page.data

    main = client.get("/")
    assert b'href="/server"' in main.data
    assert b"Trickplay Image Extraction" not in main.data


def test_public_page_hides_jellyfin_tasks_when_disabled(client):
    import integrations as integrations_module
    # show_public_jellyfin_tasks left unset (default off)
    integrations_module._jellyfin_activity_cache["running_tasks"] = ["Trickplay Image Extraction"]

    resp = client.get("/")
    assert b"Trickplay Image Extraction" not in resp.data


def test_the_activity_page_says_so_when_nothing_is_running(client):
    """The section used to disappear entirely when idle. As a page it stays reachable
    and says nothing is running - a link that 404s half the time would be worse."""
    db.set_setting("show_public_jellyfin_tasks", "1")
    # _jellyfin_activity_cache["running_tasks"] is [] by default (reset per-test)
    page = client.get("/server")
    assert page.status_code == 200
    # The section has to *say* it's idle - rendering nothing reads as broken.
    assert b"idling at the moment" in page.data


# ---------------------------------------------------------------------------
# The public page split: what stays, what moved, and who can reach it
# ---------------------------------------------------------------------------
def test_the_main_page_keeps_the_is_it_working_content(client, isolated_db):
    """Status, services and incidents are what almost every visitor came for, so they
    stay put rather than moving behind a link."""
    db.create_service({"name": "Jellyfin", "url": "http://x", "description": "media",
                        "status": "operational"})
    body = client.get("/").data
    assert b"Jellyfin" in body
    assert b"service(s) tracked" in body


@pytest.mark.parametrize("path", ["/server", "/resources", "/vms", "/activity", "/media"])
def test_a_switched_off_page_is_not_reachable_by_url(client, isolated_db, path):
    """The important half of the split. Moving a block to its own route must not become
    a way around the setting that hides it - so a page whose content is switched off
    404s rather than rendering empty, which would confirm the feature is merely
    hidden."""
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("path", ["/server", "/media"])
def test_a_switched_off_page_is_not_linked(client, isolated_db, path):
    """And it isn't advertised either: the nav is built from the same context builders
    the pages use, so a link can never point at something that would 404."""
    assert path.encode() not in client.get("/").data


def test_switching_a_section_on_makes_its_page_reachable_and_linked(client, isolated_db):
    db.set_setting("show_public_cpu", "1")
    assert client.get("/server").status_code == 200
    assert b'href="/server"' in client.get("/").data


def test_the_old_server_addresses_redirect_to_their_section(client, isolated_db):
    """/resources, /vms and /activity became sections of /server; bookmarks keep working,
    and only for a section that is switched on."""
    db.set_setting("show_public_cpu", "1")
    db.set_setting("show_public_vms", "1")
    db.set_setting("show_public_jellyfin_tasks", "1")
    for old, anchor in (("/resources", "resources"), ("/vms", "vms"), ("/activity", "activity")):
        resp = client.get(old)
        assert resp.status_code in (301, 302), old
        assert resp.headers["Location"].endswith("/server#" + anchor), old
    db.set_setting("show_public_vms", "0")
    assert client.get("/vms").status_code == 404


def test_each_server_section_follows_its_own_visibility_rule(client, isolated_db):
    """The Server tab exists for any one of its sections, but shows only those switched on."""
    db.set_setting("show_public_jellyfin_tasks", "1")
    body = client.get("/server").data
    assert b'id="activity"' in body
    assert b'id="resources"' not in body and b'id="vms"' not in body
    db.set_setting("show_public_cpu", "1")
    body = client.get("/server").data
    assert b'id="resources"' in body and b'id="activity"' in body


def test_the_nav_has_one_tab_for_the_whole_server(client, isolated_db):
    db.set_setting("show_public_cpu", "1")
    db.set_setting("show_public_vms", "1")
    db.set_setting("show_public_jellyfin_tasks", "1")
    body = client.get("/").data
    assert body.count(b'href="/server"') == 1
    for old in (b'href="/resources"', b'href="/vms"', b'href="/activity"'):
        assert old not in body
    assert b"summary-card" not in body  # the "More" block is gone


def test_the_info_page_disappears_when_emptied(client, isolated_db):
    """It ships with placeholder text, so it's there from the start - but an admin who
    clears it shouldn't be left with an empty page linked from the nav."""
    assert client.get("/info").status_code == 200
    db.set_info_page("How to connect over Tailscale")
    assert b"How to connect over Tailscale" in client.get("/info").data
    db.set_info_page("   ")
    assert client.get("/info").status_code == 404
    assert b"/info" not in client.get("/").data


def _sign_in_with_search(client):
    db.create_integration({"name": "Jellyfin", "kind": "jellyfin", "base_url": "http://x",
                            "api_key": "k", "enabled": 1})
    db.set_setting("jellyfin_auth_enabled", "1")
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    with client.session_transaction() as sess:
        sess["portal_user"] = {"id": "u1", "name": "adam", "jellyfin_admin": False,
                               "authenticated_at": 0}


def test_search_lives_in_the_media_tab_not_a_tab_of_its_own(client, isolated_db):
    """Four tabs: a signed-in visitor gets Media (with the search box at its head) and
    no separate Search tab, on every page; an anonymous visitor gets neither."""
    db.set_setting("show_public_cpu", "1")
    assert b'href="/media"' not in client.get("/").data
    _sign_in_with_search(client)
    for path in ("/", "/server", "/info"):
        body = client.get(path).data
        assert b'href="/media"' in body, path
        assert b">Search</a>" not in body, path
    page = client.get("/media")
    assert page.status_code == 200
    assert b'class="search-form"' in page.data and b'action="/search"' in page.data


def test_the_media_search_box_does_not_steal_focus(client, isolated_db):
    _sign_in_with_search(client)
    assert b"autofocus" not in client.get("/media").data
    assert b"autofocus" in client.get("/search").data


def test_an_anonymous_visitor_cannot_reach_the_search_only_media_page(client, isolated_db):
    _sign_in_with_search(client)
    with client.session_transaction() as sess:
        sess.pop("portal_user")
    assert client.get("/media").status_code == 404


def test_every_public_page_shares_one_shell(client, isolated_db):
    """The tab bar and footer come from public_base.html on every public page - the
    login page, the report form, the 404 - not only on the status page and sub-pages."""
    db.set_setting("show_public_cpu", "1")
    for path in ("/", "/server", "/report", "/login", "/no-such-page"):
        body = client.get(path).data
        assert b'class="page-nav"' in body, path
        assert b'href="/server"' in body, path  # nav_links from the context processor
        assert b'class="foot"' in body, path
        assert b'class="brand__link"' in body, path


def test_the_media_tab_is_active_on_search_pages(client, isolated_db):
    _sign_in_with_search(client)
    body = client.get("/search").data.decode()
    assert '<a href="/media" class="active">' in body


def test_pages_with_forms_do_not_auto_reload_but_status_does(client, isolated_db):
    """A reload would wipe a half-written report, so form and error pages opt out
    (refresh interval 0, no countdown); the status page keeps its refresh."""
    for path in ("/report", "/login", "/no-such-page"):
        body = client.get(path).data.decode()
        assert 'data-refresh-seconds="0"' in body, path
        assert "refresh-status" not in body, path
    body = client.get("/").data.decode()
    assert 'data-refresh-seconds="0"' not in body
    assert 'data-refresh-seconds="' in body
    assert 'id="refresh-status"' in body
    assert "refresh-countdown" not in body


def test_public_pages_refresh_in_place_instead_of_reloading(client, isolated_db):
    """The public shell loads the script that swaps a fragment in, not the one that
    calls window.location.reload()."""
    body = client.get("/").data.decode()
    assert "js/public_refresh.js" in body
    assert "js/main.js" not in body
    assert 'id="live-region" data-fragment-url="/?fragment=1"' in body
    source = open(os.path.join(os.path.dirname(app_module.__file__), "static/js/public_refresh.js")).read()
    assert "location.reload" not in source


def test_the_fragment_is_only_the_live_region(client, isolated_db):
    db.set_setting("show_public_cpu", "1")
    full = client.get("/server").data.decode()
    fragment = client.get("/server?fragment=1").data.decode()
    assert "<html" in full and 'class="page-nav"' in full
    assert "<html" not in fragment and 'class="page-nav"' not in fragment
    assert 'class="foot"' not in fragment
    assert "server-section" in fragment


def test_the_fragment_answers_304_when_nothing_changed(client, isolated_db):
    first = client.get("/?fragment=1")
    etag = first.headers["ETag"]
    assert first.headers["Cache-Control"] == "public, max-age=15"
    again = client.get("/?fragment=1", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.data == b""


def test_the_fragment_etag_does_not_depend_on_gzip(client, isolated_db):
    """gzip's header carries a timestamp: a tag taken over the compressed bytes would
    change every second and no poll would ever get a 304."""
    plain = client.get("/?fragment=1").headers["ETag"]
    gzipped = client.get("/?fragment=1", headers={"Accept-Encoding": "gzip"})
    assert gzipped.headers["ETag"] == plain


def test_the_fragment_etag_changes_with_the_content(client, isolated_db):
    before = client.get("/?fragment=1").headers["ETag"]
    db.set_setting("site_name", "Other")  # outside the live region: the tag must not move
    assert client.get("/?fragment=1").headers["ETag"] == before
    db.set_setting(health_module.LAST_HEALTH_CYCLE_SETTING, "2000-01-01T00:00:00+00:00")
    assert client.get("/?fragment=1").headers["ETag"] != before  # the stale banner appears


def test_stale_banner_when_the_last_cycle_is_over_three_intervals_old(client, isolated_db, monkeypatch):
    monkeypatch.setattr(app_module.config, "CHECK_INTERVAL_SECONDS", 120)
    now = datetime.now(timezone.utc)

    def banner(age_seconds):
        db.set_setting(health_module.LAST_HEALTH_CYCLE_SETTING,
                       (now - timedelta(seconds=age_seconds)).isoformat())
        return [b"stale-banner" in client.get(p).data for p in ("/", "/?fragment=1")]

    assert banner(3 * 120 - 30) == [False, False]
    assert banner(3 * 120 + 60) == [True, True]
    assert b"for 7 minutes" in client.get("/").data


def test_no_stale_banner_before_the_first_cycle_has_finished(client, isolated_db):
    assert b"stale-banner" not in client.get("/").data


def test_every_sub_page_carries_the_shared_nav(client, isolated_db):
    db.set_setting("show_public_cpu", "1")
    body = client.get("/server").data
    assert b'class="page-nav"' in body
    assert b">Status<" in body


# ---------------------------------------------------------------------------
# Admin session lifetime
# ---------------------------------------------------------------------------
def test_login_marks_the_session_permanent_with_a_last_seen_stamp(client):
    """A permanent session is what gives the cookie an explicit Max-Age. Without it
    Flask emits a browser-session cookie, which dies on browser close (desktop) but
    survives indefinitely on a device whose browser is never closed (phone) - the
    "inconsistent across devices" behavior this replaced."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    with client.session_transaction() as sess:
        assert sess["logged_in"] is True
        assert sess.permanent is True
        assert sess["last_seen"] > 0


def test_session_expires_after_the_configured_idle_timeout(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.set_setting("admin_session_timeout_hours", "1")
    with client.session_transaction() as sess:
        sess["last_seen"] = time.time() - 3601  # one second past the hour

    resp = client.get("/admin/services")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]
    with client.session_transaction() as sess:
        assert "logged_in" not in sess


def test_session_survives_activity_inside_the_idle_timeout(client):
    """The window slides: any request inside it re-stamps last_seen, so an admin who
    keeps using the panel is never signed out mid-session."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.set_setting("admin_session_timeout_hours", "1")
    with client.session_transaction() as sess:
        sess["last_seen"] = time.time() - 3500  # inside the hour

    assert client.get("/admin/services").status_code == 200
    with client.session_transaction() as sess:
        assert sess["logged_in"] is True
        # Re-stamped to roughly now, not left at the old value.
        assert time.time() - sess["last_seen"] < 5


def test_zero_timeout_disables_idle_expiry(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.set_setting("admin_session_timeout_hours", "0")
    with client.session_transaction() as sess:
        sess["last_seen"] = time.time() - 400 * 24 * 3600  # over a year idle

    assert client.get("/admin/services").status_code == 200


def test_expired_session_on_a_post_redirects_to_login_rather_than_failing_csrf(isolated_db, monkeypatch):
    """The timeout hook is registered before _check_csrf specifically so this case
    reads as "your session expired" instead of a bare 400 - the CSRF token lives in
    the very session being cleared."""
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    app_module._login_throttle.reset()
    with app_module.app.test_client() as c:
        token = _extract_csrf_token(c.get("/admin/login").data)
        c.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234",
                                      "csrf_token": token})
        db.set_setting("admin_session_timeout_hours", "1")
        with c.session_transaction() as sess:
            sess["last_seen"] = time.time() - 7200

        resp = c.post("/admin/settings/general", data={"site_name": "Nope", "csrf_token": token})
        assert resp.status_code == 302
        assert "/admin/login" in resp.headers["Location"]


def test_session_timeout_setting_round_trips_and_falls_back_when_invalid(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/security", data={"admin_session_timeout_hours": "6"})
    assert db.get_setting("admin_session_timeout_hours") == "6"
    assert app_module._session_timeout_seconds() == 6 * 3600

    client.post("/admin/settings/security", data={"admin_session_timeout_hours": "not-a-number"})
    assert db.get_setting("admin_session_timeout_hours") == str(app_module.DEFAULT_SESSION_TIMEOUT_HOURS)


def test_session_timeout_is_clamped_to_the_cookie_lifetime(isolated_db):
    """A timeout longer than the cookie's own Max-Age is a promise the server can't
    keep - the cookie would be gone before the idle clock ever ran out."""
    db.set_setting("admin_session_timeout_hours", "100000")
    assert app_module._session_timeout_seconds() == app_module.MAX_SESSION_TIMEOUT_HOURS * 3600


def test_public_page_is_unaffected_by_an_expired_admin_session(client):
    """An expired session on a public page is just cleared - no redirect, the page
    renders exactly as it does for any signed-out visitor."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.set_setting("admin_session_timeout_hours", "1")
    with client.session_transaction() as sess:
        sess["last_seen"] = time.time() - 7200

    assert client.get("/").status_code == 200
    with client.session_transaction() as sess:
        assert "logged_in" not in sess


def test_secret_key_persists_across_reimport(tmp_path, monkeypatch):
    """The whole point: a restart must not invalidate every session cookie. This is
    what "a refresh randomly logs me out" was - config.SECRET_KEY used to be a fresh
    os.urandom() per process whenever PORTAL_SECRET_KEY wasn't set."""
    import config as config_module

    monkeypatch.delenv("PORTAL_SECRET_KEY", raising=False)
    monkeypatch.setattr(config_module, "SECRET_KEY_FILE", str(tmp_path / "secret_key"))
    first = config_module._load_or_create_secret_key()
    second = config_module._load_or_create_secret_key()
    assert first == second and len(first) >= 32
    # And it's not left world-readable.
    assert oct(os.stat(tmp_path / "secret_key").st_mode)[-3:] == "600"

    monkeypatch.setenv("PORTAL_SECRET_KEY", "explicit-key-wins")
    assert config_module._load_or_create_secret_key() == "explicit-key-wins"


def test_secret_key_degrades_to_a_process_key_when_it_cannot_be_written(tmp_path, monkeypatch):
    """A read-only filesystem must not crash the app on import - it just goes back to
    the old per-process behavior."""
    import config as config_module
    monkeypatch.delenv("PORTAL_SECRET_KEY", raising=False)
    unwritable = tmp_path / "nope" / "secret_key"
    monkeypatch.setattr(config_module, "SECRET_KEY_FILE", str(unwritable))
    monkeypatch.setattr(config_module.os, "makedirs", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    key = config_module._load_or_create_secret_key()
    assert len(key) >= 32


# ---------------------------------------------------------------------------
# Uptime caching / history retention
# ---------------------------------------------------------------------------
def test_uptime_percentages_are_cached_between_calls(isolated_db, monkeypatch):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    db.record_status_history(sid, "operational", 10)
    assert app_module._cached_uptime_percentages() == {sid: 100.0}

    calls = []
    monkeypatch.setattr(db, "get_uptime_percentages", lambda *a, **k: calls.append(1) or {})
    app_module._cached_uptime_percentages()
    assert calls == [], "a second call inside the TTL should not re-query"


def test_uptime_cache_expires_after_its_ttl(isolated_db, monkeypatch):
    sid = db.create_service({"name": "S", "url": "", "check_url": "", "description": ""})
    db.record_status_history(sid, "operational", 10)
    app_module._cached_uptime_percentages()
    monkeypatch.setitem(app_module._uptime_cache, "fetched_at",
                        time.monotonic() - app_module.UPTIME_CACHE_TTL_SECONDS - 1)
    db.record_status_history(sid, "down", None)
    assert app_module._cached_uptime_percentages() == {sid: 50.0}


def test_history_prune_task_reports_what_it_removed(isolated_db, monkeypatch):
    monkeypatch.setattr(db, "prune_status_history", lambda days: 12)
    message = app_module._prune_status_history_task()
    assert "12" in message and str(app_module.DEFAULT_HISTORY_RETENTION_DAYS) in message


def test_history_prune_task_also_trims_the_daily_aggregates(isolated_db, monkeypatch):
    monkeypatch.setattr(db, "prune_status_history", lambda days: 0)
    calls = []
    monkeypatch.setattr(db, "prune_status_daily", lambda *a: calls.append(a) or 3)
    message = app_module._prune_status_history_task()
    assert calls == [()]
    assert "3 daily summary" in message


def test_history_prune_task_is_a_success_when_there_is_nothing_to_remove(isolated_db, monkeypatch):
    """Not a TaskSkipped: "nothing was old enough to delete" is the job working, not
    the job being unconfigured, and the two read very differently in the task list."""
    monkeypatch.setattr(db, "prune_status_history", lambda days: 0)
    message = app_module._prune_status_history_task()
    assert "Nothing to remove" in message


def test_history_prune_is_registered_as_a_daily_task(isolated_db):
    """It used to be a "have 24 hours passed?" check on a module-level float inside the
    health-check loop, which meant a portal restarted twice a day never pruned at all."""
    task = scheduler.get_task("prune_status_history")
    assert task is not None
    assert task.defaults["schedule_kind"] == "daily"


def test_history_retention_setting_is_honoured(isolated_db, monkeypatch):
    db.set_setting("status_history_retention_days", "7")
    assert app_module._history_retention_days() == 7
    db.set_setting("status_history_retention_days", "0")
    assert app_module._history_retention_days() == app_module.DEFAULT_HISTORY_RETENTION_DAYS


# ---------------------------------------------------------------------------
# Clear cached data (admin -> System)
# ---------------------------------------------------------------------------
def test_clear_caches_empties_every_in_memory_cache(client):
    import integrations as integrations_module
    import monitoring as monitoring_module

    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})

    app_module._uptime_cache["value"] = {1: 99.0}
    app_module._uptime_cache["fetched_at"] = time.monotonic()
    health_module._integration_status_cache[1] = {
        "status": {"reachable": True, "version": "1", "issues": [], "error": None},
        "checked_at": db.now_iso()}
    integrations_module._jellyfin_activity_cache["running_tasks"] = ["Scan"]
    monitoring_module._volume_label_cache["/dev/sda1"] = "Media"
    monitoring_module._CPU_CACHE["per_core"] = [1.0]
    monitoring_module._CPU_CACHE["updated_at"] = time.time()
    updater._update_cache["result"] = {"anything": True}

    resp = client.post("/admin/system/clear-caches")
    assert resp.status_code == 302

    assert app_module._uptime_cache["value"] == {}
    assert health_module._integration_status_cache == {}
    assert integrations_module._jellyfin_activity_cache["running_tasks"] == []
    assert monitoring_module._volume_label_cache == {}
    assert monitoring_module._CPU_CACHE["updated_at"] is None
    assert updater._update_cache["result"] is None


def test_clear_caches_bumps_the_static_asset_cache_buster(client):
    """The browser-side half: an mtime-only ?v= can't invalidate a file whose
    timestamp didn't change (a rollback, a restored file), which is exactly the
    "I shipped a fix and they still see the old page" case this button is for."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    with app_module.app.test_request_context():
        before = app_module.asset_url("js/main.js")
    client.post("/admin/system/clear-caches")
    with app_module.app.test_request_context():
        after = app_module.asset_url("js/main.js")
    assert before != after
    assert db.get_setting("asset_cache_salt")


def test_asset_cache_salt_survives_a_restart(client):
    """Stored in settings, not just memory - a restart that forgot it would hand
    every browser back the URL it already has cached, silently undoing the bump."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/system/clear-caches")
    with app_module.app.test_request_context():
        after_clear = app_module.asset_url("js/main.js")
    app_module._asset_salt["value"] = None  # stands in for a fresh process
    with app_module.app.test_request_context():
        assert app_module.asset_url("js/main.js") == after_clear


def test_clear_caches_requires_login(client):
    resp = client.post("/admin/system/clear-caches")
    assert resp.status_code == 302
    assert "/admin/login" in resp.headers["Location"]


def test_system_page_lists_caches_and_integration_reachability(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sid = db.create_service({"name": "Media", "url": "", "check_url": "", "description": ""})
    iid = db.create_integration({"name": "Jellyfin", "kind": "jellyfin", "base_url": "http://x",
                                  "api_key": "k", "enabled": 1, "service_id": sid,
                                  "show_on_public": 1, "auto_incident": 0})
    health_module._integration_status_cache[iid] = {
        "status": {"reachable": False, "version": None, "issues": [], "error": "boom"},
        "checked_at": db.now_iso()}

    body = client.get("/admin/system").data.decode()
    assert "Cached data" in body
    assert "Uptime percentages" in body
    assert "Jellyfin" in body and "not reachable" in body


def test_fonts_are_self_hosted_and_csp_allows_no_font_host(client):
    resp = client.get("/login")
    html = resp.data.decode()
    csp = resp.headers["Content-Security-Policy"]
    assert "googleapis" not in html and "gstatic" not in html
    assert "googleapis" not in csp and "gstatic" not in csp
    assert "font-src 'self'" in csp
    css = open(os.path.join(app_module.app.root_path, "static", "css", "style.css")).read()
    files = re.findall(r'url\("\.\./fonts/([^"]+\.woff2)"\)', css)
    assert len(files) == 8
    for name in files:
        assert os.path.isfile(os.path.join(app_module.app.root_path, "static", "fonts", name))
        assert client.get(f"/static/fonts/{name}").status_code == 200


def test_browser_cache_page_is_gone_but_server_side_clear_remains(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    assert client.post("/admin/system/clear-browser-cache", data={}).status_code == 404
    body = client.get("/admin/system").data.decode()
    assert "Clear this browser" not in body
    assert "Clear server-side cached data" in body


# ---------------------------------------------------------------------------
# Scheduled tasks admin page (/admin/tasks) - the framework itself is covered in
# tests/test_scheduler.py; these are the route-level checks.
# ---------------------------------------------------------------------------
@pytest.fixture
def demo_task(isolated_db):
    """A throwaway task registered into the real registry for the duration of one
    test, so the routes can be exercised without depending on the Jellyfin sync
    task's own behaviour."""
    saved = dict(scheduler._registry)
    scheduler._registry.clear()
    scheduler.clear_caches()
    calls = []
    scheduler.register("demo_task", "Demo task", "Does nothing in particular.",
                       lambda: (calls.append(1), "did nothing")[1],
                       default_interval_minutes=45)
    yield calls
    scheduler._registry.clear()
    scheduler._registry.update(saved)
    scheduler.clear_caches()


def test_admin_tasks_requires_login(client, demo_task):
    assert client.get("/admin/tasks").status_code == 302
    assert client.post("/admin/tasks/demo_task/run").status_code == 302
    assert client.post("/admin/tasks/demo_task/save").status_code == 302
    assert not demo_task, "an unauthenticated POST actually ran the task"


def test_admin_tasks_page_lists_registered_tasks(client, demo_task):
    _login(client)
    resp = client.get("/admin/tasks")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "Demo task" in body
    assert "Does nothing in particular." in body
    assert "no runs recorded yet" in body


def test_run_now_executes_the_task_and_reports_the_result(client, demo_task):
    _login(client)
    resp = client.post("/admin/tasks/demo_task/run", follow_redirects=True)
    assert resp.status_code == 200
    assert demo_task == [1], "the task did not actually run"
    assert "did nothing" in resp.data.decode()
    row = db.get_task_row("demo_task")
    assert row["last_status"] == "success"
    assert row["last_trigger"] == "manual"


def test_run_now_on_a_failing_task_reports_the_failure_without_a_500(client, isolated_db):
    saved = dict(scheduler._registry)
    scheduler._registry.clear()
    scheduler.clear_caches()
    scheduler.register("boom_task", "Boom", "Always fails.",
                       lambda: (_ for _ in ()).throw(RuntimeError("kaboom")))
    try:
        _login(client)
        resp = client.post("/admin/tasks/boom_task/run", follow_redirects=True)
        assert resp.status_code == 200
        assert "kaboom" in resp.data.decode()
        assert db.get_task_row("boom_task")["last_status"] == "failed"
    finally:
        scheduler._registry.clear()
        scheduler._registry.update(saved)
        scheduler.clear_caches()


def test_saving_a_schedule_persists_it_without_looking_like_a_run(client, demo_task):
    """Saving settings must never touch last_run_at - that would both fake a run
    that didn't happen and silently push the next one an interval into the future."""
    _login(client)
    client.post("/admin/tasks/demo_task/run")
    before = db.get_task_row("demo_task")["last_run_at"]

    client.post("/admin/tasks/demo_task/save", data={
        "enabled": "on", "schedule_kind": "daily", "interval_minutes": "90", "daily_at": "04:15"})
    row = db.get_task_row("demo_task")
    assert (row["schedule_kind"], row["daily_at"], row["interval_minutes"]) == ("daily", "04:15", 90)
    assert row["last_run_at"] == before


def test_unchecking_enabled_disables_the_task(client, demo_task):
    _login(client)
    client.post("/admin/tasks/demo_task/save", data={
        "schedule_kind": "interval", "interval_minutes": "45", "daily_at": "03:00"})
    assert db.get_task_row("demo_task")["enabled"] == 0
    assert scheduler.next_run_at(scheduler.get_task("demo_task")) is None


def test_unknown_task_names_are_rejected_rather_than_500ing(client, demo_task):
    _login(client)
    for path in ("/admin/tasks/nope/run", "/admin/tasks/nope/save"):
        resp = client.post(path, follow_redirects=True)
        assert resp.status_code == 200
        assert "No such scheduled task." in resp.data.decode()


# ---------------------------------------------------------------------------
# User accounts admin page (/admin/users) - the Jellyfin side is covered in
# tests/test_jellyfin_auth.py; these are the route-level checks.
# ---------------------------------------------------------------------------
def _jellyfin_integration():
    return db.create_integration({"name": "Jellyfin", "kind": "jellyfin",
                                   "base_url": "http://jellyfin.invalid", "api_key": "k",
                                   "enabled": 1, "service_id": None,
                                   "show_on_public": 0, "auto_incident": 0})


def test_admin_users_page_requires_login(client):
    assert client.get("/admin/users").status_code == 302
    assert client.post("/admin/users/settings").status_code == 302


def test_admin_users_page_explains_why_sign_in_is_off(client):
    _login(client)
    body = client.get("/admin/users").data.decode()
    assert "Sign-in is off" in body
    assert "never been synced" in body


def test_admin_users_page_warns_when_enabled_without_an_integration(client):
    _login(client)
    db.set_setting("jellyfin_auth_enabled", "1")
    body = client.get("/admin/users").data.decode()
    assert "Switched on, but not usable" in body


def test_saving_user_settings_persists_them(client):
    _login(client)
    iid = _jellyfin_integration()
    client.post("/admin/users/settings", data={
        "jellyfin_auth_enabled": "on", "jellyfin_auth_integration_id": str(iid),
        "report_requires_login": "on", "user_session_timeout_hours": "48"})
    assert db.get_setting("jellyfin_auth_enabled") == "1"
    assert db.get_setting("jellyfin_auth_integration_id") == str(iid)
    assert db.get_setting("report_requires_login") == "1"
    assert db.get_setting("user_session_timeout_hours") == "48"
    assert app_module.jellyfin_auth.is_enabled() is True


def test_unchecking_the_toggles_turns_them_off(client):
    _login(client)
    _jellyfin_integration()
    db.set_setting("jellyfin_auth_enabled", "1")
    db.set_setting("report_requires_login", "1")
    client.post("/admin/users/settings", data={"user_session_timeout_hours": "48"})
    assert db.get_setting("jellyfin_auth_enabled") == "0"
    assert db.get_setting("report_requires_login") == "0"


def test_a_non_numeric_session_timeout_falls_back_to_the_default(client):
    _login(client)
    client.post("/admin/users/settings", data={"user_session_timeout_hours": "banana"})
    assert db.get_setting("user_session_timeout_hours") == str(
        app_module.DEFAULT_USER_SESSION_TIMEOUT_HOURS)


def test_the_cached_user_list_is_shown(client):
    _login(client)
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"},
                               {"id": "u2", "name": "sam", "is_administrator": True},
                               {"id": "u3", "name": "old", "is_disabled": True}])
    body = client.get("/admin/users").data.decode()
    assert "adam" in body and "sam" in body
    assert "administrator" in body and "disabled" in body


# ---------------------------------------------------------------------------
# Jellyfin-backed visitor sign-in (/login, /logout) and the /report gate.
#
# The single most important property in this section is isolation: a signed-in
# Jellyfin user is a visitor with a name, never a lesser admin. Several tests below
# exist only to pin that down.
# ---------------------------------------------------------------------------
@pytest.fixture
def user_auth(isolated_db):
    """Jellyfin sign-in switched on, with a cached user list already populated."""
    db.create_integration({"name": "Jellyfin", "kind": "jellyfin",
                            "base_url": "http://jellyfin.invalid", "api_key": "k",
                            "enabled": 1, "service_id": None,
                            "show_on_public": 0, "auto_incident": 0})
    db.set_setting("jellyfin_auth_enabled", "1")
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])


def _auth_returns(monkeypatch, result):
    monkeypatch.setattr(app_module.jellyfin_auth, "authenticate", lambda u, p: result)


def _sign_in(client, monkeypatch, name="adam", uid="u1", admin=False):
    _auth_returns(monkeypatch, {"ok": True, "user": {"id": uid, "name": name,
                                                      "is_administrator": admin,
                                                      "is_disabled": False}})
    return client.post("/login", data={"username": name, "password": "pw"})


def test_the_sign_in_page_is_absent_entirely_when_the_feature_is_off(client):
    assert client.get("/login").status_code == 404
    assert client.post("/login", data={"username": "a", "password": "b"}).status_code == 404


def test_the_public_page_shows_no_sign_in_link_when_the_feature_is_off(client):
    assert "Sign in" not in client.get("/").data.decode()


def test_the_public_page_offers_sign_in_when_enabled(client, user_auth):
    body = client.get("/").data.decode()
    assert "Sign in" in body
    assert "/login" in body


def test_a_valid_sign_in_creates_a_visitor_session(client, user_auth, monkeypatch):
    resp = _sign_in(client, monkeypatch)
    assert resp.status_code == 302
    with client.session_transaction() as sess:
        assert sess["portal_user"]["name"] == "adam"
        assert sess["portal_user"]["id"] == "u1"
    assert "adam" in client.get("/").data.decode()


def test_signing_in_never_creates_an_admin_session(client, user_auth, monkeypatch):
    """The property the whole design rests on."""
    _sign_in(client, monkeypatch)
    with client.session_transaction() as sess:
        assert "logged_in" not in sess
    assert client.get("/admin/services").status_code == 302
    assert client.get("/admin/settings").status_code == 302
    assert client.get("/admin/users").status_code == 302


def test_a_jellyfin_administrator_is_still_not_a_portal_admin(client, user_auth, monkeypatch):
    """Being an administrator *in Jellyfin* says nothing about this portal. The flag
    is stored as groundwork for per-content visibility and must not be a back door."""
    _sign_in(client, monkeypatch, admin=True)
    with client.session_transaction() as sess:
        assert sess["portal_user"]["jellyfin_admin"] is True
        assert "logged_in" not in sess
    assert client.get("/admin/services").status_code == 302


def test_no_password_or_token_is_ever_stored_in_the_session(client, user_auth, monkeypatch):
    _auth_returns(monkeypatch, {"ok": True, "user": {"id": "u1", "name": "adam",
                                                      "is_administrator": False,
                                                      "is_disabled": False}})
    client.post("/login", data={"username": "adam", "password": "s3cretpw"})
    with client.session_transaction() as sess:
        assert "s3cretpw" not in repr(dict(sess))
        assert set(sess["portal_user"]) == {"id", "name", "jellyfin_admin", "authenticated_at"}


def test_a_wrong_password_is_reported_as_such(client, user_auth, monkeypatch):
    _auth_returns(monkeypatch, {"ok": False, "reason": "invalid"})
    resp = client.post("/login", data={"username": "adam", "password": "no"},
                       follow_redirects=True)
    assert "Incorrect username or password" in resp.data.decode()
    with client.session_transaction() as sess:
        assert "portal_user" not in sess


def test_an_unreachable_jellyfin_says_so_instead_of_blaming_the_password(client, user_auth, monkeypatch):
    """Telling someone their password is wrong when the server is down sends them off
    to reset a password that was fine."""
    _auth_returns(monkeypatch, {"ok": False, "reason": "unreachable", "error": "refused"})
    resp = client.post("/login", data={"username": "adam", "password": "pw"},
                       follow_redirects=True)
    body = resp.data.decode()
    assert "Can&#39;t reach Jellyfin" in body or "Can't reach Jellyfin" in body
    assert "isn&#39;t a problem with your password" in body or "isn't a problem with your password" in body
    assert "Incorrect" not in body


def test_an_outage_does_not_count_towards_the_lockout(client, user_auth, monkeypatch):
    """Otherwise an outage fills the counter and locks everybody out for five
    minutes after Jellyfin comes back."""
    _auth_returns(monkeypatch, {"ok": False, "reason": "unreachable", "error": "refused"})
    for _ in range(app_module.USER_LOGIN_LOCKOUT_THRESHOLD + 2):
        client.post("/login", data={"username": "adam", "password": "pw"})
    assert _visitor_login_locked() is False
    assert _sign_in(client, monkeypatch).status_code == 302


def test_repeated_wrong_passwords_trigger_a_lockout(client, user_auth, monkeypatch):
    _auth_returns(monkeypatch, {"ok": False, "reason": "invalid"})
    for _ in range(app_module.USER_LOGIN_LOCKOUT_THRESHOLD):
        client.post("/login", data={"username": "adam", "password": "no"})
    assert _visitor_login_locked() is True
    resp = client.post("/login", data={"username": "adam", "password": "no"},
                       follow_redirects=True)
    assert "Too many failed sign-ins" in resp.data.decode()


def test_the_visitor_lockout_does_not_lock_the_admin_out(client, user_auth, monkeypatch):
    """Two separate counters, for exactly this reason."""
    _auth_returns(monkeypatch, {"ok": False, "reason": "invalid"})
    for _ in range(app_module.USER_LOGIN_LOCKOUT_THRESHOLD + 1):
        client.post("/login", data={"username": "adam", "password": "no"})
    assert _visitor_login_locked() is True
    assert _admin_login_locked() is False
    _login(client)
    assert client.get("/admin/services").status_code == 200


def test_the_admin_lockout_does_not_lock_visitors_out(client, user_auth, monkeypatch):
    db.set_setting("admin_password_hash", generate_password_hash("realpassword"))
    for _ in range(app_module.LOGIN_LOCKOUT_THRESHOLD):
        client.post("/admin/login", data={"password": "wrong"})
    assert _admin_login_locked() is True
    assert _visitor_login_locked() is False
    assert _sign_in(client, monkeypatch).status_code == 302


def test_a_disabled_account_is_refused(client, user_auth, monkeypatch):
    _auth_returns(monkeypatch, {"ok": False, "reason": "disabled"})
    resp = client.post("/login", data={"username": "adam", "password": "pw"},
                       follow_redirects=True)
    assert "disabled" in resp.data.decode()


def test_signing_out_ends_only_the_visitor_session(client, user_auth, monkeypatch):
    """An admin signed in as a Jellyfin user in the same browser must not be logged
    out of the admin panel by clicking "Sign out" on the public page."""
    _login(client)
    _sign_in(client, monkeypatch)
    client.post("/logout")
    with client.session_transaction() as sess:
        assert "portal_user" not in sess
        assert sess.get("logged_in") is True
    assert client.get("/admin/services").status_code == 200


def test_admin_idle_expiry_and_admin_logout_leave_a_visitor_session_alone(client, user_auth, monkeypatch):
    """Both used to session.clear(), which also signed the browser out as a Jellyfin
    visitor. Only the admin keys go, as with a revoked epoch."""
    _sign_in(client, monkeypatch)
    _login(client)
    db.set_setting("admin_session_timeout_hours", "1")
    with client.session_transaction() as sess:
        sess["last_seen"] = time.time() - 3601
    assert client.get("/admin/services").status_code == 302
    with client.session_transaction() as sess:
        assert "logged_in" not in sess
        assert sess["portal_user"]["id"] == "u1"

    _login(client)
    client.post("/admin/logout")
    with client.session_transaction() as sess:
        assert "logged_in" not in sess
        assert sess["portal_user"]["id"] == "u1"


def test_a_signed_in_visitor_is_redirected_away_from_the_sign_in_page(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    assert client.get("/login").status_code == 302


def test_the_next_parameter_cannot_redirect_off_site(client, user_auth, monkeypatch):
    """This route is reachable with no authentication at all, so an open redirect
    here is a phishing primitive."""
    for hostile in ("https://evil.invalid/x", "//evil.invalid/x"):
        _auth_returns(monkeypatch, {"ok": True, "user": {"id": "u1", "name": "adam",
                                                          "is_administrator": False,
                                                          "is_disabled": False}})
        resp = client.post("/login", data={"username": "adam", "password": "pw",
                                            "next": hostile})
        assert "evil.invalid" not in resp.headers["Location"]
        client.post("/logout")


def test_a_relative_next_parameter_is_honoured(client, user_auth, monkeypatch):
    _auth_returns(monkeypatch, {"ok": True, "user": {"id": "u1", "name": "adam",
                                                      "is_administrator": False,
                                                      "is_disabled": False}})
    resp = client.post("/login", data={"username": "adam", "password": "pw", "next": "/report"})
    assert resp.headers["Location"] == "/report"


# ---- Session revocation via the cached user list ----
def test_a_user_removed_from_jellyfin_loses_their_session(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.replace_jellyfin_users([{"id": "someone-else", "name": "sam"}])
    client.get("/")
    with client.session_transaction() as sess:
        assert "portal_user" not in sess


def test_a_user_disabled_in_jellyfin_loses_their_session(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.replace_jellyfin_users([{"id": "u1", "name": "adam", "is_disabled": True}])
    client.get("/")
    with client.session_transaction() as sess:
        assert "portal_user" not in sess


def test_an_outage_never_signs_an_existing_visitor_out(client, user_auth, monkeypatch):
    """The whole "reduced functionality" story: nobody new gets in, everybody already
    in stays in. Session validity is checked against the local cache, never Jellyfin."""
    _sign_in(client, monkeypatch)

    def unreachable(*a, **k):
        raise AssertionError("Jellyfin must never be contacted to validate a session")

    monkeypatch.setattr(app_module.jellyfin_auth, "authenticate", unreachable)
    for _ in range(3):
        assert client.get("/").status_code == 200
    with client.session_transaction() as sess:
        assert sess["portal_user"]["name"] == "adam"


def test_an_idle_visitor_session_expires(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.set_setting("user_session_timeout_hours", "1")
    with client.session_transaction() as sess:
        sess["portal_user_last_seen"] = time.time() - 7200
    client.get("/")
    with client.session_transaction() as sess:
        assert "portal_user" not in sess


def test_a_zero_visitor_timeout_means_no_idle_expiry(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.set_setting("user_session_timeout_hours", "0")
    with client.session_transaction() as sess:
        sess["portal_user_last_seen"] = time.time() - 86400 * 20
    client.get("/")
    with client.session_transaction() as sess:
        assert sess["portal_user"]["name"] == "adam"


def test_an_expiring_visitor_session_does_not_touch_the_admin_session(client, user_auth, monkeypatch):
    _login(client)
    _sign_in(client, monkeypatch)
    db.set_setting("user_session_timeout_hours", "1")
    with client.session_transaction() as sess:
        sess["portal_user_last_seen"] = time.time() - 7200
    client.get("/")
    assert client.get("/admin/services").status_code == 200


# ---- /report gating (Part 4) ----
def test_report_stays_open_to_everyone_when_sign_in_is_not_enabled(client):
    """An install that hasn't set up Jellyfin sign-in must behave exactly as before -
    the gate must never make the form unreachable behind a login that doesn't exist."""
    assert db.get_setting("report_requires_login", "1") == "1"
    assert client.get("/report").status_code == 200
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 60  # clear the min-fill-time check
    resp = client.post("/report", data={"message": "something is broken"},
                       follow_redirects=True)
    assert "your report has been submitted" in resp.data.decode()
    assert len(db.list_problem_reports()) == 1


def test_report_requires_sign_in_once_the_feature_is_on(client, user_auth):
    resp = client.get("/report")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    resp = client.post("/report", data={"message": "broken"}, follow_redirects=True)
    assert "sign in" in resp.data.decode().lower()
    assert db.list_problem_reports() == []


def test_a_signed_in_visitor_can_report_and_is_recorded_as_the_reporter(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    client.get("/report")
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 60
    resp = client.post("/report", data={"message": "buffering constantly"},
                       follow_redirects=True)
    assert "your report has been submitted" in resp.data.decode()
    report = db.list_problem_reports()[0]
    assert report["reporter_user"] == "adam"


def test_the_gate_can_be_turned_off_so_outage_reports_still_work(client, user_auth):
    """The escape hatch for the awkward interaction this feature has with itself: if
    Jellyfin is down, nobody who hasn't already signed in can sign in, so nobody new
    could otherwise report the outage."""
    db.set_setting("report_requires_login", "0")
    assert client.get("/report").status_code == 200
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 60
    resp = client.post("/report", data={"message": "jellyfin is down"},
                       follow_redirects=True)
    assert "your report has been submitted" in resp.data.decode()
    assert db.list_problem_reports()[0]["reporter_user"] == ""


def test_the_report_gate_redirects_back_to_the_right_service(client, user_auth):
    resp = client.get("/report?service_id=3")
    assert "service_id%3D3" in resp.headers["Location"] or "service_id=3" in resp.headers["Location"]


def test_the_admin_reports_page_shows_who_filed_a_report(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.create_problem_report("something", "", None, reporter_user="adam")
    client.post("/logout")
    _login(client)
    assert "adam" in client.get("/admin/reports").data.decode()


# ---------------------------------------------------------------------------
# Per-user portal access, at the route level
# ---------------------------------------------------------------------------
def test_blocking_a_user_ends_the_session_they_are_sitting_in(client, user_auth, monkeypatch):
    """Blocking that only takes effect at the next sign-in would leave someone with
    days of access left on their current session."""
    _sign_in(client, monkeypatch)
    assert "adam" in client.get("/").data.decode()
    db.set_jellyfin_user_allowed("u1", False)
    client.get("/")
    with client.session_transaction() as sess:
        assert "portal_user" not in sess


def test_a_blocked_user_cannot_sign_in_again(client, user_auth, monkeypatch):
    db.set_jellyfin_user_allowed("u1", False)
    monkeypatch.setattr(app_module.jellyfin_auth.requests, "post",
                        lambda url, **k: type("R", (), {
                            "status_code": 200, "ok": True,
                            "json": lambda self=None: {
                                "User": {"Id": "u1", "Name": "adam",
                                          "Policy": {"IsAdministrator": False, "IsDisabled": False}},
                                "AccessToken": "tok"}})())
    resp = client.post("/login", data={"username": "adam", "password": "pw"},
                       follow_redirects=True)
    body = resp.data.decode()
    assert "turned off by the administrator" in body
    assert "Jellyfin account itself is unaffected" in body
    with client.session_transaction() as sess:
        assert "portal_user" not in sess


def test_the_admin_can_block_and_unblock_from_the_users_page(client, user_auth):
    _login(client)
    resp = client.post("/admin/users/u1/access", data={"allow": "0"}, follow_redirects=True)
    assert "no longer sign in" in resp.data.decode()
    assert db.get_jellyfin_user("u1")["portal_allowed"] == 0

    resp = client.post("/admin/users/u1/access", data={"allow": "1"}, follow_redirects=True)
    assert "now sign in" in resp.data.decode()
    assert db.get_jellyfin_user("u1")["portal_allowed"] == 1


def test_blocking_requires_admin_login(client, user_auth):
    assert client.post("/admin/users/u1/access", data={"allow": "0"}).status_code == 302
    assert db.get_jellyfin_user("u1")["portal_allowed"] == 1


def test_blocking_an_unknown_user_is_rejected_cleanly(client, user_auth):
    _login(client)
    resp = client.post("/admin/users/nope/access", data={"allow": "0"}, follow_redirects=True)
    assert "No such user" in resp.data.decode()


def test_the_users_page_distinguishes_blocked_here_from_disabled_in_jellyfin(client, isolated_db):
    """Two different facts, fixed in two different places - the page must not make
    them look like the same thing."""
    _login(client)
    db.replace_jellyfin_users([{"id": "u1", "name": "blockedhere"},
                               {"id": "u2", "name": "offinjellyfin", "is_disabled": True}])
    db.set_jellyfin_user_allowed("u1", False)
    body = client.get("/admin/users").data.decode()
    assert "blocked here" in body
    assert "disabled in Jellyfin" in body


def test_portal_access_is_a_toggle_that_works_without_javascript(client, isolated_db):
    """The switch is decorative markup around a real checkbox; the hidden field carries
    the value to switch to, so the same form works whether JS submits it on change or
    the visitor presses the fallback button."""
    _login(client)
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    body = client.get("/admin/users").data.decode()
    assert 'class="switch"' in body
    # Currently allowed, so the form's hidden value must be the *other* state.
    assert 'name="allow" value="0"' in body
    assert "switch-form__fallback" in body

    client.post("/admin/users/u1/access", data={"allow": "0"})
    body = client.get("/admin/users").data.decode()
    assert 'name="allow" value="1"' in body


def test_a_user_disabled_in_jellyfin_gets_no_toggle(client, isolated_db):
    """There is nothing for the admin to decide - the fix is in Jellyfin, and offering a
    switch here would imply otherwise."""
    _login(client)
    db.replace_jellyfin_users([{"id": "u2", "name": "off", "is_disabled": True}])
    body = client.get("/admin/users").data.decode()
    assert 'class="switch"' not in body


# ---------------------------------------------------------------------------
# The sign-in control in the fixed page-actions cluster
# ---------------------------------------------------------------------------
def test_the_sign_in_control_is_a_button_not_a_bare_link(client, user_auth):
    body = client.get("/").data.decode()
    assert 'class="page-actions"' in body
    assert 'class="btn signin"' in body


def test_the_sign_in_control_carries_the_current_page_as_next(client, user_auth):
    """Signing in from a page should return you to it, not dump you on the index."""
    body = client.get("/report").data.decode()
    assert "next=%2Freport" in body or "next=/report" in body


def test_a_signed_in_visitor_gets_a_user_chip_with_sign_out(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    body = client.get("/").data.decode()
    assert 'class="user-chip"' in body
    assert "adam" in body
    assert "Sign out" in body
    assert 'class="btn signin"' not in body


def test_the_sign_in_button_is_absent_on_the_sign_in_page(client, user_auth):
    """Offering "Sign in" on the sign-in page is noise."""
    assert 'class="btn signin"' not in client.get("/login").data.decode()


def test_visitor_controls_never_appear_on_admin_pages(client, user_auth):
    """Admin pages have their own nav; a visitor sign-in button there is confusing at
    best and looks like a second way into the admin panel at worst."""
    _login(client)
    body = client.get("/admin/services").data.decode()
    assert 'class="btn signin"' not in body
    assert 'class="user-chip"' not in body


def test_the_theme_toggle_still_renders_inside_the_cluster(client):
    """It moved out of its own inline-positioned element - if the cluster ever stops
    rendering it, the theme button silently disappears from every page."""
    body = client.get("/").data.decode()
    assert 'id="theme-toggle"' in body
    assert body.index('class="page-actions"') < body.index('id="theme-toggle"')


# ---------------------------------------------------------------------------
# The reporter survives into an incident
# ---------------------------------------------------------------------------
def test_creating_an_incident_from_a_report_keeps_the_reporter(client, isolated_db):
    _login(client)
    rid = db.create_problem_report("Playback stutters", "", None, reporter_user="adam")
    client.post(f"/admin/reports/{rid}/create-incident", follow_redirects=True)
    incident = db.list_incidents()[0]
    assert 'Reported by Jellyfin user "adam"' in incident["description"]
    assert "Playback stutters" in incident["description"]


def test_an_anonymous_report_says_so_in_the_incident(client, isolated_db):
    _login(client)
    rid = db.create_problem_report("Something broke")
    client.post(f"/admin/reports/{rid}/create-incident", follow_redirects=True)
    assert "Reported anonymously" in db.list_incidents()[0]["description"]


# ---------------------------------------------------------------------------
# The signed-in user's own account page (/account)
# ---------------------------------------------------------------------------
def _file_report(client, message="something is broken"):
    client.get("/report")
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 60
    return client.post("/report", data={"message": message}, follow_redirects=True)


def test_the_account_page_requires_a_signed_in_visitor(client, user_auth):
    resp = client.get("/account")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_being_the_admin_does_not_grant_the_account_page(client, user_auth):
    """user_login_required reads portal_user and nothing else - the admin session is a
    different identity, not a superset of this one."""
    _login(client)
    assert client.get("/account").status_code == 302


def test_the_account_page_shows_the_signed_in_user(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    body = client.get("/account").data.decode()
    assert "Your account" in body
    assert "adam" in body


def test_the_username_in_the_chip_links_to_the_account_page(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    body = client.get("/").data.decode()
    assert 'href="/account"' in body


def test_a_user_sees_their_own_report_and_its_status(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    _file_report(client, "Playback keeps buffering")
    body = client.get("/account").data.decode()
    assert "Playback keeps buffering" in body
    assert "Waiting to be looked at" in body


def test_a_user_never_sees_someone_elses_report(client, user_auth, monkeypatch):
    """The security property of this whole page."""
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}, {"id": "u2", "name": "sam"}])
    db.create_problem_report("sam's private report", "", None,
                             reporter_user="sam", reporter_user_id="u2")
    db.create_problem_report("an anonymous report")
    _sign_in(client, monkeypatch)
    body = client.get("/account").data.decode()
    assert "sam's private report" not in body
    assert "an anonymous report" not in body


def test_the_status_wording_is_aimed_at_the_reporter(client, user_auth, monkeypatch):
    """"new"/"reviewed" are triage words that mean nothing to the person waiting."""
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    db.update_problem_report_status(rid, "reviewed")
    assert "Being looked into" in client.get("/account").data.decode()


def test_an_admin_reply_is_shown_to_the_reporter(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    client.post("/logout")

    _login(client)
    client.post(f"/admin/reports/{rid}/reply", data={"reply": "Restarted the transcoder."})
    client.post("/admin/logout")

    _sign_in(client, monkeypatch)
    body = client.get("/account").data.decode()
    assert "Restarted the transcoder." in body
    assert "The admin" in body


def test_an_unread_reply_puts_a_dot_on_the_chip_and_opening_the_page_clears_it(client, user_auth, monkeypatch):
    """Without the dot nobody knows to go and look, which makes replying pointless."""
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    db.add_report_message(rid, "admin", "Answered.")

    assert "user-chip__dot" in client.get("/").data.decode()
    client.get("/account")
    assert "user-chip__dot" not in client.get("/").data.decode()


def test_a_linked_incident_is_shown_on_the_account_page(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    _file_report(client, "Jellyfin is down")
    rid = db.list_problem_reports()[0]["id"]
    client.post("/logout")

    _login(client)
    client.post(f"/admin/reports/{rid}/create-incident")
    client.post("/admin/logout")

    _sign_in(client, monkeypatch)
    body = client.get("/account").data.decode()
    assert "An incident was opened from this report" in body
    assert "investigating" in body


def test_saving_preferences_persists_them(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.set_user_preferences("u1", contact="legacy contact")
    resp = client.post("/account", data={"theme": "light"}, follow_redirects=True)
    assert "settings have been saved" in resp.data.decode()
    prefs = db.get_user_preferences("u1")
    assert prefs["theme"] == "light"
    # The free-text contact box is gone for signed-in visitors: saving never touches it.
    assert prefs["contact"] == "legacy contact"


def test_an_explicit_theme_is_rendered_into_the_html_tag(client, user_auth, monkeypatch):
    """So a device that has never seen this portal doesn't flash the wrong colours
    before any JavaScript runs."""
    _sign_in(client, monkeypatch)
    db.set_user_preferences("u1", theme="light")
    assert 'data-server-theme="light"' in client.get("/").data.decode()


# The bare string "data-server-theme" also appears inside the inline FOUC script,
# which reads the attribute - so these assert on the *attribute* form specifically
# (the script uses single quotes), not on the name appearing anywhere in the page.
def test_auto_renders_no_server_theme_attribute(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.set_user_preferences("u1", theme="auto")
    assert 'data-server-theme="' not in client.get("/").data.decode()


def test_a_signed_out_visitor_gets_no_server_theme(client, user_auth):
    assert 'data-server-theme="' not in client.get("/").data.decode()


def test_the_theme_endpoint_updates_only_the_theme(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.set_user_preferences("u1", theme="dark", contact="keep me")
    resp = client.post("/account/theme", data={"theme": "light"})
    assert resp.status_code == 204
    prefs = db.get_user_preferences("u1")
    assert prefs["theme"] == "light"
    assert prefs["contact"] == "keep me"
    # The endpoint writes *only* the theme, so every notification preference has to
    # come back untouched too - it knows nothing about them.
    assert prefs["notify_email_reports"] is True


def test_the_theme_endpoint_requires_a_signed_in_visitor(client, user_auth):
    assert client.post("/account/theme", data={"theme": "light"}).status_code == 302


def test_the_saved_flag_is_passed_through_for_the_local_sync(client, user_auth, monkeypatch):
    """account.js only syncs this browser's stored theme right after a save - the flag
    is how it knows, and without it the setting appears to do nothing on the very
    device it was changed from."""
    _sign_in(client, monkeypatch)
    assert 'data-just-saved="1"' in client.get("/account?saved=1").data.decode()
    assert 'data-just-saved="0"' in client.get("/account").data.decode()


def test_a_signed_in_visitor_gets_no_free_text_contact_box(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    assert 'name="contact"' not in client.get("/report").data.decode()
    assert 'name="contact"' not in client.get("/account").data.decode()


def test_an_anonymous_report_keeps_its_contact_box(client, isolated_db):
    assert 'name="contact"' in client.get("/report").data.decode()
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 60
    client.post("/report", data={"message": "broken", "contact": "me@example.invalid"})
    assert db.list_problem_reports()[0]["contact"] == "me@example.invalid"


def test_a_signed_in_report_ignores_a_posted_contact_and_uses_the_saved_one(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    db.set_user_preferences("u1", contact="saved@example.invalid")
    client.get("/report")
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 60
    client.post("/report", data={"message": "broken", "contact": "other"})
    assert db.list_problem_reports()[0]["contact"] == "saved@example.invalid"


# ---- The admin side of replying ----
def test_replying_to_an_anonymous_report_warns_that_nobody_will_see_it(client, isolated_db):
    _login(client)
    rid = db.create_problem_report("anonymous complaint")
    resp = client.post(f"/admin/reports/{rid}/reply", data={"reply": "hello?"},
                       follow_redirects=True)
    assert "nobody can see it" in resp.data.decode()


def test_replying_requires_admin_login(client, isolated_db):
    rid = db.create_problem_report("x", "", None, reporter_user="adam", reporter_user_id="u1")
    assert client.post(f"/admin/reports/{rid}/reply", data={"reply": "sneaky"}).status_code == 302
    assert db.get_problem_report(rid)["admin_reply"] == ""


def test_replying_to_a_missing_report_is_rejected_cleanly(client, isolated_db):
    _login(client)
    resp = client.post("/admin/reports/9999/reply", data={"reply": "x"}, follow_redirects=True)
    assert "Report not found" in resp.data.decode()


def test_the_admin_list_shows_whether_a_reply_has_been_read(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    client.post("/logout")
    _login(client)
    client.post(f"/admin/reports/{rid}/reply", data={"reply": "On it."})
    assert "unread" in client.get("/admin/reports").data.decode()

    client.post("/admin/logout")
    _sign_in(client, monkeypatch)
    client.get("/account")
    client.post("/logout")
    _login(client)
    body = client.get("/admin/reports").data.decode()
    assert "· read" in body or "read</div>" in body


# ---- The reporter's side of the conversation ----
def test_a_user_can_reply_to_their_own_report(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    _file_report(client, "Subtitles are off")
    rid = db.list_problem_reports()[0]["id"]
    db.add_report_message(rid, "admin", "Which show?")

    resp = client.post(f"/account/reports/{rid}/reply",
                       data={"body": "Any of them, since yesterday."}, follow_redirects=True)
    assert "Your reply has been sent" in resp.data.decode()
    assert [m["author"] for m in db.list_report_messages(rid)] == ["admin", "user"]
    assert "Any of them, since yesterday." in client.get("/account").data.decode()


def test_a_user_cannot_reply_to_someone_elses_report(client, user_auth, monkeypatch):
    """Ownership is checked against the report's stored user id, and a report that
    isn't yours answers exactly like one that doesn't exist - "that exists but isn't
    yours" is itself information about other people's reports."""
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}, {"id": "u2", "name": "sam"}])
    rid = db.create_problem_report("sam's report", "", None,
                                    reporter_user="sam", reporter_user_id="u2")
    _sign_in(client, monkeypatch)
    resp = client.post(f"/account/reports/{rid}/reply", data={"body": "butting in"},
                       follow_redirects=True)
    assert "could not be found" in resp.data.decode()
    assert db.list_report_messages(rid) == []


def test_replying_to_a_nonexistent_report_looks_identical(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    resp = client.post("/account/reports/9999/reply", data={"body": "hello"},
                       follow_redirects=True)
    assert "could not be found" in resp.data.decode()


def test_an_empty_user_reply_is_rejected(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    resp = client.post(f"/account/reports/{rid}/reply", data={"body": "   "},
                       follow_redirects=True)
    assert "Write something first" in resp.data.decode()
    assert db.list_report_messages(rid) == []


def test_replying_requires_a_signed_in_visitor(client, user_auth):
    rid = db.create_problem_report("x", "", None, reporter_user="adam", reporter_user_id="u1")
    assert client.post(f"/account/reports/{rid}/reply", data={"body": "hi"}).status_code == 302
    assert db.list_report_messages(rid) == []


def test_a_user_reply_shows_up_on_the_admin_nav_badge(client, user_auth, monkeypatch):
    """Without this the admin never learns anybody answered, and the conversation is
    one-directional in practice."""
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    db.update_problem_report_status(rid, "reviewed")  # no longer "new", so the badge is 0
    client.post(f"/account/reports/{rid}/reply", data={"body": "Still happening."})
    client.post("/logout")

    _login(client)
    assert db.count_unseen_user_messages() == 1
    assert "nav-badge" in client.get("/admin/services").data.decode()
    # Opening the Reports page is what clears it.
    client.get("/admin/reports")
    assert db.count_unseen_user_messages() == 0


def test_a_user_reply_does_not_reopen_a_closed_report(client, user_auth, monkeypatch):
    """A status changing itself underneath the admin would be surprising; the unread
    badge is the signal, and reopening is their call."""
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    db.update_problem_report_status(rid, "resolved")
    client.post(f"/account/reports/{rid}/reply", data={"body": "It's back."})
    assert db.get_problem_report(rid)["status"] == "resolved"


def test_the_thread_shows_both_sides_to_the_reporter(client, user_auth, monkeypatch):
    _sign_in(client, monkeypatch)
    _file_report(client)
    rid = db.list_problem_reports()[0]["id"]
    db.add_report_message(rid, "admin", "Looking now.")
    client.post(f"/account/reports/{rid}/reply", data={"body": "Thanks!"})
    body = client.get("/account").data.decode()
    assert "Looking now." in body and "Thanks!" in body
    assert "The admin" in body and "You" in body


# ---------------------------------------------------------------------------
# The settings filter, and the malformed markup it uncovered
# ---------------------------------------------------------------------------
ADMIN_PAGES_FOR_MARKUP_CHECK = (
    "/admin/settings", "/admin/services", "/admin/announcements", "/admin/notifications",
    "/admin/tasks", "/admin/about", "/admin/system", "/admin/integrations",
    "/admin/reports", "/admin/users", "/admin/discord-bot", "/admin/incidents",
    "/admin/maintenance", "/admin/logs", "/admin/2fa", "/admin/info", "/admin/device",
)


@pytest.mark.parametrize("path", ADMIN_PAGES_FOR_MARKUP_CHECK)
def test_admin_pages_have_balanced_divs(client, isolated_db, path):
    """A stray </div> in admin_settings.html closed its <form> element early, so from
    "Public page layout" downwards every field was parsed as a child of <body>.

    It hid well: an input's form owner is fixed at parse time, so the settings still
    submitted and saved correctly, and the page looked right. It only surfaced when
    something reasoned about the DOM *structure* - the settings filter groups fields by
    the panel they sit in, and silently found seven of them.

    Counted on the *rendered* page rather than the template, because Jinja conditionals
    make a template-level count give false positives on markup that is perfectly fine.
    Every admin page balances at zero today, so this is a real invariant rather than a
    number that happened to fit.

    Note this deliberately doesn't use html.parser: that tokenises rather than building
    an HTML5 tree, so it counts <form> depth by tags alone and cannot see this bug at
    all - the first attempt at this test passed happily with the fault reintroduced."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} did not render"
    body = resp.get_data(as_text=True)

    opened = len(re.findall(r"<div\b", body))
    closed = len(re.findall(r"</div\s*>", body))
    assert opened == closed, (
        f"{path} has {opened} <div> and {closed} </div> - an unbalanced div can close a "
        f"<form> early, which moves every field after it out of the form in the DOM")




def test_public_incidents_section_is_titled_incidents_and_keeps_its_maintenance_blocks(client):
    """The block above the maintenance sub-blocks only ever lists incidents, so its heading says
    so. The maintenance blocks keep their own headings underneath it, and the admin's
    section-order list names the block the same way a visitor sees it."""
    html = client.get("/").data.decode()
    assert '<div class="section-title">Incidents</div>' in html
    assert "Incidents &amp; maintenance" not in html
    assert '<div class="section-title">Maintenance history</div>' in html
    assert dict(app_module.PUBLIC_SECTIONS)["incidents"] == "Incidents"


def test_the_service_forms_offer_the_existing_groups_and_a_way_to_make_a_new_one(client):
    _login(client)
    db.create_service({"name": "Jellyfin", "url": "", "group_name": "Media"})
    db.create_service({"name": "Router", "url": "", "group_name": "Network"})
    editing = db.create_service({"name": "Sonarr", "url": "", "group_name": "Media"})
    pages = {
        "new service": client.get("/admin/services/new").data.decode(),
        "edit service": client.get(f"/admin/services/{editing}/edit").data.decode(),
        "wizard": client.get("/admin/new/combined").data.decode(),
    }
    for page, html in pages.items():
        assert 'data-group-picker' in html, page
        assert '<option value="Media"' in html and '<option value="Network"' in html, page
        assert 'value="__new__"' in html, page
        assert 'js/admin_group_picker.js' in html, page
        assert 'name="group_name"' in html, page   # the field that is actually submitted
    # Editing keeps the service's own group selected, and its text box carries the value.
    assert '<option value="Media" selected>' in pages["edit service"]
    assert 'name="group_name" value="Media"' in pages["edit service"]
    assert 'name="group_name" value=""' in pages["new service"]


def test_a_new_service_typed_into_an_existing_group_with_other_capitals_joins_it(client):
    _login(client)
    db.create_service({"name": "Jellyfin", "url": "", "group_name": "Media"})
    client.post("/admin/services/new", data={"name": "Sonarr", "url": "", "group_name": "media"})
    client.post("/admin/new/combined", data={"name": "Radarr", "url": "", "kind": "arr",
                                             "group_name": "MEDIA"})
    groups = {s["name"]: s["group_name"] for s in db.list_services()}
    assert groups["Sonarr"] == groups["Radarr"] == "Media"
    assert db.list_service_groups() == ["Media"]


def test_the_step_up_panels_ask_for_the_2fa_code_and_no_word_to_type(client, monkeypatch):
    """Starting a VM, restarting the host or the portal, updating and restoring the database
    each used to ask for a word (START, RESTART, UPDATE, REPLACE) on top of the 2FA code, which
    had to be typed before the thirty-second code expired. The word was only ever checked in
    the browser, so it protected nothing the code does not. What stays: the trigger button that
    opens the panel, the 2FA field when 2FA is on, and an explicit Confirm click."""
    _login(client)
    monkeypatch.setattr(app_module.monitoring, "get_cached_vm_snapshot",
                        lambda: [{"name": "VM-1", "state": "Running", "uptime": "1h 2m"}])
    _fake_update_available()
    pages = {path: client.get(path).data.decode()
             for path in ("/admin/resources", "/admin/system", "/admin/about")}
    for panel in ("vm-control", "host-control"):
        assert f'id="{panel}-confirm"' in pages["/admin/resources"]
    assert 'id="system-control-confirm"' in pages["/admin/system"]
    for panel in ("restore", "update"):
        assert f'id="{panel}-confirm"' in pages["/admin/about"]
    for path, html in pages.items():
        assert "Type to confirm" not in html, path
        assert "-confirm-input" not in html, path
    static_js = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "js")
    for script in ("admin_vm_control", "admin_host_control", "admin_system_control",
                   "admin_update_control", "admin_db_restore"):
        with open(os.path.join(static_js, f"{script}.js"), encoding="utf-8") as f:
            source = f.read()
        assert "EXPECTED_WORD" not in source and "expectedWord" not in source, script


def _login_admin(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})


def _change_password(client, current, **extra):
    return client.post("/admin/settings", data={"current_password": current,
                                                 "new_password": "changed45678",
                                                 "confirm_password": "changed45678", **extra})


def test_password_change_form_locks_after_repeated_wrong_passwords(client):
    _login_admin(client)
    for _ in range(app_module.STEP_UP_LOCKOUT_THRESHOLD):
        _change_password(client, "wrong")
    # Locked: even the right password is refused now.
    _change_password(client, "testpass1234")
    assert check_password_hash(db.get_setting("admin_password_hash"), "testpass1234")


def test_password_change_with_2fa_requires_a_code(client):
    _login_admin(client)
    secret = _enable_totp_directly()
    _change_password(client, "testpass1234")
    assert check_password_hash(db.get_setting("admin_password_hash"), "testpass1234")
    _change_password(client, "testpass1234", totp_code="000000")
    assert check_password_hash(db.get_setting("admin_password_hash"), "testpass1234")
    _change_password(client, "testpass1234", totp_code=pyotp.TOTP(secret).now())
    assert check_password_hash(db.get_setting("admin_password_hash"), "changed45678")


def test_reset_password_flag_erases_hash_and_is_self_cleaning(client, monkeypatch, tmp_path):
    flag = tmp_path / "RESET_PASSWORD"
    monkeypatch.setattr(app_module, "PASSWORD_RESET_FLAG_PATH", str(flag))
    _login_admin(client)
    secret = _enable_totp_directly()
    thief = _copy_of_session_cookie(client)

    client.get("/admin/login")
    assert db.get_setting("admin_password_hash") is not None  # no file: no-op

    flag.write_text("")
    client.get("/admin/login")
    assert db.get_setting("admin_password_hash") is None
    assert not flag.exists()
    assert twofactor.is_enabled() is True and db.get_setting("admin_totp_secret") == secret
    assert thief.get("/admin/services").status_code == 302  # sessions rotated out


def test_report_problem_post_without_opening_form_is_refused(client):
    resp = client.post("/report", data={"message": "direct post, no cookie"})
    assert resp.status_code == 302
    assert db.list_problem_reports() == []


def test_report_problem_one_form_view_authorises_one_post(client, monkeypatch):
    monkeypatch.setattr(notifications, "notify", lambda *a, **kw: None)
    with client.session_transaction() as sess:
        sess["report_form_rendered_at"] = time.time() - 10
    client.post("/report", data={"message": "first"})
    client.post("/report", data={"message": "second"})
    assert [r["message"] for r in db.list_problem_reports()] == ["first"]


# ---------------------------------------------------------------------------
# End of a health-check cycle: heartbeat ping and last-cycle timestamp
# ---------------------------------------------------------------------------

def test_finish_health_cycle_records_time_and_pings_heartbeat(isolated_db, monkeypatch):
    calls = []

    class _Resp:
        def raise_for_status(self):
            pass

    monkeypatch.setattr(app_module.config, "HEARTBEAT_URL", "https://ping.example/abc")
    monkeypatch.setattr(health_module.requests, "get",
                        lambda url, timeout: calls.append((url, timeout)) or _Resp())
    health_module._finish_health_cycle()
    assert calls == [("https://ping.example/abc", 5)]
    assert db.get_setting(health_module.LAST_HEALTH_CYCLE_SETTING)


def test_finish_health_cycle_without_url_makes_no_request(isolated_db, monkeypatch):
    monkeypatch.setattr(app_module.config, "HEARTBEAT_URL", "")

    def boom(*a, **k):
        raise AssertionError("no request expected")

    monkeypatch.setattr(health_module.requests, "get", boom)
    health_module._finish_health_cycle()
    assert db.get_setting(health_module.LAST_HEALTH_CYCLE_SETTING)


def test_finish_health_cycle_never_raises_and_does_not_log_the_url(monkeypatch, caplog):
    def boom(url, timeout):
        raise health_module.requests.ConnectionError("https://ping.example/SECRET refused")

    monkeypatch.setattr(app_module.config, "HEARTBEAT_URL", "https://ping.example/SECRET")
    monkeypatch.setattr(health_module.requests, "get", boom)
    health_module._finish_health_cycle()
    assert "heartbeat ping failed" in caplog.text
    assert "SECRET" not in caplog.text


def test_admin_tasks_shows_last_health_cycle(client, demo_task):
    _login(client)
    assert "not yet" in client.get("/admin/tasks").data.decode()
    db.set_setting(health_module.LAST_HEALTH_CYCLE_SETTING, "2026-11-11T10:20:30+00:00")
    assert "2026-11-11 10:20" in client.get("/admin/tasks").data.decode()


def test_sign_in_is_refused_without_a_failure_when_every_slot_is_taken(client, user_auth, monkeypatch):
    """A burst of slow Jellyfin sign-ins must not hold every server thread: past the
    cap, the visitor is told to retry, Jellyfin isn't called, and it isn't a failure."""
    calls = []
    monkeypatch.setattr(app_module.jellyfin_auth, "authenticate",
                        lambda u, p: calls.append(u) or {"ok": False, "reason": "invalid"})
    slots = app_module._user_login_slots
    taken = 0
    while slots.acquire(blocking=False):
        taken += 1
    try:
        resp = client.post("/login", data={"username": "adam", "password": "pw"},
                           follow_redirects=True)
    finally:
        for _ in range(taken):
            slots.release()
    assert "try again in a moment" in resp.data.decode()
    assert calls == []
    assert app_module._user_login_throttle.count("127.0.0.1") == 0


def test_the_sign_in_slot_is_released_even_when_authenticate_raises(client, user_auth, monkeypatch):
    def boom(u, p):
        raise RuntimeError("x")
    monkeypatch.setattr(app_module.jellyfin_auth, "authenticate", boom)
    for _ in range(app_module.USER_LOGIN_MAX_CONCURRENT + 2):
        try:
            client.post("/login", data={"username": "adam", "password": "pw"})
        except RuntimeError:
            pass
    assert _sign_in(client, monkeypatch).status_code == 302


def test_portal_host_defaults_to_all_interfaces_and_is_configurable(monkeypatch):
    import importlib

    import config as config_module
    try:
        monkeypatch.delenv("PORTAL_HOST", raising=False)
        assert importlib.reload(config_module).HOST == "0.0.0.0"
        monkeypatch.setenv("PORTAL_HOST", "127.0.0.1")
        assert importlib.reload(config_module).HOST == "127.0.0.1"
    finally:
        monkeypatch.delenv("PORTAL_HOST", raising=False)
        importlib.reload(config_module)


# ---------------------------------------------------------------------------
# Public home: banner names affected services, report button, footer version
# ---------------------------------------------------------------------------

def test_banner_lists_affected_services_linked_to_their_cards(client):
    sid = db.create_service({"name": "Bazarr", "url": "http://bazarr.example"})
    db.update_service_status_from_check(sid, "down", None)
    html = client.get("/").data.decode()
    assert 'class="status-hero__affected"' in html
    assert f'href="#service-{sid}"' in html
    assert f'id="service-{sid}"' in html
    assert "Bazarr" in html.split('class="status-hero__affected"')[1].split("</ul>")[0]


def test_banner_lists_nothing_when_operational_or_service_is_ignored(client):
    assert 'class="status-hero__affected"' not in client.get("/").data.decode()
    sid = db.create_service({"name": "Bazarr", "url": "http://bazarr.example",
                             "ignore_in_overall_status": 1})
    db.update_service_status_from_check(sid, "down", None)
    assert 'class="status-hero__affected"' not in client.get("/").data.decode()


def test_report_button_is_in_the_topbar(client):
    html = client.get("/").data.decode()
    assert 'class="btn secondary topbar__report"' in html
    assert html.index("topbar__report") < html.index('class="page-nav"')


def test_report_button_title_says_sign_in_when_login_is_required(client, monkeypatch):
    monkeypatch.setattr(app_module, "_report_login_required", lambda: True)
    assert "Sign in with your Jellyfin account to report a problem" in client.get("/").data.decode()


def test_footer_version_and_project_link_can_be_hidden(client):
    assert f"status-portal v{app_module.config.VERSION_DISPLAY}" in client.get("/").data.decode()
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/settings/general", data={})
    assert db.get_setting("show_public_version") == "0"
    html = client.get("/").data.decode()
    assert "status-portal v" not in html
    assert updater.REPO_URL not in html
    assert "RSS feed" in html and "Report a problem" in html
    client.post("/admin/settings/general", data={"show_public_version": "on"})
    assert updater.REPO_URL in client.get("/").data.decode()


def test_each_settings_form_writes_only_its_own_keys(client):
    """A checkbox absent from a POST reads as unchecked, so a form must never touch
    another form's settings - saving one section used to reset the other two."""
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    seeded = {
        "show_public_cpu": "1", "kiosk_enabled": "1", "media_requires_login": "1",
        "public_history_days": "30", "site_name": "Mine", "show_public_version": "1",
        "lowdisk_percent_threshold": "80", "highload_cpu_percent": "70",
        "status_history_retention_days": "45", "service_default_auto_incident": "1",
        "service_default_show_run_target_public": "1", "service_default_slow_threshold_ms": "1234",
        "admin_session_timeout_hours": "7",
    }
    public = {k for k in seeded if k in (
        "show_public_cpu", "kiosk_enabled", "media_requires_login", "public_history_days",
        "site_name", "show_public_version")}
    monitoring = {k for k in seeded if k not in public and k != "admin_session_timeout_hours"}
    security = {"admin_session_timeout_hours"}

    def reseed():
        for key, value in seeded.items():
            db.set_setting(key, value)

    for route, own in (("general", public), ("monitoring", monitoring), ("security", security)):
        reseed()
        assert client.post(f"/admin/settings/{route}", data={}).status_code == 302
        for key in set(seeded) - own:
            assert db.get_setting(key) == seeded[key], f"{route} form changed {key}"


def test_security_page_has_the_password_timeout_and_sign_out_controls(client):
    _login_admin(client)
    resp = client.get("/admin/security")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "<h1>Security</h1>" in body
    for needle in ("current_password", "admin_session_timeout_hours",
                   "Sign out all other sessions", "/admin/2fa"):
        assert needle in body
    # They left Settings.
    settings = client.get("/admin/settings").get_data(as_text=True)
    assert "current_password" not in settings and "admin_session_timeout_hours" not in settings


def test_the_security_page_changes_the_password(client):
    _login_admin(client)
    resp = client.post("/admin/security", data={"current_password": "testpass1234",
                                                 "new_password": "changed45678",
                                                 "confirm_password": "changed45678"})
    assert resp.status_code == 302
    assert check_password_hash(db.get_setting("admin_password_hash"), "changed45678")


def test_sign_out_all_other_sessions_keeps_only_this_one(client):
    _login_admin(client)
    thief = _copy_of_session_cookie(client)
    assert thief.get("/admin/services").status_code == 200
    assert client.post("/admin/security/sign-out-others").status_code == 302
    assert thief.get("/admin/services").status_code == 302
    assert client.get("/admin/services").status_code == 200


def test_sign_out_all_other_sessions_needs_a_2fa_code_when_enabled(client):
    _login_admin(client)
    secret = _enable_totp_directly()
    thief = _copy_of_session_cookie(client)
    client.post("/admin/security/sign-out-others", data={"totp_code": "000000"})
    assert thief.get("/admin/services").status_code == 200
    client.post("/admin/security/sign-out-others", data={"totp_code": pyotp.TOTP(secret).now()})
    assert thief.get("/admin/services").status_code == 302


def test_security_page_shows_both_api_keys_and_regenerates_them_in_place(client):
    _login_admin(client)
    db.set_setting(app_module.NOTIFY_API_KEY_SETTING, "n" * 48)
    db.set_setting(app_module.DEVICE_API_KEY_SETTING, "d" * 48)
    body = client.get("/admin/security").get_data(as_text=True)
    assert "n" * 48 in body and "d" * 48 in body

    for path, setting in (("/admin/notifications/api-key/regenerate", app_module.NOTIFY_API_KEY_SETTING),
                          ("/admin/device/key/regenerate", app_module.DEVICE_API_KEY_SETTING)):
        old = db.get_setting(setting)
        resp = client.post(path, data={"back": "security"})
        assert resp.headers["Location"].endswith("/admin/security#api-keys")
        assert db.get_setting(setting) != old
        # Without the hint it still returns to the page that owns the key.
        assert "/admin/security" not in client.post(path).headers["Location"]


def test_security_checks_flag_2fa_off_and_clear_when_on(client):
    _login_admin(client)
    assert "Two-factor authentication is off" in client.get("/admin/security").get_data(as_text=True)
    _enable_totp_directly()
    body = client.get("/admin/security").get_data(as_text=True)
    assert "Two-factor authentication is off" not in body
    assert "Nothing to flag" in body


def test_security_checks_flag_https_without_a_secure_cookie(client, monkeypatch):
    _login_admin(client)
    _enable_totp_directly()
    monkeypatch.setattr(app_module.config, "FORCE_HTTPS_COOKIES", False)
    plain = client.get("/admin/security").get_data(as_text=True)
    assert "not marked Secure" not in plain
    tunnelled = client.get("/admin/security", headers={"X-Forwarded-Proto": "https"}).get_data(as_text=True)
    assert "not marked Secure" in tunnelled
    monkeypatch.setattr(app_module.config, "FORCE_HTTPS_COOKIES", True)
    assert "not marked Secure" not in client.get(
        "/admin/security", headers={"X-Forwarded-Proto": "https"}).get_data(as_text=True)


def test_security_checks_flag_proxy_headers_without_behind_proxy(client, monkeypatch):
    _login_admin(client)
    monkeypatch.setattr(app_module.config, "BEHIND_PROXY", False)
    assert "PORTAL_BEHIND_PROXY" not in client.get("/admin/security").get_data(as_text=True)
    assert "PORTAL_BEHIND_PROXY" in client.get(
        "/admin/security", headers={"CF-Connecting-IP": "203.0.113.9"}).get_data(as_text=True)
    monkeypatch.setattr(app_module.config, "BEHIND_PROXY", True)
    assert "PORTAL_BEHIND_PROXY" not in client.get(
        "/admin/security", headers={"CF-Connecting-IP": "203.0.113.9"}).get_data(as_text=True)


def test_security_checks_flag_an_available_update(client, monkeypatch):
    _login_admin(client)
    monkeypatch.setitem(app_module.updater._update_cache, "result", {"update_available": True})
    assert "A newer version is available" in client.get("/admin/security").get_data(as_text=True)
    monkeypatch.setitem(app_module.updater._update_cache, "result", {"update_available": False})
    assert "A newer version is available" not in client.get("/admin/security").get_data(as_text=True)


def test_admin_nav_groups_and_the_updates_page_name(client):
    """The menu is grouped by intention and the old "About" page is named for what it
    does. Its h1, title and menu label must agree (CLAUDE.md), and the old URL stays."""
    _login(client)
    body = client.get("/admin/about").get_data(as_text=True)
    assert "<h1>Updates &amp; backups</h1>" in body
    assert "<title>Updates &amp; backups" in body or "Updates &amp; backups — Admin" in body
    assert ">About<" not in body
    groups = re.findall(r'admin-nav__group">([^<]+)<', body)
    assert groups == ["Status", "Public content", "Connections", "Notifications", "System"]
    # Two-factor pages keep Security highlighted instead of having their own entry.
    tfa = client.get("/admin/2fa").get_data(as_text=True)
    assert 'class="active">Security' in tfa


def test_admin_index_is_an_overview_not_a_redirect(client):
    _login(client)
    resp = client.get("/admin")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "<h1>Overview</h1>" in body and "Overview — Admin" in body
    assert "Every service is up" in body
    assert 'class="active">Overview' in body


def test_admin_overview_surfaces_what_needs_attention(client):
    sid = db.create_service({"name": "Plexish", "url": "http://x.example"})
    db.update_service_status_from_check(sid, "down", 0)
    db.create_incident({"title": "Outage", "service_id": sid, "status": "investigating",
                        "severity": "major", "message": "m"})
    db.enqueue_notification("u1", "x", "s", "b")
    conn = db.get_db()
    conn.execute("UPDATE notification_queue SET attempts=?", (db.MAX_NOTIFICATION_ATTEMPTS,))
    conn.commit()
    conn.close()
    iid = db.create_integration({"name": "Radarr", "kind": "arr", "base_url": "http://r.example",
                                 "api_key": "x", "enabled": 1})
    health_module._integration_status_cache[iid] = {
        "status": {"reachable": False, "version": None, "issues": []}, "checked_at": db.now_iso()}
    _login(client)
    body = client.get("/admin").get_data(as_text=True)
    assert "Down: Plexish" in body
    assert "1 open incident" in body
    assert "Unreachable: Radarr" in body
    assert "1 notification given up on" in body
    assert "No health-check cycle has finished yet" in body
    assert "Every service is up" not in body
    # Worst first: the down service precedes the warnings.
    assert body.index("Down: Plexish") < body.index("security check to look at")


def test_admin_overview_flags_a_silent_health_check_loop(client):
    old = (app_module.datetime.now(app_module.timezone.utc) - app_module.timedelta(hours=2)).isoformat()
    db.set_setting(health_module.LAST_HEALTH_CYCLE_SETTING, old)
    _login(client)
    assert "finished 120 minutes ago" in client.get("/admin").get_data(as_text=True)


def test_the_account_page_lists_only_the_visitors_own_requests(client, user_auth, monkeypatch):
    base = {"status": 2, "mediaStatus": 3, "request_status_key": "pending",
            "media_status_key": "processing", "request_status": "Pending approval",
            "media_status_label": "Processing", "media_type": "movie", "year": None}
    monkeypatch.setitem(app_module.integrations._media_cache, "user_requests", [
        dict(base, title="My Film", requested_by="adam", requested_by_jellyfin_id="u1"),
        dict(base, title="Someone Elses Film", requested_by="adam", requested_by_jellyfin_id="u2"),
    ])
    _sign_in(client, monkeypatch)
    body = client.get("/account").data.decode()
    assert "My Film" in body
    assert "Someone Elses Film" not in body
    assert "Pending approval" in body
    assert "not listed on this page yet" not in body


def _account_page_with_requests(client, monkeypatch, count):
    base = {"request_status_key": "pending", "media_status_key": "processing",
            "request_status": "Pending approval", "media_status_label": "Processing",
            "media_type": "movie", "year": None, "requested_by_jellyfin_id": "u1"}
    # Deliberately stored oldest first: the page must still put the newest on top.
    monkeypatch.setitem(app_module.integrations._media_cache, "user_requests", [
        dict(base, title=f"Film {i:02d}", requested_at=f"2026-01-{i + 1:02d}T10:00:00Z")
        for i in range(count)])
    _sign_in(client, monkeypatch)
    return client.get("/account").data.decode()


def test_the_account_page_has_no_fold_up_to_the_limit(client, user_auth, monkeypatch):
    from routes.account import ACCOUNT_REQUESTS_VISIBLE
    body = _account_page_with_requests(client, monkeypatch, ACCOUNT_REQUESTS_VISIBLE)
    assert body.count('class="media-row"') == ACCOUNT_REQUESTS_VISIBLE
    assert "<details" not in body


def test_the_account_page_folds_older_requests_into_a_details(client, user_auth, monkeypatch):
    from routes.account import ACCOUNT_REQUESTS_VISIBLE
    total = ACCOUNT_REQUESTS_VISIBLE + 23
    body = _account_page_with_requests(client, monkeypatch, total)
    head, _, folded = body.partition('<details class="media-more">')
    assert folded
    assert head.count('class="media-row"') == ACCOUNT_REQUESTS_VISIBLE
    inside = folded.partition("</details>")[0]
    assert inside.count('class="media-row"') == 23
    assert "Show 23 older requests" in inside
    # Newest first: the last-created film leads, the oldest is inside the fold.
    assert head.index(f"Film {total - 1:02d}") < head.index(f"Film {total - 2:02d}")
    assert "Film 00" in inside and "Film 00" not in head


def test_an_anonymous_visitor_reading_public_pages_gets_no_cookie(client, isolated_db, user_auth):
    """Rendering the CSRF token creates a session, so it used to hand every reader of
    the status page (every bot, every uptime probe) a cookie - which also made the page
    uncacheable. A page with no POST form, read by someone with no session, has no
    token to render."""
    db.set_setting("show_public_cpu", "1")
    for path in ("/", "/server", "/info", "/?fragment=1", "/nope-404"):
        resp = client.get(path)
        assert "Set-Cookie" not in resp.headers, path
        assert b'name="csrf-token"' not in resp.data, path


def test_the_csrf_token_still_reaches_every_page_with_a_form(isolated_db, user_auth, monkeypatch):
    """With the real check on: the visitor sign-in form, the report form (anonymous and
    signed in), and every admin page still carry a token that _check_csrf accepts."""
    monkeypatch.setitem(app_module.app.config, "TESTING", False)
    _auth_returns(monkeypatch, {"ok": True, "user": {"id": "u1", "name": "adam",
                                                      "is_administrator": False,
                                                      "is_disabled": False}})
    sid = db.list_services()[0]["id"]
    with app_module.app.test_client() as c:
        # Anonymous report (allowed here): the form renders a token even though the
        # anonymous POST doesn't need one.
        db.set_setting("report_requires_login", "0")
        _extract_csrf_token(c.get("/report").data)
        token = _extract_csrf_token(c.get("/login").data)
        resp = c.post("/login", data={"username": "adam", "password": "pw", "csrf_token": token})
        assert resp.status_code == 302
        # Signed in, the report form is protected - and its page carries the token.
        token = _extract_csrf_token(c.get("/report").data)
        resp = c.post("/report", data={"service_id": sid, "description": "Buffering a lot",
                                       "csrf_token": token})
        assert resp.status_code != 400
        # A signed-in visitor keeps the token on pages without a form (theme sync).
        assert _extract_csrf_token(c.get("/").data) == token

    with app_module.app.test_client() as c:
        token = _extract_csrf_token(c.get("/admin/login").data)
        resp = c.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234",
                                            "csrf_token": token})
        assert resp.status_code == 302
        for _template, endpoint, _label in admin_search.PAGES:
            with app_module.app.test_request_context():
                path = app_module.url_for(endpoint)
            page = c.get(path)
            assert page.status_code == 200, path
            token = _extract_csrf_token(page.data)
            with c.session_transaction() as sess:
                assert token == sess["csrf_token"], path
        resp = c.post("/admin/settings/general", data={"site_name": "Renamed",
                                                       "csrf_token": token})
        assert resp.status_code == 302
    assert db.get_setting("site_name") == "Renamed"


def test_an_anonymous_public_page_is_publicly_cacheable_for_a_short_while(client, isolated_db):
    """No cookie in, none out: a browser or Cloudflare may keep the page briefly, which
    is what lets the status page answer while the server itself is down."""
    db.set_setting("show_public_cpu", "1")
    for path in ("/", "/server", "/info", "/?fragment=1"):
        resp = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200, path
        assert resp.headers["Cache-Control"] == "public, max-age=15", path
        assert "Cookie" in resp.headers["Vary"] and "Accept-Encoding" in resp.headers["Vary"], path
    etag = client.get("/?fragment=1").headers["ETag"]
    again = client.get("/?fragment=1", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.headers["Cache-Control"] == "public, max-age=15"


def test_a_page_rendered_for_someone_with_a_session_is_never_public(client, isolated_db,
                                                                    user_auth, monkeypatch):
    """A signed-in visitor's page carries their name and a CSRF token; it must never be
    stored by a shared cache. Same for an admin reading the public page, and for any
    request that merely carries a session cookie."""
    paths = ("/", "/server", "/info", "/?fragment=1")
    with app_module.app.test_client() as c:
        c.set_cookie("session", "anything")
        for path in paths:
            cache_control = c.get(path).headers["Cache-Control"]
            assert "public" not in cache_control and "no-cache" in cache_control, path
    _sign_in(client, monkeypatch)
    for path in paths:
        resp = client.get(path)
        assert "public" not in resp.headers["Cache-Control"], path
        assert resp.headers["Cache-Control"] == "private, no-cache", path
    with app_module.app.test_client() as c:
        _login(c)
        assert c.get("/").headers["Cache-Control"] == "private, no-cache"


def test_a_response_that_starts_a_session_is_never_public(client, isolated_db):
    """A page that sets the cookie itself (here a flash message on an otherwise
    anonymous request) must not be cached with that Set-Cookie attached."""
    with app_module.app.test_request_context("/"):
        app_module.flash("hello")
        resp = app_module.app.make_response("<p>x</p>")
        app_module._apply_cache_policy(resp)
        assert resp.headers["Cache-Control"] == "private, no-cache"


def test_forms_and_per_visitor_paths_are_never_cached(client, isolated_db, user_auth):
    db.set_setting("report_requires_login", "0")
    for path in ("/login", "/report", "/search", "/admin/login"):
        assert client.get(path).headers.get("Cache-Control") == "no-store", path


def test_new_installs_keep_two_weeks_of_check_results(isolated_db):
    assert app_module.DEFAULT_HISTORY_RETENTION_DAYS == 14
    assert app_module._history_retention_days() == 14


# ---------- 90-day strip on the public cards ----------
def _strip_for(sid):
    app_module._uptime_strip_cache["fetched_at"] = 0.0
    return app_module._cached_uptime_strips()[sid]


def _daily(sid, day, checks, down=0, maintenance=0):
    conn = db.get_db()
    with conn:
        conn.execute("""INSERT INTO status_daily (service_id, day, checks, down_checks,
                        maintenance_checks, response_samples) VALUES (?, ?, ?, ?, ?, 0)""",
                     (sid, day, checks, down, maintenance))
    conn.close()


def test_strip_has_one_bar_per_day_with_gaps_as_no_data(isolated_db):
    sid = db.create_service({"name": "S", "url": ""})
    today = datetime.now(timezone.utc).date()
    _daily(sid, today.isoformat(), 10)
    _daily(sid, (today - timedelta(days=1)).isoformat(), 100, down=2)
    _daily(sid, (today - timedelta(days=2)).isoformat(), 10, down=5)
    _daily(sid, (today - timedelta(days=3)).isoformat(), 4, maintenance=4)
    _daily(sid, (today - timedelta(days=100)).isoformat(), 10)      # outside the window
    strip = _strip_for(sid)
    assert len(strip) == 90
    assert strip[-1]["day"] == today.isoformat()
    css = [d["css"] for d in strip[::-1][:6]]
    assert css == ["ok", "warn", "crit", "maint", "nodata", "nodata"]
    assert strip[-2]["label"].endswith("98.0% uptime")


def test_strip_is_absent_for_a_service_without_history(isolated_db):
    sid = db.create_service({"name": "Unchecked", "url": ""})
    assert sid not in app_module._cached_uptime_strips()


def test_public_card_shows_the_percentage_and_a_focusable_strip(client):
    sid = db.create_service({"name": "Svc", "url": ""})
    _daily(sid, datetime.now(timezone.utc).date().isoformat(), 10, down=1)
    html = client.get("/").get_data(as_text=True)
    assert "90.0% uptime" in html
    assert html.count('class="uptime-strip__day') == 90
    assert 'class="uptime-strip" role="group" tabindex="0"' in html


def test_the_strip_markup_is_built_once_per_cache_refresh(client, monkeypatch):
    """Audit #P1: rendering 90 spans per service in Jinja on every request was most of
    the public page's server time. The bars are now built when the cache refreshes, and
    a second page load inside the TTL reuses the same string."""
    sid = db.create_service({"name": "Svc", "url": ""})
    _daily(sid, datetime.now(timezone.utc).date().isoformat(), 10, down=1)
    builds = []
    real = app_module._uptime_strip_markup
    monkeypatch.setattr(app_module, "_uptime_strip_markup",
                        lambda strip: builds.append(1) or real(strip))
    first = client.get("/").get_data(as_text=True)
    second = client.get("/").get_data(as_text=True)
    assert first.count('class="uptime-strip__day') == second.count('class="uptime-strip__day') == 90
    assert len(builds) == 1


def test_each_bar_carries_its_label_once_in_its_title(client):
    """The readout script reads `title`; a second copy in data-label was a quarter of
    the page's bytes."""
    sid = db.create_service({"name": "Svc", "url": ""})
    today = datetime.now(timezone.utc).date().isoformat()
    _daily(sid, today, 10, down=1)
    html = client.get("/").get_data(as_text=True)
    assert f'title="{today}: 90.0% uptime"' in html
    strip = html[html.index('class="uptime-strip"'):]
    strip = strip[:strip.index("</div>")]
    assert "data-label" not in strip


def test_api_status_does_not_publish_the_strip(client):
    sid = db.create_service({"name": "Svc", "url": ""})
    _daily(sid, datetime.now(timezone.utc).date().isoformat(), 10)
    svc = next(s for s in client.get("/api/status").get_json()["services"] if s["id"] == sid)
    assert "uptime_strip" not in svc


def test_the_health_loop_logs_its_start_once_not_every_cycle(isolated_db, monkeypatch, caplog):
    """Normal operation logs nothing else, so this line is how app.log shows the loop is
    running after an update. Two cycles, one line."""
    class Stop(Exception):
        pass

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise Stop

    monkeypatch.setattr(health_module, "_process_maintenance_and_notify", lambda: None)
    monkeypatch.setattr(health_module, "_refresh_integration_cache", lambda: None)
    monkeypatch.setattr(health_module, "_check_low_disk_space", lambda snapshot: None)
    monkeypatch.setattr(health_module.monitoring, "get_resource_snapshot", lambda: {})
    monkeypatch.setattr(health_module, "_finish_health_cycle", lambda: None)
    monkeypatch.setattr(health_module.db, "list_services", lambda: [])
    monkeypatch.setattr(health_module.time, "sleep", fake_sleep)
    monkeypatch.setattr(health_module.config, "CHECK_INTERVAL_SECONDS", 45)
    with caplog.at_level("INFO", logger=health_module.__name__):
        with pytest.raises(Stop):
            health_module.run_health_checks()
    started = [r for r in caplog.records if "health-check loop started" in r.getMessage()]
    assert len(started) == 1
    assert started[0].levelname == "INFO"
    assert started[0].getMessage() == "health-check loop started, interval 45 s"
