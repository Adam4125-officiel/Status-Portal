"""Machine-checked versions of the rules in CLAUDE.md.

Why this file exists
--------------------
CLAUDE.md is over a thousand lines. Asking any assistant - and smaller/faster models
especially - to hold all of it in mind while editing one function is a losing bet, and
several of the rules in there exist *because* a previous session forgot one of the
others. Prose can only ask; a failing test tells.

So: every rule below is one that (a) has actually been broken at least once, and
(b) can be checked without running the app. A violation now shows up as a red test
naming the file and the fix, instead of as a bug the user finds on their server weeks
later.

Rules for adding to this file
-----------------------------
- **No false positives.** A check that fires on legitimate code is worse than no check,
  because the correct response becomes "ignore the convention tests". Encode the real
  exceptions (see the logo case in test_templates_use_asset_url) rather than loosening
  the rule until it never fires.
- Each test's failure message must say what to do, not just what's wrong. The reader is
  someone who has not read the matching CLAUDE.md section.
- Static checks only. Anything needing a running app belongs in test_app.py.
"""
import ast
import importlib
import os
import re

import pytest

import app as app_module

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


def _template_files():
    root = os.path.join(REPO, "templates")
    for dirpath, _, filenames in os.walk(root):
        for name in sorted(filenames):
            if name.endswith(".html"):
                path = os.path.join(dirpath, name)
                yield os.path.relpath(path, REPO), _read(path)


def _python_modules():
    for name in sorted(os.listdir(REPO)):
        if name.endswith(".py"):
            yield name, _read(name)
    for name in sorted(os.listdir(os.path.join(REPO, "routes"))):
        if name.endswith(".py"):
            yield f"routes/{name}", _read("routes", name)


def _views_tree():
    """app.py and every routes/ module parsed as one tree: the views moved out of
    app.py into routes/ (see routes/__init__.py), and the checks on them must follow
    a view wherever it lives rather than silently finding nothing."""
    body = []
    for name, source in [("app.py", _read("app.py"))] + [
            (n, s) for n, s in _python_modules() if n.startswith("routes/")]:
        body.extend(ast.parse(source, filename=name).body)
    return ast.Module(body=body, type_ignores=[])


# ---------------------------------------------------------------------------
# The config split: env var vs DB setting, and "three files, not one"
# ---------------------------------------------------------------------------
def test_every_portal_env_var_is_documented_in_all_three_places():
    """CLAUDE.md: a new PORTAL_* env var means config.py, .env.example *and*
    docker-compose.yml. Compose only auto-loads .env for substitution into that file -
    it does not inject it into the container - so a variable missing from compose's
    environment: block is silently ignored under Docker no matter how correctly the
    user set it."""
    declared = set(re.findall(r'os\.environ\.get\("(PORTAL_[A-Z0-9_]+)"', _read("config.py")))
    documented = set(re.findall(r"^(PORTAL_[A-Z0-9_]+)=", _read(".env.example"), re.MULTILINE))
    composed = set(re.findall(r"- (PORTAL_[A-Z0-9_]+)=", _read("docker-compose.yml")))

    assert declared, "no PORTAL_* variables found in config.py - did the parsing break?"
    assert not declared - documented, (
        f"Missing from .env.example: {sorted(declared - documented)}. "
        "Every PORTAL_* variable config.py reads must be documented there.")
    assert not declared - composed, (
        f"Missing from docker-compose.yml's environment: block: {sorted(declared - composed)}. "
        "Without it the setting is silently ignored under Docker.")


# Environment variables that are NOT settings, and therefore legitimately read outside
# config.py. Each needs a reason, because the default answer is "put it in config.py".
ENVIRON_EXCEPTIONS = {
    # Written by werkzeug.serving.run_simple() at server-start time - i.e. long after
    # config.py was imported - purely so its auto-reloader can hand a bound socket to a
    # child process. app.py has to clear it (and close that descriptor) before os.execv,
    # or a restart under `python app.py` dies with "Address already in use". It is a
    # runtime handshake with the WSGI server, not something a user configures, so
    # config.py is the wrong home for it.
    ("app.py", "WERKZEUG_SERVER_FD"),
}


def test_only_config_reads_os_environ():
    """CLAUDE.md: nothing but config.py reads os.environ directly - that's what keeps
    every setting discoverable in one place, and what the .env.example/compose check
    above relies on to be complete.

    Real exceptions are listed explicitly above with their reasoning, rather than the
    rule being loosened to a module-wide exemption that would let a genuine setting
    slip in beside them."""
    allowed_files = {name for name, _ in ENVIRON_EXCEPTIONS}
    offenders = []
    for name, src in _python_modules():
        if name == "config.py":
            continue
        for match in re.finditer(r"\bos\.environ\b(?:\.\w+)?\(?\s*[\"']?([A-Z_][A-Z0-9_]*)?",
                                  src):
            variable = match.group(1)
            line = src[:match.start()].count("\n") + 1
            if name in allowed_files and (name, variable) in ENVIRON_EXCEPTIONS:
                continue
            offenders.append(f"{name}:{line} (os.environ[{variable!r}])")
    assert not offenders, (
        f"{offenders} read os.environ directly. Add the setting to config.py and import "
        "it from there instead - or, if it genuinely isn't a setting (something the WSGI "
        "server or the OS puts there at runtime), add it to ENVIRON_EXCEPTIONS above "
        "with the reason.")


