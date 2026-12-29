"""The web player's route: shapes, atomic edits, and when the official API takes over."""

import base64
import json

import httpx
import pytest

from core import archive, quota
from core.spotify_client import SpotifyClient, connect
from core.web_client import SESSION_KEY, WebClient
from core.web_session import FALLBACK, NotSent, WebSession, one_time_code
from tests.gate_store import GateStore

A, B, C = ("4y1LsJpmMti1PfRQV9AWWe", "7hQJA50XrCWABAu5v6QZ4i", "6kopmMZiyLmw7h66uXcXR7")
URI = "spotify:track:{}".format
GID = "9575f64a6d7c4f60ac344a5ac51c14d2"
PAGE = (
    '<script id="appServerConfig" type="text/plain">'
    + base64.b64encode(b'{"clientVersion":"1.2.3.g99"}').decode()
    + '</script><script src="https://cdn.test/web-player/web-player.1.js"></script>'
)
OPERATIONS = (
    "fetchLibraryTracks fetchPlaylist getTrack profileAttributes addToLibrary removeFromLibrary "
    "assistedCurationSearch"
)


class Web:
    """The web player's servers, holding one playlist and the liked songs."""

    def __init__(self):
        self.playlist, self.liked, self.revision = [A, B, C], [B, A], 1
        self.calls, self.fail, self.official = [], {}, []

    def __call__(self, request):
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        for part, response in self.fail.items():
            if part in str(request.url):
                if isinstance(response, Exception):
                    raise response
                return response
        host = request.url.host
        if host in ("api.spotify.com", "accounts.spotify.com"):
            self.official.append(f"{request.method} {path}")
            return httpx.Response(200, json={"access_token": "t", "snapshot_id": "official"})
        if host == "github.com":
            return httpx.Response(404)
        if path == "/api/token":
            assert "sp_dc=dc" in request.headers["Cookie"]
            return httpx.Response(
                200,
                json={
                    "accessToken": "acc",
                    "clientId": "cid",
                    "accessTokenExpirationTimestampMs": 9e12,
                },
            )
        if host == "open.spotify.com":
            return httpx.Response(200, text=PAGE)
        if host == "clienttoken.spotify.com":
            return httpx.Response(200, json={"granted_token": {"token": "ct", "expires_in": 9000}})
        if host == "cdn.test":
            rows = (f'"{op}","query","{"a" * 64}"' for op in OPERATIONS.split())
            return httpx.Response(200, text=";".join(rows))
        assert request.headers["Authorization"] == "Bearer acc"
        assert request.headers["Client-Token"] == "ct"
        if host == "api-partner.spotify.com":
            return httpx.Response(200, json={"data": self.query(request.url.params)})
        if path.startswith("/metadata/4/track/"):
            return httpx.Response(200, json=self.metadata(path))
        if path.endswith("/rootlist"):
            return httpx.Response(200, json=self.rootlist())
        if path.endswith("/rootlist/changes"):
            self.library_edit = path, json.loads(request.content)
            return httpx.Response(200, json={"revision": "root2"})
        if path.endswith("/changes"):
            self.apply(json.loads(request.content))
        return httpx.Response(200, json=self.contents())

    def contents(self):
        return {
            "revision": f"r{self.revision}",
            "length": len(self.playlist),
            "attributes": {"name": "p", "description": "d", "picture": "q2dwbAAA"},
            "ownerUsername": "me",
            "contents": {"items": [{"uri": URI(i)} for i in self.playlist]},
        }

    def rootlist(self):
        return {
            "revision": "root1",
            "length": 2,
            "contents": {
                "items": [{"uri": "spotify:start-group:x:folder"}, {"uri": "spotify:playlist:P"}],
                "metaItems": [{}, self.contents()],
            },
        }

    def metadata(self, path):
        return {
            "name": "Song",
            "duration": 1000,
            "artist": [{"name": "Artist"}],
            "external_id": [{"type": "upc", "id": "1"}, {"type": "isrc", "id": "ussm18300548"}],
            "album": {
                "name": "Album",
                "type": "EP",
                "artist": [{"name": "Artist"}],
                "date": {"year": 1983, "month": 1},
            },
        }

    def query(self, params):
        v, op = json.loads(params["variables"]), params["operationName"]
        assert json.loads(params["extensions"])["persistedQuery"]["sha256Hash"] == "a" * 64
        if op == "fetchLibraryTracks":
            rows = [
                {
                    "addedAt": {"isoString": "2026-12-21T04:14:07Z"},
                    "track": {"_uri": URI(i), "data": {"playability": {"playable": i != B}}},
                }
                for i in self.liked[v["offset"] : v["offset"] + v["limit"]]
            ]
            return {"me": {"library": {"tracks": {"totalCount": len(self.liked), "items": rows}}}}
        if op == "fetchPlaylist":
            rows = [
                {
                    "addedAt": {"isoString": "2026-12-04T08:16:30.721Z"},
                    "itemV2": {
                        "data": {
                            "__typename": "Track",
                            "uri": URI(i),
                            "playability": {"playable": True},
                        }
                    },
                }
                for i in self.playlist[v["offset"] : v["offset"] + v["limit"]]
            ]
            return {"playlistV2": {"content": {"totalCount": len(self.playlist), "items": rows}}}
        if op == "getTrack":
            return {"trackUnion": {"playability": {"playable": v["uri"] == URI(C)}}}
        if op == "assistedCurationSearch":
            self.searched = v["term"]
            rows = [{"item": {"data": {"uri": URI(i)}}} for i in (C, A)]
            return {"searchV2": {"tracksV2": {"items": rows}}}
        if op == "profileAttributes":
            return {"me": {"profile": {"username": "me"}}}
        ids = [u.split(":")[2] for u in v["libraryItemUris"]]
        kept = [i for i in self.liked if i not in ids]
        self.liked = ids + kept if op == "addToLibrary" else kept
        return {"done": True}

    def apply(self, body):
        assert body["baseRevision"] == f"r{self.revision}"
        for op in body["deltas"][0]["ops"]:
            if op["kind"] == "REM":
                start = op["rem"]["fromIndex"]
                assert start + op["rem"]["length"] <= len(self.playlist)
                del self.playlist[start : start + op["rem"]["length"]]
            elif op["kind"] == "ADD":
                add = op["add"]
                at = len(self.playlist) if add.get("addLast") else add["fromIndex"]
                self.playlist[at:at] = [i["uri"].split(":")[2] for i in add["items"]]
            elif op["kind"] == "MOV":
                m = op["mov"]
                row = self.playlist.pop(m["fromIndex"])
                self.playlist.insert(m["toIndex"] - (m["toIndex"] > m["fromIndex"]), row)
        self.revision += 1


