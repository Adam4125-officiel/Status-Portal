import config
import db
import notifications


def _no_email(monkeypatch):
    """Every pre-existing test here asserts on requests.post call counts, which say
    nothing about email - but a developer machine with SMTP set in its .env would still
    make notify() try to send one. Pinned off explicitly so these tests assert the same
    thing everywhere."""
    monkeypatch.setattr(config, "SMTP_HOST", "")
    monkeypatch.setattr(config, "SMTP_FROM", "")
    monkeypatch.setattr(config, "SMTP_TO", "")


def test_notify_does_nothing_when_unconfigured(monkeypatch):
    _no_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "")
    monkeypatch.setattr(config, "NTFY_URL", "")
    calls = []
    monkeypatch.setattr(notifications.requests, "post", lambda *a, **k: calls.append((a, k)))
    notifications.notify("Title", "Message")
    assert calls == []


def test_notify_sends_discord_payload(monkeypatch):
    _no_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    monkeypatch.setattr(config, "NTFY_URL", "")
    calls = []
    monkeypatch.setattr(notifications.requests, "post", lambda *a, **k: calls.append((a, k)))
    notifications.notify("Incident opened", "Jellyfin is unreachable.")
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == "https://discord.example/webhook"
    embed = kwargs["json"]["embeds"][0]
    assert "Incident opened" in embed["title"]
    assert "Jellyfin is unreachable." in embed["description"]


def test_notify_sends_ntfy_payload(monkeypatch):
    _no_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "")
    monkeypatch.setattr(config, "NTFY_URL", "https://ntfy.sh/my-topic")
    calls = []
    monkeypatch.setattr(notifications.requests, "post", lambda *a, **k: calls.append((a, k)))
    notifications.notify("Incident resolved", "Jellyfin has recovered.")
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0] == "https://ntfy.sh/my-topic"
    assert kwargs["headers"]["Title"] == "Incident resolved"
    assert b"Jellyfin has recovered." in kwargs["data"]


def test_ntfy_priority_and_tags_follow_the_kind(isolated_db):
    down, _ = notifications.ntfy_request("Jellyfin is down", "x", kind="down")
    up, _ = notifications.ntfy_request("Jellyfin has recovered", "x", kind="recovered")
    assert int(down["Priority"]) > int(up["Priority"])
    assert down["Tags"] == "rotating_light"


def test_ntfy_keeps_a_non_ascii_title_in_the_body(isolated_db):
    """ntfy wants RFC 2047 for non-ASCII headers; a raw one raises before sending."""
    headers, body = notifications.ntfy_request("Médiathèque 🎬 is down", "**gone**")
    assert "Title" not in headers
    assert body.splitlines()[0] == "Médiathèque 🎬 is down" and "**" not in body


def test_ntfy_click_opens_the_portal_when_its_address_is_known(isolated_db):
    headers, _ = notifications.ntfy_request("t", "m", action=("Open", "/"))
    assert "Click" not in headers
    db.set_setting("public_url", "https://status.example")
    headers, body = notifications.ntfy_request("t", "m", action=("Open", "/"),
                                               facts=[("Service", "Jellyfin")])
    assert headers["Click"] == "https://status.example/" and "Service: Jellyfin" in body


def test_notify_swallows_exceptions(monkeypatch):
    _no_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    monkeypatch.setattr(config, "NTFY_URL", "https://ntfy.sh/my-topic")

    def _boom(*a, **k):
        raise ConnectionError("nope")

    monkeypatch.setattr(notifications.requests, "post", _boom)
    notifications.notify("Title", "Message")  # must not raise


# ---------------------------------------------------------------------------
# Email - the third channel
# ---------------------------------------------------------------------------
import email as email_mod
import socket
import threading

import pytest


def _configure_email(monkeypatch, **overrides):
    values = {"SMTP_HOST": "smtp.example", "SMTP_PORT": 587, "SMTP_USERNAME": "",
              "SMTP_PASSWORD": "", "SMTP_FROM": "portal@example.com",
              "SMTP_TO": "admin@example.com", "SMTP_SECURITY": "starttls",
              "SMTP_TIMEOUT_SECONDS": 10, "SMTP_VERIFY_TLS": True}
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setattr(config, key, value)


class _FakeSMTP:
    """Records the conversation instead of having one."""
    instances = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.started_tls = False
        self.login_args = None
        self.sent = []
        _FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.started_tls = True
        self.context = context

    def login(self, username, password):
        self.login_args = (username, password)

    def send_message(self, message):
        self.sent.append(message)


@pytest.fixture(autouse=True)
def _reset_fake_smtp():
    _FakeSMTP.instances = []


