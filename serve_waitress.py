"""
serve_waitress.py — PRODUCTION entry point.
Uses waitress (a proper WSGI server) instead of Flask's dev server.

Run with:
    python serve_waitress.py

Run THIS script at system startup (systemd, Task Scheduler, supervisord...),
not app.py.
"""
from waitress import serve

import config
import db
import discord_bot
import health
import logging_setup
import monitoring
import scheduler
import updater
from app import app


def serve_options():
    """What waitress is started with.

    clear_untrusted_proxy_headers=False is load-bearing. waitress 3.x deletes
    X-Forwarded-For/-Proto/-Host/-Port/-By and Forwarded from every request unless it
    has a trusted_proxy configured - so PORTAL_BEHIND_PROXY (werkzeug's ProxyFix in
    app.py) never saw the header it reads, and every visitor behind a tunnel looked like
    127.0.0.1. It also blinded the checks that *refuse* on those headers: first-run
    setup's local-network rule and the Security page's proxy warning
    (docs/HISTORY.md -> "waitress stripped the proxy headers"). Trust is decided by the
    app instead: ProxyFix applies the headers only when PORTAL_BEHIND_PROXY=true, and
    without it they are only ever read as a sign that a proxy is there."""
    return {"host": config.HOST, "port": config.PORT, "threads": config.WAITRESS_THREADS,
            "clear_untrusted_proxy_headers": False}


if __name__ == "__main__":
    logging_setup.init_logging()
    db.init_db()
    # If the previous shutdown was an in-app update restarting into a new version,
    # this is where that gets confirmed (or reported as not having taken effect).
    updater.check_pending_marker()
    health.start_background_checker()
    monitoring.start_background_refresh(config.RESOURCE_REFRESH_SECONDS)
    scheduler.start()
    discord_bot.start()
    print(f"status-portal started on http://{config.HOST}:{config.PORT}")
    serve(app, **serve_options())
