"""Tests for unified search across Jellyfin and Seerr, and requesting what's missing.

Search is the one place this app makes a live outbound call from a request handler, so
the tests lean on the things that make that acceptable: a short timeout, independent
per-source degradation, sign-in, and a per-session rate limit.

No real Jellyfin or Seerr here - both are driven against stand-in servers built from
their documented response shapes.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

import pytest

import app as app_module
import config
import db
import integrations
import media_search

ROUTES = {}


class _Stub(BaseHTTPRequestHandler):
    def _respond(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        path = urlparse(self.path).path
        entry = ROUTES.get(path)
        if entry is None:
            self.send_response(404)
            self.end_headers()
            return
        status, payload = entry
        self._respond(payload, status)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args):
        pass


@pytest.fixture
def stub():
    ROUTES.clear()
    server = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    ROUTES.clear()


def route(path, payload, status=200):
    ROUTES[path] = (status, payload)


# ---------------------------------------------------------------------------
# The two searches
# ---------------------------------------------------------------------------
def test_jellyfin_search_returns_library_items(stub):
    route("/Items", {"Items": [
        {"Id": "abc", "Name": "Dune", "Type": "Movie", "ProductionYear": 2021},
        {"Id": "def", "Name": "Some Show", "Type": "Series", "ProductionYear": 2020},
    ]})
    items = integrations.search_jellyfin(stub, "key", "dune")
    assert items[0]["in_library"] is True
    assert items[0]["jellyfin_id"] == "abc"
    assert items[1]["media_type"] == "tv"


def test_seerr_search_skips_results_that_cannot_be_requested(stub):
    """Seerr's search returns people as well as media; a person has no request action
    and would render as a row that does nothing."""
    route("/api/v1/search", {"results": [
        {"id": 1, "mediaType": "person", "name": "Denis Villeneuve"},
        {"id": 438631, "mediaType": "movie", "title": "Dune", "releaseDate": "2021-09-15",
         "overview": "A noble family...", "mediaInfo": {"status": 5}},
    ]})
    items = integrations.search_seerr(stub, "key", "dune")
    assert len(items) == 1
    assert items[0]["tmdb_id"] == 438631
    assert items[0]["in_library"] is True     # Seerr says status 5 = available
    assert items[0]["year"] == 2021


def test_search_uses_its_own_short_timeout(stub, monkeypatch):
    """The whole safety story for the one live outbound call in a request handler: a
    slow Jellyfin must not hold a request thread for the 5-30s the other timeouts allow."""
    seen = {}
    real_get = integrations.requests.get

    def spy(*args, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return real_get(*args, **kwargs)

    route("/Items", {"Items": []})
    monkeypatch.setattr(integrations.requests, "get", spy)
    integrations.search_jellyfin(stub, "key", "x")
    assert seen["timeout"] == config.SEARCH_TIMEOUT_SECONDS
    assert config.SEARCH_TIMEOUT_SECONDS < integrations.TIMEOUT + 5


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------
def _jf(title, year=2021, item_id="abc"):
    return {"source": "jellyfin", "title": title, "year": year, "media_type": "movie",
            "jellyfin_id": item_id, "in_library": True}


def _sr(title, year=2021, tmdb_id=1, in_library=False, requested=False):
    return {"source": "seerr", "title": title, "year": year, "media_type": "movie",
            "tmdb_id": tmdb_id, "overview": "o", "poster_path": "",
            "in_library": in_library, "requested": requested}


def test_the_same_title_from_both_sources_appears_once(stub):
    """The dedupe step. Without it every film you already have shows up twice."""
    merged = media_search.merge([_jf("Dune")], [_sr("dune")])
    assert len(merged) == 1
    assert merged[0]["source"] == "both"


def test_a_merged_result_keeps_both_ids(stub):
    """Jellyfin's id is what makes "Watch now" possible; Seerr's TMDB id is what makes
    a request possible. Losing either would silently disable one of the two actions."""
    merged = media_search.merge([_jf("Dune", item_id="jf-1")], [_sr("dune", tmdb_id=438631)])
    assert merged[0]["jellyfin_id"] == "jf-1"
    assert merged[0]["tmdb_id"] == 438631


def test_a_remake_is_not_merged_with_the_original():
    """Title alone isn't identity - merging a 1984 film into its 2021 remake would be
    worse than showing both."""
    merged = media_search.merge([_jf("Dune", year=1984)], [_sr("Dune", year=2021)])
    assert len(merged) == 2


def test_jellyfin_wins_on_whether_something_is_actually_present():
    """Jellyfin having the file is proof; Seerr's idea of availability is an opinion."""
    merged = media_search.merge([_jf("Dune")], [_sr("dune", in_library=False)])
    assert merged[0]["in_library"] is True


def test_in_library_results_sort_first():
    merged = media_search.merge([_jf("Zebra")], [_sr("Aardvark", tmdb_id=2)])
    assert [i["title"] for i in merged] == ["Zebra", "Aardvark"]


# ---------------------------------------------------------------------------
# Degradation - each source fails on its own
# ---------------------------------------------------------------------------
def _configure(stub_url, jellyfin=True, seerr=True, linked=True):
    """`linked` gives the test visitor "u1" a Seerr account link, which every request
    needs since unlinked requests are refused (see media_search's module docstring)."""
    if jellyfin:
        db.create_integration({"name": "Jellyfin", "kind": "jellyfin", "base_url": stub_url,
                                "api_key": "k", "enabled": 1})
    if seerr:
        db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": stub_url,
                                "api_key": "k", "enabled": 1})
        if linked:
            db.set_user_preferences("u1", seerr_user_id="7")


def test_one_dead_source_still_returns_the_others_results(isolated_db, stub):
    _configure(stub)
    route("/Items", {"Items": [{"Id": "abc", "Name": "Dune", "Type": "Movie",
                                 "ProductionYear": 2021}]})
    # No /api/v1/search route registered, so Seerr 404s.
    outcome = media_search.search("dune")
    assert [i["title"] for i in outcome["results"]] == ["Dune"]
    assert "Seerr" in outcome["errors"]
    assert outcome["available"] is True