# ---------------------------------------------------------------------------
# Static assets and caching
# ---------------------------------------------------------------------------
def test_templates_use_asset_url_for_css_and_js():
    """CLAUDE.md: every CSS/JS reference goes through asset_url(), never a bare
    url_for('static', ...). The documented update process extracts a release zip over
    the existing folder, which changes a file's contents but never its URL - without
    the ?v=<mtime> buster the browser keeps serving the previous release's copy. This
    has already silently shadowed a shipped fix once.

    Static references that are *not* CSS/JS (the uploaded logo) are allowed to use
    url_for directly as long as they carry their own version query - that's the
    site_logo_version mechanism, which does the same job."""
    offenders = []
    for path, src in _template_files():
        for match in re.finditer(r"url_for\(\s*'static'[^)]*\)", src):
            snippet = match.group(0)
            line = src[:match.start()].count("\n") + 1
            # The version query sits *after* Jinja's closing "}}", not immediately
            # after the url_for() call - e.g. "{{ url_for(...) }}?v={{ version }}".
            trailing = src[match.end():match.end() + 40]
            if re.search(r"filename='(css|js)/", snippet):
                offenders.append(f"{path}:{line} (CSS/JS must use asset_url())")
            elif not re.match(r"\s*\}\}\?v=", trailing):
                offenders.append(f"{path}:{line} (static reference with no ?v= cache-buster)")
    assert not offenders, (
        "Un-cache-busted static references:\n  " + "\n  ".join(offenders) +
        "\nUse asset_url('css/...') / asset_url('js/...') instead.")


def test_send_file_max_age_default_is_only_safe_with_busting():
    """A long browser cache lifetime is only safe because every asset URL is
    cache-busted. If this is ever raised or lowered, the reasoning above has to be
    revisited - this test exists to make that a deliberate edit rather than a silent
    one."""
    assert app_module.app.config["SEND_FILE_MAX_AGE_DEFAULT"].days == 30


# ---------------------------------------------------------------------------
# The incident lifecycle's level-triggered invariant
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("func_name, previous_arg", [
    ("_handle_incident_lifecycle", "previous_status"),
    ("_handle_integration_incident_lifecycle", "previous_reachable"),
])
def test_incident_open_branch_stays_level_triggered(func_name, previous_arg):
    """CLAUDE.md calls this the single easiest invariant in the codebase to "tidy"
    back into a bug, and it has already broken exactly that way once.

    The branch that *opens* an incident must test the new status alone - never
    `previous_status != "down"`. Idempotency already comes from the
    get_open_auto_incident_for_service() guard. An edge-trigger silently breaks for a
    service that was already down the last time this would have run (during a startup
    grace period, say): previous_status is already "down" by then, so no fresh
    transition is ever seen and the service can stay down forever with no incident.

    Checked on the AST rather than by grepping, so a reworded but equivalent
    edge-trigger still fails."""
    tree = ast.parse(_read("health.py"))
    func = next((n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == func_name), None)
    assert func is not None, f"{func_name}() not found in health.py - was it renamed?"

    opening_ifs = [node for node in ast.walk(func)
                   if isinstance(node, ast.If)
                   and "create_auto_incident" in ast.dump(node.body and ast.Module(body=node.body, type_ignores=[]))]
    assert opening_ifs, f"no incident-opening branch found in {func_name}()"

    for node in opening_ifs:
        names = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)}
        assert previous_arg not in names, (
            f"{func_name}() opens an incident behind a condition referencing "
            f"'{previous_arg}'. That makes it edge-triggered, which is the bug. "
            "Open whenever the new status is down, full stop - the "
            "get_open_auto_incident_for_service() guard provides idempotency.")


# ---------------------------------------------------------------------------
# Maintenance is derived from the windows, never written into a service
# ---------------------------------------------------------------------------
def test_nothing_writes_maintenance_into_a_service():
    """Up to 2.1.0 a window wrote status='maintenance' + manual_override=1 into the
    service and put a snapshot back when it ended. Two overlapping windows snapshotted
    each other and left a service stuck for good, and every other source of status
    (integrations) had to know about the override (docs/HISTORY.md -> "Maintenance that
    still opened an incident"). Since 2.1.1 db.list_services() derives it from the
    windows in progress, and the stored status is only ever a check result or the
    admin's own choice."""
    for name, source in _python_modules():
        for statement in re.findall(r"UPDATE\s+services\s+SET[^;\"]*", source, re.IGNORECASE):
            assert "'maintenance'" not in statement and "manual_override=1" not in statement.replace(" ", ""), (
                f"{name} writes maintenance into a service row ({statement.strip()[:80]}...). "
                "Don't: a service is in maintenance while a window in progress covers it, "
                "and db.list_services()/get_service() already return status='maintenance' "
                "for it. See docs/claude/conventions.md -> maintenance is derived.")