@pytest.fixture
def web():
    return Web()


@pytest.fixture
def store(monkeypatch):
    store = GateStore()
    monkeypatch.setattr(archive, "_shared", lambda s: store)
    return store


@pytest.fixture
def configured(settings, store):
    return settings.model_copy(update={"spotify_sp_dc": "dc", "spotify_sp_t": "dev"})


def client(settings, web):
    http = httpx.Client(transport=httpx.MockTransport(web), follow_redirects=True)
    made = WebClient(settings, http=http)
    made.web._http = http
    return made


def test_one_time_code_matches_spogo():
    # From spogo's own totpFromSecret for the version 61 secret.
    assert FALLBACK[0] == 61
    assert one_time_code(FALLBACK[1], 1700000000) == "371599"


def test_connect_uses_the_web_player_only_with_its_cookies(settings, configured):
    assert type(connect(settings)) is SpotifyClient
    assert type(connect(configured)) is WebClient


def test_another_workspace_never_gets_the_owners_cookies(configured, monkeypatch):
    from core import workspaces

    monkeypatch.setattr(workspaces, "_registry", lambda s: {"friend": {}})
    assert workspaces.settings_for(configured, "friend").spotify_sp_dc == ""
    assert workspaces.settings_for(configured, "default").spotify_sp_dc == "dc"