def test_the_two_sources_are_searched_at_the_same_time(isolated_db, stub, monkeypatch):
    """Sequentially, a slow Jellyfin and a slow Seerr cost two whole search timeouts of
    request-thread time. Each fake below waits for the other to have started, which
    can only happen if both are in flight at once - run one after the other, the
    barrier times out."""
    _configure(stub)
    both_started = threading.Barrier(2, timeout=5)

    def jellyfin(*args):
        both_started.wait()
        return [{"title": "Dune", "year": 2021, "in_library": True, "jellyfin_id": "j1",
                 "media_type": "movie", "source": "jellyfin"}]

    def seerr(*args):
        both_started.wait()
        return [{"title": "Dune", "year": 2021, "in_library": False, "tmdb_id": 438631,
                 "media_type": "movie", "source": "seerr"}]

    monkeypatch.setattr(integrations, "search_jellyfin", jellyfin)
    monkeypatch.setattr(integrations, "search_seerr", seerr)
    outcome = media_search.search("dune")
    assert outcome["errors"] == {}
    assert outcome["available"] is True
    assert len(outcome["results"]) == 1
    assert outcome["results"][0]["jellyfin_id"] == "j1"
    assert outcome["results"][0]["tmdb_id"] == 438631


def test_an_unexpected_error_in_the_parallel_source_still_propagates(isolated_db, stub, monkeypatch):
    """Only network and parse failures degrade to a per-source note, as before; a bug
    on the helper thread must not be swallowed into an empty result."""
    _configure(stub)
    monkeypatch.setattr(integrations, "search_jellyfin", lambda *a: [])

    def broken(*args):
        raise KeyError("bug")
    monkeypatch.setattr(integrations, "search_seerr", broken)
    with pytest.raises(KeyError):
        media_search.search("dune")


def test_both_sources_down_reports_unavailable_rather_than_empty(isolated_db, stub):
    """"Search is unavailable right now" and "we don't have that" must not look the
    same - one is a system problem and the other is an answer."""
    _configure("http://127.0.0.1:1")
    outcome = media_search.search("dune")
    assert outcome["available"] is False
    assert outcome["results"] == []


def test_an_empty_query_searches_nothing(isolated_db, stub):
    _configure(stub)
    route("/Items", {"Items": [{"Id": "x", "Name": "Nope", "Type": "Movie"}]})
    assert media_search.search("   ")["results"] == []


# ---------------------------------------------------------------------------
# Requesting
# ---------------------------------------------------------------------------
def test_a_request_is_attributed_to_the_linked_seerr_user(isolated_db, stub, monkeypatch):
    """The reason to follow the link at all: Seerr's approval queue should say who
    actually asked, not just name whoever owns the API key."""
    _configure(stub, jellyfin=False)
    db.set_user_preferences("u1", seerr_user_id="7")
    sent = {}
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda url, key, mt, tid, uid=None, **kw: sent.update(
                            {"media_type": mt, "tmdb_id": tid, "user": uid}))
    ok, message = media_search.request("movie", 438631, "u1", "adam")
    assert ok is True
    assert sent == {"media_type": "movie", "tmdb_id": 438631, "user": "7"}


def test_an_unlinked_user_is_refused_rather_than_requesting_as_seerrs_admin(
        isolated_db, stub, monkeypatch):
    """Without a userId Seerr treats the request as coming from the API key's owner -
    its admin - and auto-approves it past any quota. So no link means no request, and
    the person is told how to get linked. The link is still never guessed from a
    matching name or email (the Seerr user below shares the visitor's name)."""
    _configure(stub, jellyfin=False, linked=False)
    route("/api/v1/user", {"results": [
        {"id": 9, "displayName": "adam", "email": "adam@example.invalid",
         "jellyfinUserId": "", "settings": {}},
    ]})
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    ok, message = media_search.request("movie", 1, "u1", "adam")
    assert ok is False
    assert message == media_search.UNLINKED_REQUEST_MESSAGE


def test_a_link_found_live_in_seerr_is_used_and_remembered(isolated_db, stub, monkeypatch):
    """No stored link yet, but Seerr knows the Jellyfin id: the request goes through as
    that Seerr user, and the link is stored for next time."""
    _configure(stub, jellyfin=False, linked=False)
    route("/api/v1/user", {"results": [
        {"id": 9, "displayName": "adam", "email": "", "jellyfinUserId": "u1", "settings": {}},
    ]})
    sent = {}
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda url, key, mt, tid, uid=None, **kw: sent.update({"user": uid}))
    ok, _ = media_search.request("movie", 1, "u1", "adam")
    assert ok is True
    assert str(sent["user"]) == "9"
    assert str(db.get_user_preferences("u1")["seerr_user_id"]) == "9"


def test_a_seerr_that_cannot_be_asked_about_the_link_is_a_try_again_message(
        isolated_db, monkeypatch):
    """"Seerr is down" is not "you have no Seerr account" - the second would send the
    person off to fix an account that is fine."""
    _configure("http://127.0.0.1:1", jellyfin=False, linked=False)
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    ok, message = media_search.request("movie", 1, "u1", "adam")
    assert ok is False
    assert "try again" in message


def test_requesting_something_already_requested_is_a_plain_message(isolated_db, stub, monkeypatch):
    """Pressing the button twice is ordinary behaviour, not an error worth alarming
    anyone with."""
    _configure(stub, jellyfin=False)

    class _Response:
        status_code = 409

    def conflict(*a, **k):
        raise integrations.requests.HTTPError(response=_Response())

    monkeypatch.setattr(integrations, "request_via_seerr", conflict)
    ok, message = media_search.request("movie", 1, "u1")
    assert ok is False
    assert "already been requested" in message


def test_an_unreachable_seerr_is_a_try_again_message(isolated_db, stub, monkeypatch):
    _configure(stub, jellyfin=False)

    def boom(*a, **k):
        raise integrations.requests.RequestException("down")

    monkeypatch.setattr(integrations, "request_via_seerr", boom)
    ok, message = media_search.request("movie", 1, "u1")
    assert ok is False and "try again" in message


@pytest.mark.parametrize("media_type, tmdb_id", [("person", 1), ("movie", "not-a-number")])
def test_a_nonsense_request_is_refused_before_reaching_seerr(isolated_db, stub, monkeypatch,
                                                              media_type, tmdb_id):
    _configure(stub, jellyfin=False)
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    ok, _ = media_search.request(media_type, tmdb_id, "u1")
    assert ok is False