def test_email_is_not_configured_until_host_from_and_to_are_all_set(monkeypatch):
    """A half-filled block counts as "not set up", so the admin page says so instead of
    the log filling with the same error on every service blip."""
    _configure_email(monkeypatch, SMTP_TO="")
    assert notifications.email_configured() is False
    _configure_email(monkeypatch, SMTP_FROM="")
    assert notifications.email_configured() is False
    _configure_email(monkeypatch)
    assert notifications.email_configured() is True


def test_recipients_tolerate_stray_commas_and_spaces(monkeypatch):
    _configure_email(monkeypatch, SMTP_TO=" a@example.com , b@example.com ,")
    assert notifications.email_recipients() == ["a@example.com", "b@example.com"]


def test_notify_sends_email_alongside_the_other_channels(monkeypatch):
    _configure_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "")
    monkeypatch.setattr(config, "NTFY_URL", "")
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.notify("Incident opened", "Jellyfin is unreachable.")
    assert len(_FakeSMTP.instances) == 1
    sent = _FakeSMTP.instances[0].sent[0]
    assert sent["Subject"] == "Incident opened"
    assert sent["To"] == "admin@example.com"


def test_starttls_is_used_for_the_default_security_mode(monkeypatch):
    _configure_email(monkeypatch)
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m")
    assert _FakeSMTP.instances[0].started_tls is True


def test_an_unrecognised_security_mode_upgrades_rather_than_downgrades(monkeypatch):
    """Failing to connect is a far better outcome than quietly sending credentials in
    the clear because someone typo'd the setting."""
    _configure_email(monkeypatch, SMTP_SECURITY="startls")
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m")
    assert _FakeSMTP.instances[0].started_tls is True


def test_security_none_sends_without_tls(monkeypatch):
    _configure_email(monkeypatch, SMTP_SECURITY="none")
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m")
    assert _FakeSMTP.instances[0].started_tls is False


def test_ssl_mode_uses_an_implicitly_encrypted_connection(monkeypatch):
    _configure_email(monkeypatch, SMTP_SECURITY="ssl", SMTP_PORT=465)
    monkeypatch.setattr(notifications.smtplib, "SMTP_SSL", _FakeSMTP)
    notifications.send_email("s", "m")
    assert _FakeSMTP.instances[0].port == 465


def test_login_is_skipped_when_no_username_is_configured(monkeypatch):
    """A relay on the same machine typically wants no authentication at all, and
    calling login() against one is an error rather than a no-op."""
    _configure_email(monkeypatch, SMTP_USERNAME="")
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m")
    assert _FakeSMTP.instances[0].login_args is None


def test_login_happens_when_a_username_is_configured(monkeypatch):
    _configure_email(monkeypatch, SMTP_USERNAME="me", SMTP_PASSWORD="secret")
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m")
    assert _FakeSMTP.instances[0].login_args == ("me", "secret")


def test_a_failing_smtp_server_never_raises(monkeypatch):
    """Same contract as every other channel: a notification failing must not break the
    health check or the admin action that triggered it."""
    _configure_email(monkeypatch)

    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(notifications.smtplib, "SMTP", boom)
    assert notifications.send_email("s", "m") is False
    notifications.notify("Title", "Message")  # must not raise either


def test_recipients_can_be_overridden_for_per_user_mail(monkeypatch):
    """The parameter exists so per-user notifications can reuse this without going
    anywhere near PORTAL_SMTP_TO, which is the admin alert list."""
    _configure_email(monkeypatch)
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m", recipients=["someone@else.example"])
    assert _FakeSMTP.instances[0].sent[0]["To"] == "someone@else.example"


# ---------------------------------------------------------------------------
# The message itself
# ---------------------------------------------------------------------------
def test_the_email_offers_plain_text_and_html(monkeypatch):
    _configure_email(monkeypatch)
    message = notifications.build_email("Incident opened", "Jellyfin is down.",
                                         ["admin@example.com"])
    types = [part.get_content_type() for part in message.walk()]
    assert "text/plain" in types and "text/html" in types


def test_html_is_the_preferred_alternative(monkeypatch):
    """In multipart/alternative the *last* part is the preferred one, so plain text has
    to be set first for this to be the right way round."""
    _configure_email(monkeypatch)
    message = notifications.build_email("s", "m", ["admin@example.com"])
    parts = [p for p in message.walk() if p.get_content_type() in ("text/plain", "text/html")]
    assert [p.get_content_type() for p in parts] == ["text/plain", "text/html"]