def test_reads_have_the_official_shapes(configured, web):
    spotify = client(configured, web)
    track = {
        "id": A,
        "uri": URI(A),
        "name": "Song",
        "is_local": False,
        "is_playable": True,
        "external_ids": {"isrc": "USSM18300548"},
        "duration_ms": 1000,
        "artists": [{"name": "Artist"}],
        "album": {
            "name": "Album",
            "album_type": "single",
            "release_date": "1983-01",
            "release_date_precision": "month",
            "artists": [{"name": "Artist"}],
            "ep": True,
        },
    }
    page = spotify.get_recent_likes("US")
    assert page["items"][1] == {"added_at": "2026-12-21T04:14:07Z", "track": track}
    assert (page["total"], page["offset"], page["next"]) == (2, 0, None)
    assert page["items"][0]["track"]["is_playable"] is False
    assert spotify.get_liked("US") == page["items"]
    items = spotify.get_playlist_items("P", "US")
    assert items[0] == {"added_at": "2026-12-04T08:16:30Z", "item": track}
    assert spotify.get_playlists() == [
        {
            "id": "P",
            "name": "p",
            "description": "d",
            "snapshot_id": "r1",
            "owner": {"id": "me"},
            "images": [{"url": "https://i.scdn.co/image/ab67706c0000"}],
        }
    ]
    assert spotify.get_playlist("P") == spotify.get_playlists()[0]
    assert spotify.get_track(A, "US") == {**track, "is_playable": False}
    assert web.official == []
    assert web.calls.count(f"GET /metadata/4/track/{GID}") == 1


def test_a_track_cached_before_eps_and_album_artists_were_kept_is_read_again_only_when_asked(
    configured, web, store
):
    spotify = client(configured, web)
    spotify.get_recent_likes("US")
    del spotify._tracks[A]["album"]["artists"]
    web.calls.clear()
    spotify.get_recent_likes("US")
    assert not [c for c in web.calls if "/metadata/" in c]
    assert [t["album"]["ep"] for t in spotify.find_tracks("isrc:USSM18300548", "US")] == [True] * 2
    assert web.calls.count(f"GET /metadata/4/track/{GID}") == 1
    assert "is_playable" not in spotify.find_tracks("x", "US")[0]  # no lookup per hit


def test_search_returns_complete_tracks_in_rank_order(configured, web):
    spotify = client(configured, web)
    found = spotify.search_isrc("USSM18300548", "US")
    assert web.searched == "isrc:USSM18300548"
    assert [(t["id"], t["is_playable"]) for t in found] == [(C, True), (A, False)]
    assert {t["external_ids"]["isrc"] for t in found} == {"USSM18300548"}
    spotify.search_track("Song", "Artist", "US")
    assert web.searched == "track:Song artist:Artist"
    assert not web.official


def test_long_lists_are_read_in_pages(configured, web):
    web.liked = [A] * 501
    assert len(client(configured, web).get_liked("US")) == 501


def test_edits_are_atomic_and_return_the_new_snapshot(configured, web):
    spotify = client(configured, web)
    assert spotify.add_items("P", [URI(A)], position=1) == "r2"
    assert web.playlist == [A, A, B, C]
    spotify.add_items("P", [URI(B)])
    assert web.playlist == [A, A, B, C, B]
    spotify.remove_items("P", [URI(A), URI(B)])
    assert web.playlist == [C]
    spotify.replace_items("P", [URI(A), URI(B), URI(C)])
    assert web.playlist == [A, B, C]
    spotify.reorder_items("P", 0, 3)
    assert web.playlist == [B, C, A]
    before = web.revision
    assert spotify.remove_items("P", [URI("missing")]) == f"r{before}"
    assert web.revision == before
    spotify.like([URI(C)])
    assert web.liked == [C, B, A]
    spotify.unlike([URI(B)])
    assert web.liked == [C, A]
    assert web.official == []


def test_folders_exist_only_on_the_web_route(configured, web):
    spotify = client(configured, web)
    uris = ["spotify:start-group:x:folder", "spotify:playlist:P"]
    assert spotify.get_library_list() == ("root1", uris, {})
    web.contents = lambda made=web.contents: {**made(), "ownerUsername": "you"}
    assert spotify.get_library_list()[2] == {"P": {"name": "p", "owner": "you"}}
    ops = [{"kind": "MOV", "mov": {"fromIndex": 1, "length": 1, "toIndex": 0}}]
    spotify.edit_library_list("root1", ops)
    path, body = web.library_edit
    assert path == "/playlist/v2/user/me/rootlist/changes"
    assert body["baseRevision"] == "root1" and body["deltas"][0]["ops"] == ops
    web.fail["rootlist"] = httpx.Response(400)
    assert spotify.get_library_list() is None
    with pytest.raises(NotSent):
        spotify.edit_library_list("root1", ops)
    assert web.official == []


def test_the_session_is_shared_encrypted_between_processes(configured, web, store):
    client(configured, web).get_recent_likes("US")
    assert b"acc" not in store.objects[SESSION_KEY]
    web.calls.clear()
    client(configured, web).get_recent_likes("US")
    assert web.calls == ["POST /pathfinder/v1/query"]