class _SeerrResponse:
    """Enough of a requests.Response for request_via_seerr()'s own checks.

    A stand-in here has to carry a status code and a body, not just raise_for_status():
    the whole point of what this exercises is that a 2xx on its own no longer counts as
    "a request was created" - Seerr answers "no seasons available to request" with a
    perfectly successful-looking HTTP 202."""

    def __init__(self, status_code=201, payload=None):
        self.status_code = status_code
        self._payload = {"id": 1, "media": {"id": 10}} if payload is None else payload
        self.content = json.dumps(self._payload).encode()

    def raise_for_status(self):
        if self.status_code >= 400:
            raise integrations.requests.HTTPError(response=self)

    def json(self):
        return self._payload


def _capture_post(monkeypatch, sent, response=None):
    """Records the JSON body request_via_seerr() sends, answering as Seerr would."""
    answer = response if response is not None else _SeerrResponse()

    def post(url, headers=None, json=None, timeout=None):
        sent.update(json or {})
        return answer

    monkeypatch.setattr(integrations.requests, "post", post)


def test_a_series_request_asks_for_every_season_by_default(isolated_db, stub, monkeypatch):
    """Seerr rejects a TV request with no season selection - "all" is the fallback a
    caller gets by not passing seasons explicitly (see test_specific_seasons_can_be_
    requested_instead below for the configuration page's own picker)."""
    _configure(stub, jellyfin=False)
    sent = {}
    _capture_post(monkeypatch, sent)
    integrations.request_via_seerr(stub, "k", "tv", 1399)
    assert sent["seasons"] == "all"


def test_specific_seasons_can_be_requested_instead(isolated_db, stub, monkeypatch):
    _configure(stub, jellyfin=False)
    sent = {}
    _capture_post(monkeypatch, sent)
    integrations.request_via_seerr(stub, "k", "tv", 1399, seasons=[1, 2])
    assert sent["seasons"] == [1, 2]


def test_root_folder_profile_and_tags_are_only_sent_when_provided(isolated_db, stub, monkeypatch):
    """An ordinary visitor's submission (seasons only) must behave exactly as before -
    Seerr's own configured defaults for the rest."""
    _configure(stub, jellyfin=False)
    sent = {}
    _capture_post(monkeypatch, sent)
    integrations.request_via_seerr(stub, "k", "movie", 1)
    assert "rootFolder" not in sent and "profileId" not in sent and "tags" not in sent

    integrations.request_via_seerr(stub, "k", "movie", 1, root_folder="/movies",
                                    profile_id="3", tags=["1", "2"])
    assert sent["rootFolder"] == "/movies"
    assert sent["profileId"] == 3
    assert sent["tags"] == [1, 2]


# ---------------------------------------------------------------------------
# Not asking Seerr for something it will half-do
# ---------------------------------------------------------------------------
# A real incident: two orphaned "tv" media_request rows in Seerr's database with
# mediaId NULL and their season_request children still present, which broke the profile
# page of the user they belonged to. Everything below is what this portal can control
# about that - see CLAUDE.md under "Requesting through Seerr".
def test_every_request_declares_is4k_so_seerrs_duplicate_check_can_work(
        isolated_db, stub, monkeypatch):
    """The one that actually caused duplicate requests, and the least obvious.

    is4k is optional in Seerr's API and this portal used to omit it. Seerr dedupes by
    comparing the *incoming* value - `.where('request.is4k = :is4k')` and
    `request.is4k === requestBody.is4k` in MediaRequest.request() - while the row it
    writes takes `false` from the column default. undefined in, false stored: every
    request the portal made was invisible to the dedupe of the next one, so asking
    twice produced two overlapping request rows instead of a 409."""
    _configure(stub, jellyfin=False)
    for media_type, tmdb_id in (("movie", 1), ("tv", 1399)):
        sent = {}
        _capture_post(monkeypatch, sent)
        integrations.request_via_seerr(stub, "k", media_type, tmdb_id)
        assert sent["is4k"] is False, f"{media_type} request omitted is4k"


def test_a_202_no_seasons_available_is_not_reported_as_success(isolated_db, stub, monkeypatch):
    """Seerr maps NoSeasonsAvailableError to HTTP 202, which raise_for_status() ignores.

    Nothing is created, so telling the visitor "Requested. You'll be notified when it
    arrives" is a promise about a request that does not exist."""
    _configure(stub, jellyfin=False)
    _capture_post(monkeypatch, {}, _SeerrResponse(
        202, {"message": "No seasons available to request"}))
    with pytest.raises(integrations.SeerrRequestNotCreated) as excinfo:
        integrations.request_via_seerr(stub, "k", "tv", 1399, seasons=[1])
    assert "No seasons available" in str(excinfo.value)

    ok, message = media_search.request("tv", 1399, "u1", "adam", seasons=[1])
    assert ok is False
    assert "No seasons available" in message


def test_a_request_created_with_no_media_attached_is_reported_and_logged(
        isolated_db, stub, monkeypatch, caplog):
    """The orphan itself, caught at the moment it is created.

    media_request.mediaId is nullable in Seerr's schema, so a 201 can describe a request
    attached to nothing. This portal can't stop Seerr writing that row, but calling it a
    success is what let two of them sit there until they broke a profile page - so it
    reports the failure and logs the id, which is what makes it findable."""
    _configure(stub, jellyfin=False)
    _capture_post(monkeypatch, {}, _SeerrResponse(201, {"id": 77, "media": None}))
    with caplog.at_level("ERROR"), pytest.raises(integrations.SeerrRequestNotCreated):
        integrations.request_via_seerr(stub, "k", "tv", 1399, seasons=[1])
    assert "77" in caplog.text and "orphaned" in caplog.text