def test_the_html_body_escapes_its_inputs(monkeypatch):
    """A service name is admin-controlled, but an email body is still never a place to
    interpolate an unescaped string - and integration-derived names reach these
    messages too."""
    _configure_email(monkeypatch)
    message = notifications.build_email("<script>alert(1)</script>",
                                         "<img src=x onerror=alert(2)>",
                                         ["admin@example.com"])
    html_part = [p for p in message.walk() if p.get_content_type() == "text/html"][0]
    body = html_part.get_content()
    assert "<script>" not in body and "<img" not in body
    assert "&lt;script&gt;" in body


def _html_part(message):
    return [p for p in message.walk() if p.get_content_type() == "text/html"][0].get_content()


def _text_part(message):
    return [p for p in message.walk() if p.get_content_type() == "text/plain"][0].get_content()


def test_the_email_has_date_and_a_message_id_from_the_senders_domain(monkeypatch):
    """Nothing else adds them - smtplib sends exactly the headers it's given - and
    their absence counts against the message with spam filters."""
    _configure_email(monkeypatch, SMTP_FROM="Status <alerts@status.example>")
    message = notifications.build_email("s", "m", ["a@example.com"])
    assert message["Date"]
    assert message["Message-ID"].startswith("<") and message["Message-ID"].endswith("@status.example>")


def test_the_body_is_markdown_in_both_parts(monkeypatch):
    _configure_email(monkeypatch)
    message = notifications.build_email("s", "> [!WARNING]\n> **careful** now", ["a@example.com"])
    assert "<strong" in _html_part(message) and "#d97706" in _html_part(message)
    text = _text_part(message)
    assert "WARNING:" in text and "careful now" in text and "**" not in text


def test_the_kind_colours_the_email(monkeypatch):
    _configure_email(monkeypatch)
    down = _html_part(notifications.build_email("s", "m", ["a@example.com"], kind="down"))
    up = _html_part(notifications.build_email("s", "m", ["a@example.com"], kind="recovered"))
    assert "#e5484d" in down and "#2fb67c" in up


def test_the_button_needs_the_public_address(isolated_db, monkeypatch):
    _configure_email(monkeypatch)
    action = ("Open the status page", "/")
    without = notifications.build_email("s", "m", ["a@example.com"], action=action)
    assert "Open the status page" not in _html_part(without)
    db.set_setting("public_url", "https://status.example")
    with_url = notifications.build_email("s", "m", ["a@example.com"], action=action)
    assert 'href="https://status.example/"' in _html_part(with_url)
    assert "Open the status page: https://status.example/" in _text_part(with_url)


def test_the_footer_says_why_the_email_arrived(monkeypatch):
    _configure_email(monkeypatch)
    admin = _text_part(notifications.build_email("s", "m", ["a@example.com"], audience="admin"))
    user = _text_part(notifications.build_email("s", "m", ["a@example.com"], audience="user"))
    direct = _text_part(notifications.build_email("s", "m", ["a@example.com"], audience="direct"))
    assert "admin alert list" in admin
    assert "notification settings" in user
    assert "Sent to you by the admin" in direct


def test_the_email_never_references_anything_remote(isolated_db, monkeypatch):
    """No images and no web fonts: the portal is often behind Cloudflare Access, and a
    remote resource in an email is also a read receipt."""
    _configure_email(monkeypatch)
    db.set_setting("public_url", "https://status.example")
    body = _html_part(notifications.build_email(
        "s", "![logo](https://status.example/logo.png) [x](/account)", ["a@example.com"],
        action=("Open", "/")))
    assert "<img" not in body and "@import" not in body and "src=" not in body


def test_send_email_footer_follows_who_it_was_sent_to(monkeypatch):
    _configure_email(monkeypatch)
    monkeypatch.setattr(notifications, "_smtp_connection", lambda: _FakeSMTP("h", 1))
    _FakeSMTP.instances.clear()
    notifications.send_email("s", "m")
    notifications.send_email("s", "m", recipients=["someone@example.com"])
    texts = [_text_part(m) for inst in _FakeSMTP.instances for m in inst.sent]
    assert "admin alert list" in texts[0] and "notification settings" in texts[1]