def test_the_health_check_reads_the_stored_status_as_the_previous_one():
    """During a window s["status"] reads 'maintenance'. The lifecycle's resolve side
    tests previous_status == "down", so reading the displayed status there means an
    incident open before the window can never resolve during it."""
    source = _read("health.py")
    assert 'previous_status = s["checked_status"]' in source, (
        "health._check_and_record_service() must take previous_status from "
        's["checked_status"] (the stored status), not s["status"] (which says '
        "'maintenance' during a window).")


# ---------------------------------------------------------------------------
# The 'slow' status tier
# ---------------------------------------------------------------------------
ALL_STATUSES = {"operational", "slow", "degraded", "maintenance", "down"}


@pytest.mark.parametrize("module, constant", [
    ("routes.api", "STATUS_BADGE_LABEL"),
    ("routes.api", "STATUS_BADGE_COLOR"),
    ("discord_bot", "PRESENCE_TEXT"),
    ("discord_bot", "_EMBED_COLOR_NAME"),
    ("device_api", "STATUS_RANK"),
])
def test_status_maps_cover_every_status_including_slow(module, constant):
    """CLAUDE.md: 'slow' is a real fifth status, and any place the four original ones
    are enumerated needs an entry for it too. A map missing it doesn't crash - it
    renders a blank badge or a missing colour, which is exactly the kind of thing that
    ships unnoticed."""
    mod = importlib.import_module(module)
    mapping = getattr(mod, constant)
    assert set(mapping) == ALL_STATUSES, (
        f"{module}.{constant} covers {sorted(mapping)}; expected {sorted(ALL_STATUSES)}. "
        "Every status enumeration needs a 'slow' entry.")


# ---------------------------------------------------------------------------
# CSRF coverage
# ---------------------------------------------------------------------------
def test_every_post_route_is_csrf_covered_or_a_known_public_exception():
    """CLAUDE.md: CSRF protection is a before_request hook, not per-route wiring.
    That's what makes a new admin route protected for free - and it's also why a POST
    route added *outside* /admin/ silently gets no protection at all.

    The hook delegates to app._csrf_required_for(path, method), which covers
    everything under /admin/ plus an explicit set of public paths. /report is one
    deliberate exception, and only while nobody is signed in: its original
    justification was that it exercises no authenticated privilege, which stops being
    true once a report is attributable to a Jellyfin user, so it becomes protected
    exactly then (see report_problem() and _report_login_required()).

    /api/notify/admin and /api/notify/user are the other two, unconditionally: they
    authenticate with a static X-Api-Key header (app._check_notify_api_key()), not a
    session cookie, so there is no ambient browser credential for a cross-site request
    to exploit in the first place - the session-based CSRF concept this hook defends
    against doesn't apply to a machine-to-machine bearer secret, and the key itself is
    the anti-abuse measure (see the module docstring above api_notify_admin() in
    app.py).

    /api/device/summary (the display-device API) is a GET, so this audit - which only
    looks at POST - never sees it, and that is a decision rather than an oversight:
    CSRF defends a state-changing request riding on a browser's ambient credentials,
    this reads one document, and its credential is an X-Api-Key header with no session
    behind it. It must stay read-only: test_the_device_api_is_get_only_and_gated_first
    pins both halves.

    Adding a further unprotected public POST route is a decision to make on purpose,
    which is what this test forces."""
    public_post_exceptions = {"/report", "/api/notify/admin", "/api/notify/user"}
    unprotected = set()
    with app_module.app.test_request_context("/"):
        for rule in app_module.app.url_map.iter_rules():
            if "POST" not in rule.methods or rule.rule in public_post_exceptions:
                continue
            if not app_module._csrf_required_for(rule.rule, "POST"):
                unprotected.add(rule.rule)
    assert not unprotected, (
        f"POST routes with no CSRF protection: {sorted(unprotected)}. "
        "Either move the route under /admin/, add it to _CSRF_PROTECTED_PUBLIC_PATHS "
        "in app.py, or add it to public_post_exceptions here with its own anti-abuse "
        "measures (see report_problem()).")