def test_a_stale_token_is_renewed_once(configured, web):
    spotify = client(configured, web)
    spotify.get_recent_likes("US")
    seen = []

    def expire_once(request):
        if request.url.host == "api-partner.spotify.com" and not seen:
            seen.append(1)
            return httpx.Response(401)
        return web(request)

    spotify.web._http = httpx.Client(transport=httpx.MockTransport(expire_once))
    assert spotify.get_recent_likes("US")["total"] == 2
    assert web.official == []


@pytest.mark.parametrize("status", [400, 403, 429])
def test_a_refused_write_goes_to_the_official_api(configured, web, status):
    web.fail["/changes"] = httpx.Response(status)
    assert client(configured, web).add_items("P", [URI(A)], 0) == "official"
    assert web.official[-1] == "POST /v1/playlists/P/items"
    assert web.playlist == [A, B, C]


@pytest.mark.parametrize(
    "outcome", [httpx.Response(500), httpx.Response(408), httpx.ReadTimeout("late")]
)
def test_a_write_with_an_unknown_outcome_is_never_sent_again(configured, web, outcome):
    web.fail["/changes"] = outcome
    with pytest.raises((httpx.HTTPStatusError, httpx.ReadTimeout)):
        client(configured, web).add_items("P", [URI(A)], 0)
    assert web.official == []
    assert web.calls.count("POST /playlist/v2/playlist/P/changes") == 1


def test_an_unreadable_playlist_is_edited_through_the_official_api(configured, web):
    web.fail["/playlist/v2/playlist/P"] = httpx.Response(503)
    assert client(configured, web).add_items("P", [URI(A)], 0) == "official"


@pytest.mark.parametrize("outcome", [httpx.Response(503), httpx.ConnectError("down")])
def test_a_failed_read_falls_back(configured, web, outcome):
    web.fail["pathfinder"] = outcome
    assert client(configured, web).get_recent_likes("US")["snapshot_id"] == "official"


def test_an_ended_session_closes_the_route_until_it_works_again(configured, web, monkeypatch):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    assert quota.web_open(configured, now)
    web.fail["open.spotify.com/api/token"] = httpx.Response(
        200, json={"isAnonymous": True, "accessToken": "x"}
    )
    client(configured, web).get_recent_likes("US")
    assert quota.web_ended(configured)
    assert not quota.web_open(configured, now)
    web.calls.clear()
    client(configured, web).get_recent_likes("US")
    assert "GET /api/token" not in web.calls
    later = now + timedelta(hours=1)
    assert quota.web_open(configured, later)
    web.fail.clear()
    quota.close_web(configured, now, ended=True)
    client(configured, web).get_recent_likes("US")
    assert not quota.web_ended(configured)


def test_official_gates_hold_nothing_the_web_route_serves(configured, settings):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    until = (now + timedelta(hours=3)).isoformat()
    archive.extend_spotify_gate(settings, until, quota.gate_key("playlist-write"))
    assert quota.retry_at(settings, now, quota.ADDS) == until
    assert quota.retry_at(configured, now, quota.ADDS) is None
    quota.close_web(configured, now + timedelta(minutes=15), ended=False)
    assert quota.retry_at(configured, now, quota.ADDS) == until


def test_session_reads_the_published_code_secret_first(web):
    web.fail["github.com"] = httpx.Response(200, json={"59": [1], "62": [2, 3]})
    session = WebSession("dc", "dev", httpx.Client(transport=httpx.MockTransport(web)))
    assert session._secret() == (62, [2, 3])


def test_the_route_notes_what_the_alerts_need(configured, web):
    from core import alerts

    client(configured, web).get_recent_likes("US")
    assert alerts._noted == {"web": None, "signin": None}
    web.fail["pathfinder"] = httpx.Response(400)
    client(configured, web).get_recent_likes("US")
    assert alerts._noted["web"] == "HTTP 400 (read)"
    alerts._noted.clear()
    web.fail = {
        "open.spotify.com/api/token": httpx.Response(
            200, json={"isAnonymous": True, "accessToken": "x"}
        )
    }
    archive.delete(configured, SESSION_KEY)
    client(configured, web).get_recent_likes("US")
    assert alerts._noted == {"signin": "the Spotify browser session has ended (read)"}