# ---------------------------------------------------------------------------
# Against a real SMTP conversation, not a fake object
# ---------------------------------------------------------------------------
class _TinySMTPServer(threading.Thread):
    """Speaks just enough SMTP to accept one message, so the actual smtplib
    conversation is exercised rather than mocked away. No TLS - the point here is the
    protocol flow and the bytes that arrive, not the crypto."""
    daemon = True

    def __init__(self):
        super().__init__()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.received = None

    def run(self):
        conn, _ = self.sock.accept()
        with conn, conn.makefile("rwb") as stream:
            def reply(text):
                conn.sendall(text.encode() + b"\r\n")
            reply("220 tiny ESMTP")
            data_mode, body = False, []
            while True:
                line = stream.readline()
                if not line:
                    break
                if data_mode:
                    if line.strip() == b".":
                        data_mode = False
                        self.received = b"".join(body).decode("utf-8", "replace")
                        reply("250 OK")
                    else:
                        body.append(line)
                    continue
                command = line.decode("utf-8", "replace").strip().upper()
                if command.startswith(("EHLO", "HELO")):
                    reply("250-tiny")
                    reply("250 HELP")
                elif command.startswith(("MAIL", "RCPT")):
                    reply("250 OK")
                elif command.startswith("DATA"):
                    reply("354 send it")
                    data_mode = True
                elif command.startswith("QUIT"):
                    reply("221 bye")
                    break
                else:
                    reply("250 OK")
        self.sock.close()


def test_a_real_smtp_conversation_delivers_the_message(monkeypatch):
    """The stand-in-server test. Everything above mocks smtplib away; this one actually
    connects, talks SMTP and inspects the bytes that arrived - which is what would catch
    a malformed header or a body that never got encoded."""
    server = _TinySMTPServer()
    server.start()
    _configure_email(monkeypatch, SMTP_HOST="127.0.0.1", SMTP_PORT=server.port,
                     SMTP_SECURITY="none", SMTP_TO="admin@example.com")
    assert notifications.send_email("Incident opened", "Jellyfin is unreachable.") is True
    server.join(timeout=5)

    assert server.received is not None
    parsed = email_mod.message_from_string(server.received)
    assert parsed["Subject"] == "Incident opened"
    assert parsed["From"] == "portal@example.com"
    assert parsed["To"] == "admin@example.com"
    bodies = [p.get_payload(decode=True).decode() for p in parsed.walk()
              if p.get_content_type() in ("text/plain", "text/html")]
    assert any("Jellyfin is unreachable." in b for b in bodies)
    assert any('<h1 class="em-title"' in b for b in bodies)
    assert parsed["Date"] and parsed["Message-ID"].endswith("@example.com>")


# ---------------------------------------------------------------------------
# Recipients are a database setting, not an env var
# ---------------------------------------------------------------------------
import db as db_module


def test_the_stored_recipient_list_wins_over_the_env_var(isolated_db, monkeypatch):
    _configure_email(monkeypatch, SMTP_TO="from-env@example.invalid")
    db_module.set_setting(notifications.RECIPIENTS_SETTING, "from-db@example.invalid")
    assert notifications.email_recipients() == ["from-db@example.invalid"]


def test_the_env_var_still_works_for_an_install_that_predates_this(isolated_db, monkeypatch):
    """Moving a setting must not silently switch off notifications for someone who
    configured it the old way and hasn't opened the admin page since."""
    _configure_email(monkeypatch, SMTP_TO="legacy@example.invalid")
    assert notifications.email_recipients() == ["legacy@example.invalid"]


def test_an_unreadable_database_never_breaks_notify(monkeypatch):
    """notify() runs on the background health-check thread and is documented as never
    raising. Reading a setting is a new way for that to happen, so it has to fall back
    rather than propagate."""
    _configure_email(monkeypatch, SMTP_TO="fallback@example.invalid")

    def boom(*a, **k):
        raise RuntimeError("no database")

    monkeypatch.setattr(notifications.db, "get_setting", boom)
    assert notifications.email_recipients() == ["fallback@example.invalid"]
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.notify("Title", "Message")  # must not raise


@pytest.mark.parametrize("raw, expected", [
    ("a@x.invalid,b@x.invalid", "a@x.invalid, b@x.invalid"),
    ("a@x.invalid\nb@x.invalid", "a@x.invalid, b@x.invalid"),
    ("  a@x.invalid ,, ", "a@x.invalid"),
])
def test_recipient_input_is_normalised_like_the_discord_id_lists(raw, expected):
    assert notifications.normalize_recipients(raw) == expected


def test_the_admin_page_saves_recipients(client, isolated_db):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    client.post("/admin/notifications",
                 data={"recipients": "one@example.invalid\ntwo@example.invalid"},
                 follow_redirects=True)
    assert db_module.get_setting(notifications.RECIPIENTS_SETTING) == \
        "one@example.invalid, two@example.invalid"



