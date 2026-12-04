"""The "Preview" buttons under every Markdown message box, and the page that previews
every email and Discord message. Previews must come from the same code as the real
send - these check the answers carry that code's fingerprints."""
import pytest

import db


def _login(client):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})


def _preview(client, **data):
    return client.post("/admin/preview", data=data)


def test_preview_needs_an_admin(client):
    resp = _preview(client, context="announcement", target="page", text="hi")
    assert resp.status_code == 302 and "/admin/login" in resp.headers["Location"]


def test_page_preview_of_an_announcement_is_the_public_card(client):
    _login(client)
    resp = _preview(client, context="announcement", target="page", title="Downtime", tone="warning",
                    text="> [!WARNING]\n> soon\n\n<script>alert(1)</script>")
    html = resp.get_json()["html"]
    assert 'class="announcement warning"' in html and "Downtime" in html
    assert "md-alert--warning" in html
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_email_preview_is_the_real_email(client):
    _login(client)
    data = _preview(client, context="announcement", target="email", title="Downtime",
                    tone="critical", text="**soon**").get_json()
    assert data["email"].startswith("<!DOCTYPE html>")
    assert "#e5484d" in data["email"]  # critical tone colours it red, as the real send does
    assert "public address" in data["note"]  # no public address yet: no button, and it says why
    db.set_setting("public_url", "https://status.example")
    data = _preview(client, context="announcement", target="email", title="T", text="x").get_json()
    assert data["note"] == "" and "https://status.example/" in data["email"]


def test_discord_preview_of_an_incident_update_is_the_webhook_embed(client):
    _login(client)
    html = _preview(client, context="incident_update", target="discord", title="Sonarr down",
                    status="resolved", text="Back up.").get_json()["html"]
    assert "Incident update — resolved" in html and "#3ba55c" in html  # resolved = green


def test_direct_message_preview_is_a_dm_not_an_embed(client):
    _login(client)
    html = _preview(client, context="direct", target="discord", text="**hi**").get_json()["html"]
    assert "discord-preview__text" in html and "discord-embed" not in html
    assert "<strong>hi</strong>" in html


@pytest.mark.parametrize("data", [
    dict(context="nope", target="page", text="x"),
    dict(context="info", target="email", text="x"),  # the info page is never emailed
    dict(context="announcement", target="page", text="   "),
])
def test_previews_refuse_what_they_cant_honestly_show(client, data):
    _login(client)
    assert _preview(client, **data).status_code == 400


def test_every_message_box_has_the_tools(client):
    """Formatting help + previews next to each box whose text is Markdown."""
    _login(client)
    for path in ("/admin/announcements/new", "/admin/incidents/new", "/admin/maintenance/new",
                 "/admin/info"):
        html = client.get(path).data.decode()
        assert 'class="md-tools"' in html, path
        assert "wiki/Writing-messages" in html, path
    db.create_incident({"title": "Outage", "status": "investigating"})
    iid = db.list_incidents()[0]["id"]
    html = client.get(f"/admin/incidents/{iid}/edit").data.decode()
    assert html.count('class="md-tools"') == 2  # description and "Post an update"


def test_the_notifications_preview_page_shows_every_kind(client):
    _login(client)
    html = client.get("/admin/notifications/preview").data.decode()
    assert html.count("<iframe") >= 8
    assert "discord-embed" in html and "No public address is set" in html
    assert 'sandbox=""' in html  # the email documents can't run anything


def test_admin_replies_render_markdown_but_visitor_text_stays_literal(client):
    _login(client)
    rid = db.create_problem_report("**not bold** from a visitor", "", None,
                                   reporter_user="viewer", reporter_user_id="u1")
    db.add_report_message(rid, "admin", "**bold** from the admin")
    html = client.get("/admin/reports").data.decode()
    assert "<strong>bold</strong> from the admin" in html
    assert "**not bold** from a visitor" in html