def test_an_empty_season_selection_never_reaches_seerr(isolated_db, stub, monkeypatch):
    """Unticking every box. request_via_seerr() used to send `seasons: []` because it
    tested `is not None` rather than truthiness - a request asking for nothing."""
    _configure(stub, jellyfin=False)
    monkeypatch.setattr(integrations.requests, "post",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    with pytest.raises(ValueError):
        integrations.request_via_seerr(stub, "k", "tv", 1399, seasons=[])

    ok, message = media_search.request("tv", 1399, "u1", "adam", seasons=[])
    assert ok is False
    assert "at least one season" in message


def test_radarr_servers_and_detail_are_read_from_seerrs_service_endpoints(stub):
    route("/api/v1/service/radarr", [
        {"id": 0, "name": "Radarr Main", "isDefault": True},
        {"id": 1, "name": "Radarr 4K", "isDefault": False},
    ])
    servers = integrations.fetch_seerr_radarr_servers(stub, "k")
    assert servers == [{"id": 0, "name": "Radarr Main", "is_default": True},
                        {"id": 1, "name": "Radarr 4K", "is_default": False}]

    route("/api/v1/service/radarr/0", {
        "server": {"activeProfileId": 6, "activeDirectory": "/movies"},
        "profiles": [{"id": 6, "name": "HD-1080p"}, {"id": 7, "name": "Ultra-HD"}],
        "rootFolders": [{"id": 1, "path": "/movies", "freeSpace": 0, "totalSpace": 0}],
        "tags": [{"id": 4, "label": "kids"}],
    })
    detail = integrations.fetch_seerr_radarr_detail(stub, "k", 0)
    assert detail["profiles"] == [{"id": 6, "name": "HD-1080p"}, {"id": 7, "name": "Ultra-HD"}]
    assert detail["root_folders"] == [{"path": "/movies"}]
    assert detail["tags"] == [{"id": 4, "name": "kids"}]
    assert detail["active_profile_id"] == 6
    assert detail["active_root_folder"] == "/movies"


# ---------------------------------------------------------------------------
# Extended detail (for the search detail page and the request configuration page)
# ---------------------------------------------------------------------------
def test_movie_detail_carries_overview_genres_runtime_and_rating(stub):
    route("/api/v1/movie/1399", {
        "title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg",
        "overview": "A noble family becomes embroiled in a war.",
        "genres": [{"id": 1, "name": "Science Fiction"}, {"id": 2, "name": "Adventure"}],
        "runtime": 155, "voteAverage": 8.0,
    })
    detail = integrations.fetch_seerr_detail(stub, "k", "movie", 1399)
    assert detail["overview"] == "A noble family becomes embroiled in a war."
    assert detail["genres"] == ["Science Fiction", "Adventure"]
    assert detail["runtime"] == 155
    assert detail["vote_average"] == 8.0
    assert detail["seasons"] == []


def test_tv_detail_carries_seasons_and_falls_back_to_episode_run_time(stub):
    route("/api/v1/tv/1399", {
        "name": "Foundation", "firstAirDate": "2021-09-24", "posterPath": "/f.jpg",
        "overview": "Psychohistorians save the galaxy.",
        "genres": [{"id": 1, "name": "Drama"}],
        "episodeRunTime": [55], "voteAverage": 7.5,
        "seasons": [{"seasonNumber": 0, "episodeCount": 3, "airDate": ""},
                    {"seasonNumber": 1, "episodeCount": 10, "airDate": "2021-09-24"}],
    })
    detail = integrations.fetch_seerr_detail(stub, "k", "tv", 1399)
    assert detail["runtime"] == 55
    assert detail["seasons"] == [
        {"season_number": 0, "episode_count": 3, "air_date": ""},
        {"season_number": 1, "episode_count": 10, "air_date": "2021-09-24"},
    ]


def test_a_movie_with_no_runtime_data_is_none_not_zero(stub):
    route("/api/v1/movie/1", {"title": "X", "releaseDate": "2020-01-01"})
    detail = integrations.fetch_seerr_detail(stub, "k", "movie", 1)
    assert detail["runtime"] is None
    assert detail["genres"] == []
    assert detail["overview"] == ""


# ---------------------------------------------------------------------------
# Access control and rate limiting
# ---------------------------------------------------------------------------
@pytest.fixture
def visitor(client, monkeypatch):
    db.create_integration({"name": "Jellyfin", "kind": "jellyfin",
                            "base_url": "http://jellyfin.invalid", "api_key": "k", "enabled": 1})
    db.set_setting("jellyfin_auth_enabled", "1")
    db.replace_jellyfin_users([{"id": "u1", "name": "adam"}])
    monkeypatch.setattr(app_module.jellyfin_auth, "authenticate",
                        lambda u, p: {"ok": True, "user": {"id": "u1", "name": "adam",
                                                            "is_administrator": False,
                                                            "is_disabled": False}})
    client.post("/login", data={"username": "adam", "password": "pw"})
    return client


def test_search_requires_a_signed_in_visitor(client):
    """The result set reveals the whole library, and an open search box wired to two
    external APIs is a denial-of-service amplifier."""
    assert client.get("/search").status_code == 302
    assert client.post("/search/request", data={}).status_code == 302


def test_a_signed_in_visitor_can_reach_search(visitor):
    assert visitor.get("/search").status_code == 200


def test_search_is_not_linked_for_signed_out_visitors(client, isolated_db):
    db.create_integration({"name": "Jellyfin", "kind": "jellyfin", "base_url": "http://x",
                            "api_key": "k", "enabled": 1})
    body = client.get("/").data
    assert b'href="/search"' not in body and b'href="/media"' not in body


def test_search_is_reached_from_the_media_tab_for_a_signed_in_visitor(visitor):
    """No tab of its own: the box sits at the head of the Media tab and submits to
    /search, which was always its own route."""
    assert b'href="/media"' in visitor.get("/").data
    assert b'action="/search"' in visitor.get("/media").data
    assert b'href="/search"' not in visitor.get("/").data


def test_searching_is_rate_limited_per_session(visitor, monkeypatch):
    """Per session rather than process-global, unlike the login and report limiters:
    this route is already behind a sign-in, so the meaningful unit is "this person" -
    and a global counter would let one enthusiastic searcher lock everybody out."""
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 2)
    monkeypatch.setattr(media_search, "search",
                        lambda q, jellyfin_user_id=None: {"results": [], "errors": {},
                                                           "available": True})
    for _ in range(2):
        assert b"lot of searching" not in visitor.get("/search?q=dune").data
    assert b"lot of searching" in visitor.get("/search?q=dune").data


def _empty_search(monkeypatch):
    calls = []
    monkeypatch.setattr(media_search, "search",
                        lambda q, jellyfin_user_id=None: calls.append(q) or {
                            "results": [], "errors": {}, "available": True})
    return calls