def test_the_device_api_is_get_only_and_gated_first():
    """CLAUDE.md "Display device API": the one thing that makes a keyed public endpoint
    safe to leave out of the CSRF audit is that it never changes anything, and the one
    thing that makes the key worth having is that nothing is read before it is checked.

    So: the route accepts GET only, and its first two statements are the 404 gate
    (`device_api_enabled()`) and the shared key check (`_check_api_key()`), in that
    order. A data lookup added above them would answer an unauthenticated request."""
    tree = _views_tree()
    func = next((n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == "api_device_summary"), None)
    assert func is not None, "api_device_summary() not found in app.py or routes/ - was it renamed?"
    route = next(d for d in func.decorator_list
                 if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "route")
    assert not any(kw.arg == "methods" for kw in route.keywords), (
        "api_device_summary() declares methods=; it is GET-only by design. A write on a "
        "route outside /admin/ is not covered by the CSRF hook - see the docstring above.")
    body = [n for n in func.body
            if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    assert "device_api_enabled()" in ast.unparse(body[0]), (
        "The first statement of api_device_summary() must be the 'is it switched on' gate.")
    assert "_check_api_key(" in ast.unparse(body[1]), (
        "The second statement of api_device_summary() must be the shared key check, "
        "before anything is read.")


def test_the_report_form_becomes_csrf_protected_once_a_user_is_signed_in():
    """The other half of the exception above: /report's exemption is conditional, and
    a change that made it unconditional again would silently leave an authenticated
    form cross-postable."""
    with app_module.app.test_request_context("/report", method="POST"):
        assert app_module._csrf_required_for("/report", "POST") is False
    with app_module.app.test_request_context("/report", method="POST") as ctx:
        ctx.session["portal_user"] = {"id": "u1", "name": "someone"}
        assert app_module._csrf_required_for("/report", "POST") is True


# ---------------------------------------------------------------------------
# Admin and visitor sessions must stay separate
# ---------------------------------------------------------------------------
def test_only_the_admin_session_helper_ever_sets_logged_in():
    """The structural guarantee behind "a Jellyfin user is never an admin": the
    `logged_in` session key is written in exactly one function. If a second place
    starts setting it, the isolation stops being structural and becomes something
    someone has to remember, which is how this class of bug happens."""
    tree = _views_tree()
    setters = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                    and target.value.id == "session"
                    and isinstance(target.slice, ast.Constant) and target.slice.value == "logged_in"):
                parent = next((f.name for f in ast.walk(tree)
                               if isinstance(f, ast.FunctionDef)
                               and any(n is node for n in ast.walk(f))), "<module>")
                setters.add(parent)
    assert setters == {"_start_admin_session"}, (
        f"session['logged_in'] is set in {sorted(setters)}; it must only ever be set in "
        "_start_admin_session(). The admin session and the Jellyfin visitor session are "
        "separate identities - see app.py's 'Visitor sessions' section.")


def test_the_visitor_session_helper_never_touches_admin_session_keys():
    """Same guarantee from the other direction."""
    tree = _views_tree()
    for name in ("_start_user_session", "_end_user_session"):
        func = next((n for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef) and n.name == name), None)
        assert func is not None, f"{name}() not found in app.py or routes/ - was it renamed?"
        # Strip the docstring before inspecting: these functions *explain* the rule
        # in prose, and a check that fires on the comment describing it is exactly
        # the kind of false positive that teaches people to ignore this file.
        body = [n for n in func.body
                if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                        and isinstance(n.value.value, str))]
        code = ast.unparse(ast.Module(body=body, type_ignores=[]))
        for forbidden in ("logged_in", "awaiting_totp", "csrf_token"):
            assert forbidden not in code, (
                f"{name}() references the admin session key '{forbidden}'. The visitor "
                "session must only ever read and write its own keys.")
        assert "session.clear" not in code, (
            f"{name}() calls session.clear(), which would sign an admin out of the admin "
            "panel as a side effect of a visitor-side action. Pop the visitor keys instead.")


def test_admin_routes_are_all_gated_by_the_admin_decorator():
    """Every view under /admin/ must carry @login_required (which reads `logged_in`
    and nothing else), so no amount of getting the visitor flow wrong can expose an
    admin page. The two login pages are the deliberate exceptions - they're how you
    get a session in the first place."""
    tree = _views_tree()
    exempt = {"admin_login", "admin_logout"}
    missing = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        routes = [d for d in node.decorator_list
                  if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "route"
                  and d.args and isinstance(d.args[0], ast.Constant)
                  and str(d.args[0].value).startswith("/admin/")]
        if not routes or node.name in exempt:
            continue
        names = {d.id for d in node.decorator_list if isinstance(d, ast.Name)}
        if "login_required" not in names:
            missing.append(node.name)
    assert not missing, (
        f"Admin routes with no @login_required: {missing}. Every /admin/ view needs it - "
        "it is what keeps a signed-in Jellyfin visitor out of the admin panel.")


# ---------------------------------------------------------------------------
# Step-up 2FA on the destructive actions
# ---------------------------------------------------------------------------
# Routes that are refused outright while 2FA is on, instead of asking for a code.
# Re-enrolling 2FA is the case: asking for a code from the *current* secret would
# work too, but "disable first" was the decision, and disabling already needs one.
_REFUSED_WHILE_2FA_ENABLED = {"admin_2fa_enable"}