# ---------------------------------------------------------------------------
# A recipient that isn't an address must never reach the SMTP server
# ---------------------------------------------------------------------------
def test_send_email_refuses_a_recipient_that_is_not_an_address(monkeypatch, caplog):
    """Seerr reports a Jellyfin-imported user's *username* in its email field when that
    account has no email of its own, and this portal mirrored it verbatim - so a bare
    "zellowz_" was handed to Gmail, which answered "553 not a valid RFC 5321 address"
    once per notification, forever. Reported 2026-09-05.

    Refusing here, rather than only at the sources, is what also covers the admin
    recipient list - free text an admin can typo into."""
    _configure_email(monkeypatch)
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)

    with caplog.at_level("WARNING"):
        ok = notifications.send_email("Subject", "Body", recipients=["zellowz_"])

    assert ok is False
    assert _FakeSMTP.instances == []          # never even connected
    assert "zellowz_" in caplog.text          # and the log names what it refused


def test_send_email_still_sends_to_the_valid_half_of_a_mixed_list(monkeypatch, caplog):
    """One bad address on the admin alert list must not silence the others."""
    _configure_email(monkeypatch)
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)

    with caplog.at_level("WARNING"):
        ok = notifications.send_email("Subject", "Body",
                                       recipients=["saint boboniolo", "real@example.com"])

    assert ok is True
    assert _FakeSMTP.instances[0].sent[0]["To"] == "real@example.com"
    assert "saint boboniolo" in caplog.text


def test_a_webhook_post_can_refuse_to_ping_anyone(monkeypatch):
    """The public report form forwards a stranger's text into the admin's channel;
    "@everyone" in it must not ping the whole server."""
    _no_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    monkeypatch.setattr(config, "NTFY_URL", "")
    calls = []
    monkeypatch.setattr(notifications.requests, "post", lambda *a, **k: calls.append(k))
    notifications.notify("Problem reported", "@everyone look", allow_mentions=False)
    assert calls[0]["json"]["allowed_mentions"] == {"parse": []}


def test_every_other_webhook_post_is_unchanged(monkeypatch):
    """Only the report path opts out; the default payload has no allowed_mentions."""
    _no_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    monkeypatch.setattr(config, "NTFY_URL", "")
    calls = []
    monkeypatch.setattr(notifications.requests, "post", lambda *a, **k: calls.append(k))
    notifications.notify("Incident opened", "Jellyfin is down")
    assert set(calls[0]["json"]) == {"embeds"}


def test_webhook_alerts_are_coloured_embeds_with_facts(isolated_db, monkeypatch):
    _no_email(monkeypatch)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.example/webhook")
    monkeypatch.setattr(config, "NTFY_URL", "")
    db.set_setting("public_url", "https://status.example")
    calls = []
    monkeypatch.setattr(notifications.requests, "post", lambda *a, **k: calls.append(k))
    notifications.notify("Jellyfin is down", "**Jellyfin** is unreachable.", kind="down",
                         facts=[("Service", "Jellyfin")])
    embed = calls[0]["json"]["embeds"][0]
    assert embed["color"] == 0xED4245 and embed["title"] == "🔴 Jellyfin is down"
    assert embed["description"] == "**Jellyfin** is unreachable."
    assert embed["fields"] == [{"name": "Service", "value": "Jellyfin", "inline": True}]
    assert embed["url"] == "https://status.example/"


def test_starttls_verifies_certificate_and_hostname_by_default(monkeypatch):
    _configure_email(monkeypatch, SMTP_SECURITY="starttls")
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m")
    ctx = _FakeSMTP.instances[0].context
    assert ctx.verify_mode == notifications.ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_ssl_mode_verifies_certificate_by_default(monkeypatch):
    _configure_email(monkeypatch, SMTP_SECURITY="ssl", SMTP_PORT=465)
    monkeypatch.setattr(notifications.smtplib, "SMTP_SSL", _FakeSMTP)
    notifications.send_email("s", "m")
    ctx = _FakeSMTP.instances[0].context
    assert ctx.verify_mode == notifications.ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_verify_tls_false_disables_verification_explicitly(monkeypatch):
    _configure_email(monkeypatch, SMTP_VERIFY_TLS=False)
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)
    notifications.send_email("s", "m")
    ctx = _FakeSMTP.instances[0].context
    assert ctx.verify_mode == notifications.ssl.CERT_NONE
    assert ctx.check_hostname is False


def test_build_email_flattens_line_breaks_in_subject():
    msg = notifications.build_email("line one\r\nBcc: x@evil.example\nline two", "m", ["a@example.com"])
    assert "\n" not in msg["Subject"] and "\r" not in msg["Subject"]
    assert msg["Subject"] == "line one Bcc: x@evil.example line two"