def test_replaying_an_older_cookie_does_not_reset_the_rate_limit(visitor, monkeypatch):
    """The limit used to live in the session cookie, so sending back a cookie from
    before the searches reset it - 160 outbound searches against a limit of 40. It is
    server-side now, keyed on the Jellyfin user."""
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 2)
    calls = _empty_search(monkeypatch)
    fresh_cookie = visitor.get_cookie("session").value
    for _ in range(2):
        visitor.get("/search?q=dune")
    visitor.set_cookie("session", fresh_cookie)
    assert b"lot of searching" in visitor.get("/search?q=dune").data
    assert len(calls) == 2


def test_the_limit_is_per_person_not_global(visitor, monkeypatch):
    """One enthusiastic searcher must not lock everybody else out."""
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 1)
    _empty_search(monkeypatch)
    visitor.get("/search?q=dune")
    assert b"lot of searching" in visitor.get("/search?q=dune").data
    with media_search.outbound_call("someone-else") as allowed:
        assert allowed is True


def test_the_window_slides(monkeypatch):
    """A sliding window, same numbers as before: calls older than the window stop
    counting, so the allowance comes back gradually rather than all at once."""
    media_search.clear_caches()  # no isolated_db here, so no automatic reset
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 2)
    monkeypatch.setattr(config, "SEARCH_RATE_WINDOW_SECONDS", 60)
    now = [1000.0]
    monkeypatch.setattr(media_search.time, "monotonic", lambda: now[0])
    for _ in range(2):
        with media_search.outbound_call("u1") as allowed:
            assert allowed
        now[0] += 20
    with media_search.outbound_call("u1") as allowed:
        assert not allowed          # t=1040: both calls still inside the window
    now[0] = 1061
    with media_search.outbound_call("u1") as allowed:
        assert allowed              # the first one (t=1000) has aged out
    with media_search.outbound_call("u1") as allowed:
        assert not allowed          # ...but the second (t=1020) hasn't


def test_a_full_house_is_answered_with_the_rate_limit_message(visitor, monkeypatch):
    """Each search can hold a request thread for the search timeout, so only a third of
    the pool may be searching at once. Past that, the answer is the same one a
    rate-limited visitor gets - and it doesn't cost them any of their allowance."""
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 1)
    calls = _empty_search(monkeypatch)
    held = [media_search._outbound_slots.acquire(blocking=False)
            for _ in range(media_search.MAX_CONCURRENT_OUTBOUND)]
    assert all(held)
    try:
        assert b"lot of searching" in visitor.get("/search?q=dune").data
        assert b"lot of searching" in visitor.get("/search/live?q=dune").data
        resp = visitor.get("/search/detail/movie/1", follow_redirects=True)
        assert b"lot of requests" in resp.data
        assert calls == []
    finally:
        for _ in held:
            media_search._outbound_slots.release()
    # Busy refusals didn't use up the one allowed search.
    assert b"lot of searching" not in visitor.get("/search?q=dune").data
    assert calls == ["dune"]


def test_concurrent_callers_beyond_the_cap_are_refused_not_queued():
    """Real threads, all arriving while the first few are still inside a slow call:
    exactly MAX_CONCURRENT_OUTBOUND get in and the rest are refused at once rather
    than waiting for a thread that may be held for the whole search timeout."""
    media_search.clear_caches()
    release = threading.Event()
    inside = threading.Barrier(media_search.MAX_CONCURRENT_OUTBOUND + 1)
    outcomes = []

    def caller(n):
        with media_search.outbound_call(f"user-{n}") as allowed:
            outcomes.append(allowed)
            if allowed:
                inside.wait(timeout=5)
                release.wait(timeout=5)

    threads = [threading.Thread(target=caller, args=(n,))
               for n in range(media_search.MAX_CONCURRENT_OUTBOUND)]
    for t in threads:
        t.start()
    inside.wait(timeout=5)                   # every slot is now held
    extra = [threading.Thread(target=caller, args=(100 + n,)) for n in range(3)]
    for t in extra:
        t.start()
    for t in extra:
        t.join(timeout=5)
    release.set()
    for t in threads:
        t.join(timeout=5)
    assert outcomes.count(True) == media_search.MAX_CONCURRENT_OUTBOUND
    assert outcomes.count(False) == 3
    with media_search.outbound_call("after") as allowed:
        assert allowed                        # and every slot came back


def test_a_slot_is_given_back_even_when_the_call_fails(visitor, monkeypatch):
    def boom(q, jellyfin_user_id=None):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(media_search, "search", boom)
    for _ in range(media_search.MAX_CONCURRENT_OUTBOUND + 1):
        with pytest.raises(RuntimeError), media_search.outbound_call("u1"):
            media_search.search("x")
    with media_search.outbound_call("u1") as allowed:
        assert allowed


def test_the_request_configuration_page_is_rate_limited_too(visitor, monkeypatch):
    """It makes live calls to Seerr and used to have no limit at all."""
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 1)
    calls = []
    monkeypatch.setattr(media_search, "request_configuration",
                        lambda *a, **k: calls.append(a) or None)
    assert visitor.get("/search/request/configure?media_type=movie&tmdb_id=1").status_code == 404
    resp = visitor.get("/search/request/configure?media_type=movie&tmdb_id=1", follow_redirects=True)
    assert b"lot of requests" in resp.data
    assert len(calls) == 1


def test_an_empty_query_does_not_count_against_the_limit(visitor, monkeypatch):
    """Otherwise loading the page repeatedly would exhaust someone's allowance without
    them having searched for anything."""
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 1)
    for _ in range(5):
        visitor.get("/search")
    assert b"lot of searching" not in visitor.get("/search?q=dune").data


def test_the_request_route_is_csrf_protected():
    """It's an authenticated write against another service, so it belongs in the
    protected set - a new public POST route is a deliberate decision, not a default."""
    assert app_module._csrf_required_for("/search/request", "POST") is True


# ---------------------------------------------------------------------------
# Why search can report Seerr down while the Integrations page says it's up
# ---------------------------------------------------------------------------
# A real report. The two facts come from genuinely different calls: /api/v1/status is
# served by Seerr itself, while /api/v1/search makes Seerr go out to TMDB. The timeouts
# are *not* the difference - search already gets the longer of the two - so the fix was
# to build something that measures both rather than widening anything.
def test_the_search_timeout_is_not_shorter_than_the_health_checks():
    """Pinning the thing that would otherwise be the obvious wrong guess."""
    assert config.SEARCH_TIMEOUT_SECONDS >= integrations.TIMEOUT