@pytest.mark.parametrize("route_func", [
    "admin_host_control", "admin_system_restart", "admin_update",
    "admin_2fa_enable",
])
def test_destructive_routes_go_through_require_totp(route_func):
    """CLAUDE.md: these are the actions where a stolen/replayed session cookie alone
    must not be enough, and they must call the shared _require_totp() helper rather
    than each hand-rolling the check - three copies is three chances for one to
    quietly stop matching the others.

    admin_2fa_enable is the one that refuses instead of asking: with a stolen cookie
    it would otherwise swap the admin's authenticator for the attacker's, which
    defeats every other route in this list at once."""
    tree = _views_tree()
    func = next((n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == route_func), None)
    assert func is not None, f"{route_func}() not found in app.py or routes/ - was it renamed?"
    if route_func in _REFUSED_WHILE_2FA_ENABLED:
        # The refusal has to come first, before anything reads or writes a secret.
        first = next(n for n in func.body
                     if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)))
        assert (isinstance(first, ast.If)
                and "twofactor.is_enabled()" in ast.unparse(first.test)
                and any(isinstance(n, ast.Return) for n in first.body)), (
            f"{route_func}() must start by refusing while twofactor.is_enabled() - "
            "re-enrolling 2FA from a session alone would hand a stolen cookie the "
            "step-up code for every destructive action.")
        return
    called = {n.func.id for n in ast.walk(func)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "_require_totp" in called, (
        f"{route_func}() no longer calls _require_totp(). Destructive actions need "
        "step-up re-authentication via that shared helper.")


# ---------------------------------------------------------------------------
# Public page sections
# ---------------------------------------------------------------------------
def test_every_public_section_has_a_template():
    """CLAUDE.md: index() includes 'sections/<key>.html' for each configured key with
    no existence check, so a key in PUBLIC_SECTIONS without a matching file is a
    TemplateNotFound on the public page - for every visitor, not just the admin."""
    missing = [key for key, _ in app_module.PUBLIC_SECTIONS
               if not os.path.isfile(os.path.join(REPO, "templates", "sections", f"{key}.html"))]
    assert not missing, (
        f"PUBLIC_SECTIONS keys with no templates/sections/<key>.html: {missing}")


def test_every_kiosk_view_has_a_template():
    """Same hazard as PUBLIC_SECTIONS above, one screen further from anyone noticing:
    _kiosk_rendered_views() renders 'kiosk/<key>.html' with no existence check, and the
    thing that breaks is a display on a wall that nobody is standing in front of."""
    missing = [key for key, _, _, _ in app_module.KIOSK_VIEWS
               if not os.path.isfile(os.path.join(REPO, "templates", "kiosk", f"{key}.html"))]
    assert not missing, (
        f"KIOSK_VIEWS keys with no templates/kiosk/<key>.html: {missing}")


def test_reorderable_sections_are_not_underscore_prefixed():
    """CLAUDE.md's partial-naming rule: templates/sections/_*.html is an AJAX fragment
    or a per-item partial, not a reorderable block. A reorderable key starting with an
    underscore would mean the two naming schemes had collided."""
    bad = [key for key, _ in app_module.PUBLIC_SECTIONS if key.startswith("_")]
    assert not bad, f"Reorderable section keys must not start with '_': {bad}"


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Jellyfin authentication: one builder, no legacy headers
# ---------------------------------------------------------------------------
# Jellyfin 12.0 disables "legacy authorization" by default, which stops the server
# reading exactly the headers this portal used to authenticate with. Every Jellyfin
# call must therefore go through jellyfin_auth.auth_headers(), which puts the token in
# the `Authorization` header. This is a static check because the failure mode is a
# silent 401 against a server nobody has in the test sandbox - see CLAUDE.md under
# "Talking to Jellyfin".
LEGACY_JELLYFIN_AUTH = ("X-Emby-Token", "X-MediaBrowser-Token", "X-Emby-Authorization")


def test_no_module_authenticates_to_jellyfin_with_a_legacy_header():
    """Jellyfin 12.0 ignores these by default, so a call using one gets a 401.

    jellyfin_auth.auth_headers() is the only sanctioned builder. It is exempt from the
    string check itself because its docstring names the headers it exists to replace -
    the check looks for a header being *used*, i.e. as a dict key, not mentioned."""
    offenders = []
    for name, source in _python_modules():
        for header in LEGACY_JELLYFIN_AUTH:
            # As a dict key (`{"X-Emby-Token": ...}`) or an assigned string value -
            # both are how one actually gets onto a request.
            if re.search(rf'"{header}"\s*[:,)]', source) or re.search(rf'=\s*"{header}"', source):
                offenders.append(f"{name} uses {header}")
    assert not offenders, (
        "These build a Jellyfin request with an authorization header that Jellyfin "
        "12.0 no longer reads (legacy authorization is off by default, and a migration "
        "turns it off on existing installs too):\n  "
        + "\n  ".join(offenders)
        + "\nUse jellyfin_auth.auth_headers(token) instead - it puts the token in the "
          "`Authorization` header, which every Jellyfin from 10.6 to 12.0 reads first."
    )


def test_only_jellyfin_auth_builds_the_mediabrowser_authorization_header():
    """The modern header has to come from one place too, not just the legacy one.

    The check above stops a module reaching for `X-Emby-Token`; this one stops the
    opposite mistake - hand-rolling the *correct* header inline and quietly owning a
    second copy of the client name, device id and token format. version_checks.py
    built its own Jellyfin header and was missed on the first pass of the 12.0
    migration for exactly that reason.

    Exact rather than heuristic: the scheme string `MediaBrowser Client=` appears in
    no other context, so this cannot fire on innocent code."""
    offenders = [name for name, source in _python_modules()
                 if name != "jellyfin_auth.py" and "MediaBrowser Client=" in source]
    assert not offenders, (
        "These build Jellyfin's Authorization header themselves:\n  "
        + "\n  ".join(offenders)
        + "\nCall jellyfin_auth.auth_headers(token) instead. One builder is what makes "
          "an auth change a one-line edit rather than a hunt for every call site."
    )


def test_no_native_multi_selects_in_templates():
    """CLAUDE.md: use a checkbox list, never <select multiple>, for any service/entity
    picker. A <select multiple> here shipped a real bug where an admin submitted
    "everything except the service they picked" - request.form.getlist() reads
    identically from repeated checkboxes, so this costs no route changes."""
    offenders = [f"{path}:{src[:m.start()].count(chr(10)) + 1}"
                 for path, src in _template_files()
                 for m in re.finditer(r"<select[^>]*\bmultiple\b", src)]
    assert not offenders, (
        "<select multiple> found at:\n  " + "\n  ".join(offenders) +
        "\nUse the shared .checkbox-list/.field-check styles instead.")


# Template expressions allowed inside an inline on*= handler, keyed by template and
# the exact expression. Anything else fails the test below.
_INLINE_HANDLER_EXPRESSIONS_ALLOWED = set()

# An on*= attribute's value, treating {{ ... }} as atomic so a quote inside an
# expression can't end the match early and hide the rest of it.
_INLINE_HANDLER = re.compile(
    r"""\son[a-z]+\s*=\s*(?:"((?:\{\{.*?\}\}|[^"])*)"|'((?:\{\{.*?\}\}|[^'])*)')""",
    re.IGNORECASE | re.DOTALL)


def test_no_template_values_inside_inline_event_handlers():
    """CLAUDE.md: never interpolate a value into an inline on*= handler. Jinja's
    attribute escaping doesn't help there - the browser HTML-decodes the attribute and
    then parses it as JavaScript, so an escaped quote is a real quote again. That was
    the VM-name XSS, and later a Jellyfin username in account.html.

    Put the value in a data-* attribute and read it from a script instead (see
    static/js/account.js or admin_vm_control.js)."""
    offenders = []
    for path, src in _template_files():
        name = os.path.relpath(path, "templates")
        for match in _INLINE_HANDLER.finditer(src):
            value = match.group(1) if match.group(1) is not None else match.group(2)
            for expr in re.findall(r"\{\{\s*(.*?)\s*\}\}", value, re.DOTALL):
                if (name, expr) not in _INLINE_HANDLER_EXPRESSIONS_ALLOWED:
                    offenders.append(f"{path}:{src[:match.start()].count(chr(10)) + 1}: {{{{ {expr} }}}}")
    assert not offenders, (
        "Template values inside inline event handlers:\n  " + "\n  ".join(offenders) +
        "\nMove the value into a data-* attribute and attach the handler from a script "
        "that reads it with getAttribute() (static/js/account.js is a short example). "
        "Only a value the portal's own admin typed may stay, and then only as an explicit "
        "entry in _INLINE_HANDLER_EXPRESSIONS_ALLOWED.")


def test_the_inline_handler_allow_list_has_no_stale_entries():
    """An exception whose template was since fixed should be deleted, not left for the
    next person to copy."""
    found = set()
    for path, src in _template_files():
        name = os.path.relpath(path, "templates")
        for match in _INLINE_HANDLER.finditer(src):
            value = match.group(1) if match.group(1) is not None else match.group(2)
            found.update((name, expr) for expr in re.findall(r"\{\{\s*(.*?)\s*\}\}", value, re.DOTALL))
    stale = _INLINE_HANDLER_EXPRESSIONS_ALLOWED - found
    assert not stale, f"Allow-list entries that no longer match anything: {sorted(stale)}. Remove them."


def test_templates_have_no_inline_scripts_or_event_handlers():
    """The CSP's script-src is 'self' (no 'unsafe-inline'), so an inline <script> body
    or an on*= attribute is silently dead in every browser - the page just stops doing
    whatever it did. Configuration goes to a script through data-* attributes on its
    <script> tag (public_refresh.js, theme.js, admin_search.js) or on the element it
    drives (kiosk.js); behaviour goes in a file under static/js."""
    offenders = []
    for path, src in _template_files():
        for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", src, re.DOTALL | re.IGNORECASE):
            if "src=" not in match.group(1) or match.group(2).strip():
                offenders.append(f"{path}:{src[:match.start()].count(chr(10)) + 1}: inline <script>")
        for match in re.finditer(r"<[a-zA-Z][^>]*?\s(on[a-z]+)\s*=", src):
            offenders.append(f"{path}:{src[:match.start()].count(chr(10)) + 1}: {match.group(1)}= handler")
    assert not offenders, (
        "Inline script the CSP would block:\n  " + "\n  ".join(offenders) +
        "\nMove it into a file under static/js (loaded with asset_url()) and pass any "
        "value through a data-* attribute.")


def test_the_csp_does_not_allow_inline_scripts():
    """The check above is only worth having while this holds."""
    src = _read("app.py")
    csp_line = next(line for line in src.splitlines() if '"script-src ' in line)
    assert "unsafe-inline" not in csp_line and "unsafe-eval" not in csp_line


# ---------------------------------------------------------------------------
# Test isolation
# ---------------------------------------------------------------------------
def test_every_module_level_cache_is_reset_between_tests():
    """CLAUDE.md: a new module-level cache needs resetting in tests/conftest.py or it
    leaks across tests - and a leaked cache doesn't fail where it was left behind, it
    makes some later test read stale data and pass or fail for the wrong reason.

    conftest calls each module's own clear_caches() where one exists, so a cache added
    *inside* one of those helpers is already covered; this catches a new top-level
    global that nothing clears."""
    conftest = _read("tests", "conftest.py")
    cleared_by_helper = {
        "health.py": _read("health.py").split("def clear_caches")[-1].split("\ndef ")[0],
        "monitoring.py": _read("monitoring.py").split("def clear_caches")[-1].split("\ndef ")[0],
        "integrations.py": _read("integrations.py").split("def clear_caches")[-1].split("\ndef ")[0],
        "scheduler.py": _read("scheduler.py").split("def clear_caches")[-1].split("\ndef ")[0],
        "updater.py": _read("updater.py").split("def clear_update_cache")[-1].split("\ndef ")[0],
        "user_notify.py": _read("user_notify.py").split("def clear_caches")[-1].split("\ndef ")[0],
        "media_search.py": _read("media_search.py").split("def clear_caches")[-1].split("\ndef ")[0],
    }
    missing = []
    for name, src in _python_modules():
        for global_name in re.findall(r"^(_[a-z0-9_]*(?:cache|state|salt)[a-z0-9_]*)\s*=\s*[\{\[]",
                                       src, re.MULTILINE):
            if global_name in conftest:
                continue
            if global_name in cleared_by_helper.get(name, ""):
                continue
            missing.append(f"{name}:{global_name}")
    assert not missing, (
        f"Module-level caches not reset between tests: {missing}. Add them to "
        "_reset_module_state() in tests/conftest.py, or to that module's own "
        "clear_caches() helper (which conftest already calls).")


def test_every_throttle_is_reset_between_tests():
    """A throttle.Limiter is module-level state like a cache: a lockout one test leaves
    behind makes some later test's sign-in fail for no visible reason. The cache check
    above can't see these (they aren't dict/list literals), so this one names them."""
    conftest = _read("tests", "conftest.py")
    missing = []
    for name, src in _python_modules():
        for global_name in re.findall(r"^(_[a-z0-9_]+)\s*=\s*throttle\.Limiter\(", src, re.MULTILINE):
            if f"{global_name}.reset()" not in conftest:
                missing.append(f"{name}:{global_name}")
    assert not missing, (
        f"Throttles not reset between tests: {missing}. Call .reset() on each in "
        "_reset_module_state() in tests/conftest.py.")


# ---------------------------------------------------------------------------
# Recurring work goes through the scheduler, not a fourth background thread
# ---------------------------------------------------------------------------
def _polling_loops(source):
    """`while True:` blocks that sleep - i.e. background polling loops.

    Matching on `while True:` alone was the first version of this check and it was
    wrong: it fired on a perfectly ordinary streaming read loop in app.py's zip
    handling. A check that fires on legitimate code is worse than no check, because
    the correct response to it becomes "ignore the convention tests". A polling loop
    is specifically one that *waits* between iterations, so that is what this looks
    for."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.While)
                and isinstance(node.test, ast.Constant) and node.test.value is True):
            continue
        for inner in ast.walk(node):
            if (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "sleep"):
                found.append(node.lineno)
                break
    return found


def test_no_new_bare_background_loops():
    """CLAUDE.md: a new recurring job is a scheduler.register() call, not another
    polling thread. Three such loops predate the framework and are allowed by name
    below - each is also registered via scheduler.register_loop() so it still shows up
    on /admin/tasks. A fourth means either making it a task, or (if it genuinely can't
    be one) registering it as a loop and adding it here on purpose."""
    allowed = {
        # The core health-check cycle. Not a task: switching it off from a browser
        # would also switch off incident detection.
        "health.py": 1,
        # Resource polling, which runs faster than SCHEDULER_TICK_SECONDS.
        "monitoring.py": 1,
        # The scheduler's own loop, which is what drives every task.
        "scheduler.py": 1,
    }
    offenders = []
    for name, src in _python_modules():
        lines = _polling_loops(src)
        if len(lines) > allowed.get(name, 0):
            offenders.append(f"{name} (lines {lines}, {allowed.get(name, 0)} expected)")
    assert not offenders, (
        f"New background polling loop(s): {offenders}. Recurring work belongs in "
        "scheduler.register() - you get an on/off switch, a schedule, a last-run "
        "record and a 'Run now' button for free, and it shows up on /admin/tasks. "
        "If it genuinely cannot be a task (too frequent for the tick, or it lives in "
        "another event loop), register it with scheduler.register_loop() so it is at "
        "least visible, and add it to `allowed` here with the reason.")


# ---------------------------------------------------------------------------
# Admin tables are a wrapper, not the table
# ---------------------------------------------------------------------------
def test_admin_table_is_always_a_wrapper_never_the_table_itself():
    """CLAUDE.md: `.admin-table` is the scroll container, and the <table> goes inside it.

    It used to be both, depending on the page, and the two behave completely differently:
    on a wrapper the overflow rule scrolls a too-wide table, while on the <table> itself
    it does nothing and the table drags the whole page sideways on a phone. Nine pages
    had it one way and five the other, which is exactly the kind of split that produces
    a bug report about one page and leaves the other eight broken."""
    offenders = []
    for path, src in _template_files():
        for match in re.finditer(r"<table[^>]*class=\"[^\"]*\badmin-table\b", src):
            offenders.append(f"{path}:{src[:match.start()].count(chr(10)) + 1}")
    assert not offenders, (
        f"<table class=\"admin-table\"> found at {offenders}. Wrap it instead:\n"
        '  <div class="admin-table"><table>...</table></div>\n'
        "The class is the scroll container - on the <table> itself the overflow rule "
        "does nothing and a wide table pushes the page sideways.")


def test_a_confirmation_panel_on_an_auto_refreshing_page_holds_the_refresh():
    """CLAUDE.md: `static/js/main.js` reloads the page every `refresh_seconds`, and a reload
    closes any panel a script opened and empties what was typed in it.

    That is exactly how the VM confirmation panel kept vanishing while the owner typed a 2FA
    code: the panel is shown by a script (`style.display = 'block'`), so the fresh page
    starts with it closed. `main.js` waits while an element marked `data-holds-refresh` is on
    screen, so every `*-confirm` panel on a page that loads `main.js` has to carry it."""
    offenders = []
    checked = 0
    for path, src in _template_files():
        if "js/main.js" not in src:
            continue
        for match in re.finditer(r"<div\b[^>]*\bid=\"[a-z-]+-confirm\"[^>]*>", src):
            checked += 1
            if "data-holds-refresh" not in match.group(0):
                offenders.append(f"{path}:{src[:match.start()].count(chr(10)) + 1}")
    assert checked, "no confirmation panel found on a page loading main.js - has the rule gone stale?"
    assert not offenders, (
        f"Confirmation panel without data-holds-refresh at {offenders}. Add the attribute to the "
        "panel's <div> (e.g. <div id=\"x-confirm\" data-holds-refresh ...>): without it the page's "
        "auto-refresh reloads it away while somebody is typing a 2FA code into it.")


def _template_sets_post_form_flag(name, seen=()):
    """Whether `name`, or a template it extends, sets has_post_form."""
    if name in seen:
        return False
    source = _read("templates", name)
    if re.search(r"{%-?\s*set\s+has_post_form\s*=\s*true", source):
        return True
    parent = re.search(r'{%-?\s*extends\s+"([^"]+)"', source)
    return bool(parent) and _template_sets_post_form_flag(parent.group(1), seen + (name,))


def test_every_template_with_a_post_form_renders_the_csrf_token():
    """base.html renders the CSRF token only for a visitor who already has a session or
    a page that sets has_post_form: rendering it creates a session, and an anonymous
    reader of a public page must stay cookieless so the page can be cached. A page with
    a POST form that doesn't set the flag would render without a token, and its form
    would fail with a 400 for anyone arriving without a session.

    base.html's own form (Sign out) only renders for a signed-in visitor, who has a
    session, so it is the one exception."""
    templates_dir = os.path.join(REPO, "templates")
    missing = []
    for root, _dirs, files in os.walk(templates_dir):
        for filename in files:
            if not filename.endswith(".html"):
                continue
            name = os.path.relpath(os.path.join(root, filename), templates_dir).replace(os.sep, "/")
            if name == "base.html":
                continue
            if re.search(r'method="post"', _read("templates", name), re.IGNORECASE) \
                    and not _template_sets_post_form_flag(name):
                missing.append(name)
    assert not missing, (
        f"{missing} contain a POST form but never set has_post_form, so an anonymous "
        "visitor gets no CSRF token. Add `{% set has_post_form = true %}` at the top "
        "level of the template (next to its {% extends %}).")