@pytest.mark.parametrize("exc, expected", [
    (integrations.requests.Timeout(), "timed out"),
    (integrations.requests.ConnectionError(), "couldn't be connected to"),
    (ValueError(), "answered with something that isn't JSON"),
])
def test_failures_are_described_in_words(exc, expected):
    """"Couldn't be reached" reads the same whether the server refused, hung, or
    answered 500 - and those have completely different fixes."""
    assert integrations.describe_request_error(exc) == expected


def test_an_http_error_names_its_status():
    class _R:
        status_code = 500
    assert "500" in integrations.describe_request_error(
        integrations.requests.HTTPError(response=_R()))


def test_a_rejected_api_key_is_called_out_specifically():
    class _R:
        status_code = 403
    assert "API key" in integrations.describe_request_error(
        integrations.requests.HTTPError(response=_R()))


def test_the_diagnosis_separates_a_healthy_seerr_from_a_broken_search(isolated_db, stub):
    """The exact reported symptom: status answers, search doesn't."""
    route("/api/v1/status", {"version": "2.1.0"})
    route("/api/v1/search", {"message": "TMDB unreachable"}, status=500)
    report = integrations.diagnose_seerr(stub, "k")
    healthy, searchable = report["checks"]
    assert healthy["ok"] is True
    assert searchable["ok"] is False and "500" in searchable["error"]
    assert "outbound internet" in report["verdict"]


def test_the_diagnosis_points_at_caching_when_both_calls_work(isolated_db, stub):
    """If both succeed now, the likely explanation is that the Integrations page was
    showing a cached result - it refreshes on the health-check interval, so the two were
    never looking at the same moment."""
    route("/api/v1/status", {"version": "2.1.0"})
    route("/api/v1/search", {"results": []})
    assert "cached" in integrations.diagnose_seerr(stub, "k")["verdict"]


def test_the_search_page_says_how_a_source_failed_not_just_that_it_did(visitor, monkeypatch):
    monkeypatch.setattr(media_search, "search",
                        lambda q, jellyfin_user_id=None: {
                            "results": [], "errors": {"Seerr": "timed out"}, "available": True})
    body = visitor.get("/search?q=dune").data
    assert b"Seerr timed out" in body


def test_the_diagnose_button_only_appears_for_seerr(client, isolated_db):
    _admin = client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    db.create_integration({"name": "Radarr", "kind": "arr", "base_url": "http://x",
                            "api_key": "k", "enabled": 1})
    assert b"Diagnose search" not in client.get("/admin/integrations").data
    db.create_integration({"name": "Seerr", "kind": "jellyseerr", "base_url": "http://x",
                            "api_key": "k", "enabled": 1})
    assert b"Diagnose search" in client.get("/admin/integrations").data


def test_diagnosing_a_non_seerr_integration_is_refused(client, isolated_db):
    client.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    iid = db.create_integration({"name": "Radarr", "kind": "arr", "base_url": "http://x",
                                  "api_key": "k", "enabled": 1})
    resp = client.post(f"/admin/integrations/{iid}/diagnose", follow_redirects=True)
    assert b"only apply to a Jellyseerr" in resp.data


# ---------------------------------------------------------------------------
# Incremental search: results while typing
# ---------------------------------------------------------------------------
def test_live_search_returns_a_fragment_not_a_whole_page(visitor, monkeypatch):
    """A server-rendered fragment, matching /api/incidents/more - this app has one JSON
    API (/api/status, for external consumers) and no client-side templating."""
    monkeypatch.setattr(media_search, "search",
                        lambda q, jellyfin_user_id=None: {
                            "results": [_sr("Dune", tmdb_id=1)], "errors": {}, "available": True})
    resp = visitor.get("/search/live?q=dune")
    assert resp.status_code == 200
    body = resp.data
    assert b"Dune" in body
    # A fragment, so none of the page chrome.
    assert b"<html" not in body and b"page-nav" not in body


def test_the_live_fragment_and_the_page_render_the_same_markup(visitor, monkeypatch):
    """They're the same template, so what appears while typing cannot drift from what
    appears after pressing Search."""
    monkeypatch.setattr(media_search, "search",
                        lambda q, jellyfin_user_id=None: {
                            "results": [_sr("Dune", tmdb_id=1)], "errors": {}, "available": True})
    fragment = visitor.get("/search/live?q=dune").data.decode()
    page = visitor.get("/search?q=dune").data.decode()
    assert fragment.strip() in page


def test_a_too_short_query_never_reaches_the_apis(visitor, monkeypatch):
    """Typing "dune" shouldn't search TMDB for "d". Enforced server-side because the
    client can't be trusted to."""
    called = []
    monkeypatch.setattr(media_search, "search",
                        lambda q, jellyfin_user_id=None: called.append(q) or {
                            "results": [], "errors": {}, "available": True})
    visitor.get("/search/live?q=du")
    assert called == []
    visitor.get("/search/live?q=dune")
    assert called == ["dune"]


def test_live_search_counts_against_the_same_rate_limit(visitor, monkeypatch):
    """It makes exactly the same outbound calls as a submitted search, so it can't have
    a free pass."""
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 2)
    monkeypatch.setattr(media_search, "search",
                        lambda q, jellyfin_user_id=None: {
                            "results": [], "errors": {}, "available": True})
    for _ in range(2):
        assert b"lot of searching" not in visitor.get("/search/live?q=dune").data
    assert b"lot of searching" in visitor.get("/search/live?q=dune").data


def test_live_search_requires_a_signed_in_visitor(client, isolated_db):
    assert client.get("/search/live?q=dune").status_code == 302


def test_the_search_page_carries_what_the_live_script_needs(visitor):
    body = visitor.get("/search").data
    assert b'id="search-results"' in body
    assert b'data-live-url="/search/live"' in body
    assert b'data-min-length=' in body


# ---------------------------------------------------------------------------
# The detail page
# ---------------------------------------------------------------------------
def test_the_detail_page_shows_overview_and_genres(visitor, stub):
    _configure(stub, jellyfin=False)
    route("/api/v1/movie/1399", {
        "title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg",
        "overview": "A noble family becomes embroiled in a war.",
        "genres": [{"id": 1, "name": "Science Fiction"}], "runtime": 155, "voteAverage": 8.0,
    })
    resp = visitor.get("/search/detail/movie/1399")
    assert resp.status_code == 200
    assert b"Dune" in resp.data
    assert b"noble family" in resp.data
    assert b"Science Fiction" in resp.data


def test_an_unresolvable_detail_404s(visitor, stub):
    _configure(stub, jellyfin=False)
    assert visitor.get("/search/detail/movie/9999").status_code == 404


def test_the_detail_page_requires_a_signed_in_visitor(client):
    assert client.get("/search/detail/movie/1").status_code == 302


def test_the_detail_page_counts_against_the_rate_limit(visitor, stub, monkeypatch):
    _configure(stub, jellyfin=False)
    route("/api/v1/movie/1", {"title": "X", "releaseDate": "2020-01-01"})
    monkeypatch.setattr(config, "SEARCH_RATE_LIMIT", 1)
    visitor.get("/search/detail/movie/1")
    resp = visitor.get("/search/detail/movie/1", follow_redirects=True)
    assert b"lot of requests" in resp.data


def test_the_detail_page_carries_library_status_from_the_query_string(visitor, stub):
    _configure(stub, jellyfin=False)
    route("/api/v1/movie/1", {"title": "X", "releaseDate": "2020-01-01"})
    resp = visitor.get("/search/detail/movie/1?requested=1")
    assert b"Already requested" in resp.data


# ---------------------------------------------------------------------------
# Request configuration page - seasons for everyone, root folder/profile/tags
# only for a browser that's also signed in as the portal admin
# ---------------------------------------------------------------------------
def test_the_configure_page_shows_seasons_to_a_plain_visitor(visitor, stub):
    _configure(stub, jellyfin=False)
    route("/api/v1/tv/1399", {"name": "Foundation", "firstAirDate": "2021-09-24",
                               "seasons": [{"seasonNumber": 0, "episodeCount": 3},
                                           {"seasonNumber": 1, "episodeCount": 10}]})
    resp = visitor.get("/search/request/configure?media_type=tv&tmdb_id=1399")
    assert resp.status_code == 200
    assert b"Season 1" in resp.data
    assert b"Season 0" not in resp.data          # specials excluded, matching "all"
    assert b"root_folder" not in resp.data       # admin-only fields absent


def test_the_configure_page_shows_admin_fields_when_also_admin_logged_in(visitor, stub):
    _configure(stub, jellyfin=False)
    visitor.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    route("/api/v1/movie/1", {"title": "X", "releaseDate": "2020-01-01"})
    route("/api/v1/service/radarr", [{"id": 0, "name": "Radarr", "isDefault": True}])
    route("/api/v1/service/radarr/0", {
        "server": {"activeProfileId": 6, "activeDirectory": "/movies"},
        "profiles": [{"id": 6, "name": "HD-1080p"}],
        "rootFolders": [{"id": 1, "path": "/movies"}],
        "tags": [],
    })
    resp = visitor.get("/search/request/configure?media_type=movie&tmdb_id=1")
    assert b"Root folder" in resp.data
    assert b"/movies" in resp.data
    assert b"HD-1080p" in resp.data


def test_the_configure_page_404s_for_an_unresolvable_item(visitor, stub):
    _configure(stub, jellyfin=False)
    assert visitor.get("/search/request/configure?media_type=movie&tmdb_id=9999").status_code == 404


def test_a_plain_visitors_post_cannot_smuggle_in_admin_only_fields(visitor, stub, monkeypatch):
    """The configuration page never renders root folder/profile/tags for a non-admin
    visitor - but a forged POST must not be able to set them anyway."""
    _configure(stub, jellyfin=False)
    sent = {}
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda url, key, mt, tid, uid=None, seasons=None, root_folder=None,
                               profile_id=None, tags=None:
                        sent.update({"root_folder": root_folder, "profile_id": profile_id,
                                     "tags": tags}))
    visitor.post("/search/request", data={
        "media_type": "movie", "tmdb_id": "1", "root_folder": "/sneaky",
        "profile_id": "99", "tags": ["1"]})
    assert sent == {"root_folder": None, "profile_id": None, "tags": None}


def test_an_admin_signed_in_visitors_post_honours_admin_fields(visitor, stub, monkeypatch):
    _configure(stub, jellyfin=False)
    visitor.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sent = {}
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda url, key, mt, tid, uid=None, seasons=None, root_folder=None,
                               profile_id=None, tags=None:
                        sent.update({"root_folder": root_folder, "profile_id": profile_id}))
    visitor.post("/search/request", data={
        "media_type": "movie", "tmdb_id": "1", "root_folder": "/movies", "profile_id": "6"})
    assert sent == {"root_folder": "/movies", "profile_id": "6"}


def test_selected_seasons_are_sent_as_a_list_of_ints(visitor, stub, monkeypatch):
    _configure(stub, jellyfin=False)
    sent = {}
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda url, key, mt, tid, uid=None, seasons=None, root_folder=None,
                               profile_id=None, tags=None: sent.update({"seasons": seasons}))
    visitor.post("/search/request", data={"media_type": "tv", "tmdb_id": "1",
                                           "seasons": ["1", "2"]})
    assert sent["seasons"] == [1, 2]


def test_the_same_submission_twice_only_reaches_seerr_once(visitor, stub, monkeypatch):
    """A refresh, a back-and-resubmit, or a double-click that outran the disabled
    button. The second one must not become a second request row in Seerr."""
    _configure(stub, jellyfin=False)
    calls = []
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda url, key, mt, tid, uid=None, **kw: calls.append(tid))
    data = {"media_type": "tv", "tmdb_id": "1399", "seasons": ["1", "2"]}
    visitor.post("/search/request", data=dict(data))
    visitor.post("/search/request", data=dict(data))
    assert len(calls) == 1

    # A *different* selection of the same series is a genuinely different request and
    # must still go through - the guard is against the same submission arriving twice,
    # not against asking for more of something.
    visitor.post("/search/request", data={"media_type": "tv", "tmdb_id": "1399",
                                           "seasons": ["3"]})
    assert len(calls) == 2


def test_a_failed_submission_can_be_retried_immediately(visitor, stub, monkeypatch):
    """The guard exists to stop a *successful* request happening twice. Locking a title
    out for a minute because Seerr happened to be down for one press would be worse
    than the problem it solves."""
    _configure(stub, jellyfin=False)
    calls = []

    def down(url, key, mt, tid, uid=None, **kw):
        calls.append(tid)
        raise integrations.requests.RequestException("down")

    monkeypatch.setattr(integrations, "request_via_seerr", down)
    data = {"media_type": "movie", "tmdb_id": "1"}
    visitor.post("/search/request", data=dict(data))
    visitor.post("/search/request", data=dict(data))
    assert len(calls) == 2


def test_a_mangled_season_value_is_refused_rather_than_silently_dropped(
        visitor, stub, monkeypatch):
    """The route used to filter with `if s.isdigit()`, which turns a mangled submission
    into a *partial* one - a series quietly requested with some of its seasons and
    nothing anywhere saying so."""
    _configure(stub, jellyfin=False)
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    resp = visitor.post("/search/request", data={"media_type": "tv", "tmdb_id": "1",
                                                  "seasons": ["1", "two"]},
                        follow_redirects=True)
    assert b"didn&#39;t make sense" in resp.data or b"didn't make sense" in resp.data


# ---------------------------------------------------------------------------
# The HTTP 400: a space encoded as "+" rather than "%20"
# ---------------------------------------------------------------------------
# Confirmed against a real instance, from the diagnostic's own output:
#   query=Harry+Potter -> HTTP 400
#   "Parameter 'query' must be url encoded. Its value may not contain reserved
#    characters."
# Seerr proxies search to TMDB, and TMDB rejects "+" as a reserved character. requests'
# default param encoding uses "+" for a space, so single-word searches worked and every
# multi-word one failed.
class _TmdbStrictSeerr(BaseHTTPRequestHandler):
    """Rejects a "+" in the query exactly as TMDB does."""
    seen = []

    def do_GET(self):
        raw_query = self.path.split("?", 1)[1] if "?" in self.path else ""
        _TmdbStrictSeerr.seen.append(raw_query)
        if "+" in raw_query:
            body = json.dumps({
                "message": "Parameter 'query' must be url encoded. Its value may not "
                           "contain reserved characters."}).encode()
            self.send_response(400)
        else:
            body = json.dumps({"results": []}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def strict_seerr():
    _TmdbStrictSeerr.seen = []
    server = HTTPServer(("127.0.0.1", 0), _TmdbStrictSeerr)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_a_multi_word_search_is_percent_encoded(strict_seerr):
    """The regression test for the reported bug: this exact call used to 400."""
    integrations.search_seerr(strict_seerr, "k", "Harry Potter")
    assert "query=Harry%20Potter" in _TmdbStrictSeerr.seen[0]
    assert "+" not in _TmdbStrictSeerr.seen[0]


@pytest.mark.parametrize("term", [
    "Harry Potter",          # the reported one
    "Fast & Furious",        # an ampersand would otherwise start a new parameter
    "L'Étranger",            # apostrophe plus non-ASCII
    "9 1/2 Weeks",           # a slash
])
def test_awkward_search_terms_survive_encoding(strict_seerr, term):
    integrations.search_seerr(strict_seerr, "k", term)
    assert "+" not in _TmdbStrictSeerr.seen[-1]


def test_the_diagnostic_sends_the_same_request_search_does(strict_seerr):
    """It stops being a diagnostic the moment it differs from the real call - which is
    precisely why the first version reported "both calls succeeded" while searching was
    broken: it happened to use a single-word query."""
    report = integrations.diagnose_seerr(strict_seerr, "k", "Harry Potter")
    search_check = report["checks"][1]
    assert search_check["ok"] is True
    assert "query=Harry%20Potter" in search_check["url"]


def test_a_single_word_query_worked_all_along(strict_seerr):
    """Why this went unnoticed: "test" has nothing to encode."""
    integrations.search_seerr(strict_seerr, "k", "test")
    assert _TmdbStrictSeerr.seen[0] == "query=test&page=1"


@pytest.mark.parametrize("seasons", [["1", "²"], ["١"], ["9" * 5000]])
def test_a_unicode_or_absurd_season_number_is_refused_not_a_500(visitor, stub, monkeypatch, seasons):
    """str.isdigit() accepts "²" and Arabic-Indic digits, which int() then rejected with
    a 500. They now get the same refusal as any other mangled season value."""
    _configure(stub, jellyfin=False)
    calls = []
    monkeypatch.setattr(integrations, "request_via_seerr", lambda *a, **k: calls.append(a))
    resp = visitor.post("/search/request", data={"media_type": "tv", "tmdb_id": "1",
                                                  "seasons": seasons}, follow_redirects=True)
    assert resp.status_code == 200
    if seasons == ["9" * 5000]:
        # ASCII digits, so a valid shape: clamped rather than refused, and Seerr is the
        # one that says no to a season that doesn't exist.
        assert len(calls) == 1
    else:
        assert b"didn&#39;t make sense" in resp.data or b"didn't make sense" in resp.data
        assert calls == []


@pytest.mark.parametrize("field", [{"profile_id": "²"}, {"tags": ["1", "²"]}, {"profile_id": "-3"}])
def test_a_mangled_admin_request_field_is_refused_not_a_500(visitor, stub, monkeypatch, field):
    _configure(stub, jellyfin=False)
    visitor.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    calls = []
    monkeypatch.setattr(integrations, "request_via_seerr", lambda *a, **k: calls.append(a))
    resp = visitor.post("/search/request", data={"media_type": "movie", "tmdb_id": "1", **field},
                        follow_redirects=True)
    assert resp.status_code == 200
    assert b"didn&#39;t make sense" in resp.data or b"didn't make sense" in resp.data
    assert calls == []


def test_valid_admin_request_fields_still_go_through_unchanged(visitor, stub, monkeypatch):
    _configure(stub, jellyfin=False)
    visitor.post("/admin/login", data={"password": "testpass1234", "confirm": "testpass1234"})
    sent = {}
    monkeypatch.setattr(integrations, "request_via_seerr",
                        lambda url, key, mt, tid, uid=None, seasons=None, root_folder=None,
                               profile_id=None, tags=None:
                        sent.update({"profile_id": profile_id, "tags": tags}))
    visitor.post("/search/request", data={"media_type": "movie", "tmdb_id": "1",
                                           "profile_id": "6", "tags": ["1", "2"]})
    assert sent == {"profile_id": "6", "tags": ["1", "2"]}
