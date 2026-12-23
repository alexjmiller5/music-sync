"""A new song reaches its smart playlists at once, and neither lane can undo the other."""

import gzip
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from core import archive, capture_clients, curation, lane, quota, run, sorting, spotify_cache
from core.hub import HubError
from core.model import Mirror, Playlist
from core.spotify_client import SpotifyAuthError, SpotifyClient, connect
from tests.test_release_regressions import archive_store as archive_store
from tests.test_capture import INBOX, FakeSpotify, ScopedHub, track

NOW = datetime(2030, 1, 2, tzinfo=timezone.utc)
ISRC = "USAAA2600001"
RAP = {"v": 1, "deezer_genres_any": ["Rap/Hip Hop"]}
NEW = {"v": 1, "first_year": {"gte": 2000}, "not_matches_rule_ids": ["RAP"]}
SHAZAM = {"v": 1, "captured_by": "shazam", "include_unliked": True}


def smart(pid, rule):
    return {"id": pid, "name": pid.lower(), "kind": "smart", "rule": rule, "pinned": 1}


class Hub(ScopedHub):
    failed = ()

    def __init__(self, *, genres=(), liked=1, extra=(), **kw):
        song = {
            "id": ISRC,
            "liked": liked,
            "liked_at": "2030-01-01T00:00:00.000Z" if liked else None,
            "first_seen": "2030-01-01T00:00:00.000Z",
            "spotify_ids": ["a"],
            "first_year": 2020,
            "deezer_genres": list(genres),
        }
        super().__init__(
            [*INBOX, smart("RAP", RAP), smart("NEW", NEW), smart("SHZ", SHAZAM), *extra],
            songs=[song, *kw.get("songs", ())],
            memberships=kw.get("memberships", ()),
        )
        self.queries = []
        self.tables["provenance"].append(
            {
                "id": "e",
                "from_kind": "shazam",
                "from_ref": "1",
                "to_kind": "songs",
                "to_ref": ISRC,
                "rel": "imported_from",
            }
        )

    def derive(self, table, ids, col=None):
        return {"derived": 0, "failed": list(self.failed)}


def adds(sp):
    return sorted(call[1] for call in sp.calls if call[0] == "add")


def song():
    return track("a", "Song", "Artist", ISRC)


def sort(settings, hub, sp, now=NOW):
    return sorting.drain(settings, sp, hub, now)


@pytest.mark.parametrize(
    "genres,liked,expected",
    [(["Rap/Hip Hop"], 1, ["RAP", "SHZ"]), ([], 1, ["NEW", "SHZ"]), ([], 0, ["SHZ"])],
)
def test_a_new_song_lands_on_top_of_every_match(settings, genres, liked, expected):
    sp, hub = FakeSpotify([song()]), Hub(genres=genres, liked=liked)
    sorting.enqueue(settings, ISRC, song())
    assert sort(settings, hub, sp) == {"sorted": 1, "waiting": 0}
    assert adds(sp) == expected and set(sp.positions) == {0}
    pushed = {r["playlist_id"] for t, rows in hub.pushed if t == "playlist_songs" for r in rows}
    assert pushed == set(expected)
    assert len(lane.keys(settings)) == len(expected)
    assert sort(settings, hub, sp) == {"sorted": 0, "waiting": 0}, "nothing left to do"


def test_a_song_already_in_a_playlist_is_not_added_twice(settings):
    for deleted in (None, "2030-01-01T00:00:00.000Z"):
        member = {"id": f"SHZ:{ISRC}", "playlist_id": "SHZ", "song_id": ISRC}
        member |= {"spotify_track_id": "a", "deleted_at": deleted}
        sp, hub = FakeSpotify([song()]), Hub(liked=0, memberships=[member])
        sorting.enqueue(settings, ISRC, song())
        sort(settings, hub, sp)
        assert adds(sp) == ([] if deleted is None else ["SHZ"])


def test_genre_lists_wait_for_the_lookup_but_others_do_not(settings):
    sp, hub = FakeSpotify([song()]), Hub()
    hub.failed = [{"id": ISRC, "col": "deezer_genres"}]
    sorting.enqueue(settings, ISRC, song())
    assert sort(settings, hub, sp)["waiting"] == 1
    assert adds(sp) == ["SHZ"]
    assert sort(settings, hub, sp)["waiting"] == 1 and adds(sp) == ["SHZ"], "backs off"
    hub.failed, hub.tables["songs"][0]["deezer_genres"] = (), ["Rap/Hip Hop"]
    assert sort(settings, hub, sp, NOW + timedelta(minutes=2))["sorted"] == 1
    assert adds(sp) == ["RAP", "SHZ"]


@pytest.mark.parametrize("lost_as", [httpx.ReadTimeout, 502])
def test_an_uncertain_add_is_never_repeated_and_a_refused_one_is(settings, lost_as):
    sp, hub = FakeSpotify([song()]), Hub(liked=0)
    sorting.enqueue(settings, ISRC, song())
    request = httpx.Request("POST", "https://api.spotify.com/v1/playlists/SHZ/items")
    refused = httpx.HTTPStatusError(
        "limited", request=request, response=httpx.Response(429, request=request)
    )
    real, sp.add_items = sp.add_items, lambda *a, **kw: (_ for _ in ()).throw(refused)
    assert sort(settings, hub, sp)["waiting"] == 1

    def lost(*args, **kwargs):
        real(*args, **kwargs)
        if lost_as == 502:
            raise httpx.HTTPStatusError(
                "lost", request=request, response=httpx.Response(502, request=request)
            )
        raise lost_as("lost")

    sp.add_items = lost
    assert sort(settings, hub, sp)["waiting"] == 1
    sp.add_items = real
    assert sort(settings, hub, sp, NOW + timedelta(minutes=2))["sorted"] == 1
    assert adds(sp) == ["SHZ"], "added once, after the refusal and before the timeout"


@pytest.mark.parametrize("liked_at,changes", [("2029-12-31", True), ("2029-01-01", False)])
def test_latest_likes_drops_its_oldest_and_ignores_an_older_like(settings, liked_at, changes):
    others = [
        {"id": f"USAAA260010{i}", "liked": 1, "liked_at": f"2029-06-0{i + 1}T00:00:00.000Z"}
        for i in range(2)
    ]
    members = [
        {
            "id": f"TOP:{o['id']}",
            "playlist_id": "TOP",
            "song_id": o["id"],
            "spotify_track_id": f"t{i}",
            "added_at": o["liked_at"],
        }
        for i, o in enumerate(others)
    ]
    hub = Hub(extra=[smart("TOP", {"v": 1, "latest_likes": 2})], songs=others, memberships=members)
    hub.tables["songs"][0]["liked_at"] = f"{liked_at}T00:00:00.000Z"
    sp = FakeSpotify([song()])
    sorting.enqueue(settings, ISRC, song())
    assert sort(settings, hub, sp)["sorted"] == 1
    assert ("TOP" in adds(sp)) is changes
    removed = [call for call in sp.calls if call[0] == "remove"]
    assert removed == ([("remove", "TOP", ["spotify:track:t0"])] if changes else [])


def pending(settings, value):
    archive.put(settings, archive.pending_key(settings), gzip.compress(json.dumps(value).encode()))


@pytest.mark.parametrize(
    "value,held",
    [
        (None, False),
        ({"operations": [{"kind": "hub"}, {"kind": "hub_insert"}]}, False),
        ({"operations": [{"kind": "like"}]}, False),
        ({"operations": [{"kind": "arrange_items"}, {"kind": "hub"}]}, True),
        ({"intent": "package"}, True),
    ],
)
def test_only_a_playlist_rewrite_holds_new_songs(settings, value, held):
    pending(settings, value)
    sp, hub = FakeSpotify([song()]), Hub(liked=0)
    sorting.enqueue(settings, ISRC, song())
    assert lane.held(settings) is held
    sort(settings, hub, sp)
    assert adds(sp) == ([] if held else ["SHZ"])
    assert len(lane.keys(settings)) == (0 if held else 1)


def test_a_sync_steps_back_when_a_song_arrived_while_it_planned(settings, archive_store):
    from tests.test_release_regressions import B, Spotify, Store, execute, raw

    hub, sp = Store(kind="smart"), Spotify()
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    hub.tables["songs"][B] = {**hub.tables["songs"]["USAAA2600001"], "id": B, "spotify_ids": ["b"]}
    sp.liked.append(raw(B, "b"))
    read = sp.get_playlist_items

    def meanwhile(pid, market):
        lane.announce(settings, "P")
        return read(pid, market)

    sp.get_playlist_items = meanwhile
    out = execute(settings, sp, hub)
    assert out.skipped == [run.OVERTAKEN] and sp.calls == []
    assert not lane.held(settings)
    sp.get_playlist_items = read
    assert not execute(settings, sp, hub).skipped
    assert any(call[0] == "add" for call in sp.calls) and lane.keys(settings) == []


def test_replay_brings_the_last_observation_up_to_date():
    def row(tid):
        return {"added_at": "2030-01-01T00:00:00Z", "item": {"uri": f"spotify:track:{tid}"}}

    orders = {"P": ["spotify:track:x", "spotify:track:y"]}
    cached = {"P": {"snapshot_id": "1", "items": [row("x"), row("y")]}}
    playlists = {"P": Playlist("P", "P", "smart", {}, None, "1", 1, None)}
    edits = [
        {
            "playlist_id": "P",
            "item": row("z"),
            "removed": ["spotify:track:y"],
            "snapshot_id": "2",
        },
        {"playlist_id": "P"},  # announced, never finished
    ]
    lane.replay(edits, orders, cached, playlists)
    assert orders["P"] == ["spotify:track:z", "spotify:track:x"]
    assert cached["P"] == {"snapshot_id": "2", "items": [row("z"), row("x")]}
    assert playlists["P"].snapshot_id == "2"


def test_a_capture_is_added_while_playlist_reads_are_blocked(settings, archive_store):
    from core import capture

    class Limited(FakeSpotify):
        def get_playlist_items(self, pid, market):
            request = httpx.Request("GET", f"https://api.spotify.com/v1/playlists/{pid}/items")
            raise httpx.HTTPStatusError(
                "limited", request=request, response=httpx.Response(429, request=request)
            )

    def deliver(prior):
        sp, hub = Limited([song()]), Hub(liked=0)
        hub.tables["songs"].clear()

        def record(value, **kw):
            pass

        record.prior = prior
        out = capture.capture(
            {"title": "Song", "artist": "Artist"},
            sp,
            hub,
            settings,
            NOW,
            resolved_track=song(),
            record_outcome=record,
            use_cache=False,
        )
        return out, sp

    out, sp = deliver("not_added")
    assert out["ok"] and adds(sp) == ["IN"]
    out, sp = deliver("added")
    assert out["ok"] and adds(sp) == [], "an acknowledged add is not repeated"
    with pytest.raises(httpx.HTTPStatusError):
        deliver("unknown")


@pytest.mark.parametrize(
    "liked,state,wants",
    [
        (0, {"unliked": [], "exceptions": {}}, True),
        (0, {"unliked": [ISRC], "exceptions": {}}, False),
        (0, {"unliked": [], "exceptions": {ISRC: {}}}, False),
        (0, None, False),
        (1, {"unliked": [], "exceptions": {}}, False),
    ],
)
def test_every_shazam_is_liked_unless_you_unliked_it_before(
    settings, archive_store, liked, state, wants
):
    from core import capture

    settings.shazam_auto_like_since = "2026-01-01T00:00:00Z"
    if state:
        archive.put(
            settings,
            curation.state_key(settings.workspace),
            gzip.compress(json.dumps(state).encode()),
        )
    seen = []

    def record(value, *, new_like_uri=None):
        seen.append(new_like_uri)

    tr = track("a", "Song", "Artist", ISRC, playable=True)
    out = capture.capture(
        {"title": "Song", "artist": "Artist", "capture_id": "x", "shazam_url": "https://s"},
        FakeSpotify([tr]),
        Hub(liked=liked),
        settings,
        NOW,
        resolved_track=tr,
        record_outcome=record,
        client_id="phone",
        use_cache=False,
    )
    assert out["ok"]
    assert ("spotify:track:a" in seen) is wants


def test_unlikes_are_remembered_until_the_song_is_liked_again():
    _, one = curation.advance(None, {"A", "B"}, set(), "r1")
    _, two = curation.advance(one, {"B"}, set(), "r2")
    _, three = curation.advance(two, {"B"}, set(), "r3")
    assert (one["unliked"], two["unliked"], three["unliked"]) == ([], ["A"], ["A"])
    assert curation.advance(three, {"A", "B"}, set(), "r4")[1]["unliked"] == []


# --- limits


def limited_client(settings, replies, **kw):
    sent = []

    def handler(request):
        if request.url.path == "/api/token":
            return httpx.Response(200, json={"access_token": "dummy"})
        sent.append((request.method, request.url.path))
        return replies(request)

    client = SpotifyClient(settings, httpx.Client(transport=httpx.MockTransport(handler)))
    client.quota = quota.Quota(settings, **kw)
    return client, sent


def test_a_quota_block_stops_only_its_endpoint_group(settings):
    def replies(request):
        if request.method == "GET":
            return httpx.Response(
                429,
                headers={"Retry-After": "43152"},
                json={"error": {"status": 429, "reason": "QUOTA_EXCEEDED"}},
            )
        return httpx.Response(201, json={"snapshot_id": "s"})

    client, sent = limited_client(settings, replies)
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            client.get_playlist_items("P", "US")
    assert client.add_items("P", ["spotify:track:a"]) == "s"
    assert [method for method, _ in sent] == ["GET", "POST"], "the block is not tested twice"
    now = datetime.now(timezone.utc)
    assert quota.retry_at(settings, now, ("playlist-read",))
    assert not quota.retry_at(settings, now, quota.ADDS)
    fresh, sent = limited_client(settings, replies)
    with pytest.raises(httpx.HTTPStatusError):
        fresh.get_playlist_items("P", "US")
    assert sent == [], "another process respects the retained block"


def test_background_reads_stop_at_their_daily_budget(settings):
    client, sent = limited_client(
        settings, lambda r: httpx.Response(200, json={"id": "me"}), role="sync", budget=2
    )
    client.me()
    client.me()
    with pytest.raises(httpx.HTTPStatusError) as stopped:
        client.me()
    assert len(sent) == 2 and stopped.value.response.headers["X-Held-Until"]
    live, sent = limited_client(settings, lambda r: httpx.Response(200, json={"id": "me"}))
    assert live.me() and len(sent) == 1, "Shazams and likes are not held by it"


def test_connect_gives_only_the_sync_a_budget(settings):
    assert connect(settings).quota._budget is None
    assert connect(settings, role="sync").quota._budget == settings.sync_daily_requests


# --- two developer apps


def two_apps(settings, replies, role="live", token=None):
    """`replies(app, request)` answers for "1" or "2"; returns (client, sent)."""
    both = settings.model_copy(
        update={
            "spotify_client_id_2": "cid2",
            "spotify_client_secret_2": "csec2",
            "spotify_refresh_token_2": "rtok2",
        }
    )
    sent = []

    def handler(request):
        if request.url.path == "/api/token":
            app = "2" if b"rtok2" in request.content else "1"
            return (token and token(app)) or httpx.Response(200, json={"access_token": app})
        app = request.headers["Authorization"][-1]
        sent.append((app, request.method))
        return replies(app, request)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    return both, connect(both, role=role, http=http), sent


def over_quota(wait):
    return httpx.Response(
        429, headers={"Retry-After": wait}, json={"error": {"reason": "QUOTA_EXCEEDED"}}
    )


def ok(app, request):
    return httpx.Response(200, json={"id": app})


def test_the_live_lane_prefers_the_first_app_and_the_sync_the_second(settings):
    _, live, _ = two_apps(settings, ok)
    _, sync, _ = two_apps(settings, ok, role="sync")
    assert live.me()["id"] == "1" and sync.me()["id"] == "2"
    assert connect(settings).spare is None, "one app keeps working alone"
    other = two_apps(settings, ok)[0].model_copy(update={"workspace": "friend"})
    assert connect(other).spare is None, "the second grant opens only the default library"


def test_a_blocked_request_moves_to_the_other_app(settings):
    def replies(app, request):
        return over_quota("43152") if app == "1" else httpx.Response(200, json={"id": app})

    both, client, sent = two_apps(settings, replies)
    assert client.me()["id"] == "2" and client.me()["id"] == "2"
    assert [app for app, _ in sent] == ["1", "2", "2"], "the closed app is not asked again"
    now = datetime.now(timezone.utc)
    assert quota.retry_at(both, now, ("other",)) is None, "nothing waits while one is open"
    assert quota.retry_at(settings, now, ("other",)), "the first app's own gate is kept"


def test_two_blocked_apps_wait_for_the_sooner_one(settings):
    both, client, _ = two_apps(
        settings, lambda app, r: over_quota("43152" if app == "1" else "600")
    )
    with pytest.raises(httpx.HTTPStatusError) as stopped:
        client.me()
    assert stopped.value.response.headers["Retry-After"] == "600"
    now = datetime.now(timezone.utc)
    until = capture_clients.defer_spotify(both, stopped.value, now)
    assert until == quota.retry_at(both, now, ("other",))
    assert quota.retry_at(settings, now, ("other",)) > until, "each app keeps its own time"


def test_groups_open_on_different_apps_hold_nothing(settings):
    both, _, _ = two_apps(settings, ok)
    now = datetime.now(timezone.utc)
    until = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    archive.extend_spotify_gate(both, until, quota.gate_key("likes-read"))
    archive.extend_spotify_gate(both, until, quota.gate_key("search", "2"))
    assert quota.retry_at(both, now, ("likes-read", "search")) is None
    archive.extend_spotify_gate(both, until, quota.gate_key("all", "2"))
    assert quota.retry_at(both, now, ("likes-read", "search")) == until


@pytest.mark.parametrize("trouble", ["premium", "grant", "client"])
def test_a_second_app_spotify_refuses_rests_and_the_first_carries_on(settings, trouble):
    refusal = {
        "premium": httpx.Response(403, text="Active premium subscription required"),
        "grant": httpx.Response(400, json={"error": "invalid_grant"}),
        "client": httpx.Response(401, json={"error": "invalid_client"}),
    }[trouble]
    both, client, sent = two_apps(
        settings,
        lambda app, r: refusal if app == "2" else ok(app, r),
        role="sync",
        token=lambda app: refusal if app == "2" and trouble != "premium" else None,
    )
    assert client.me()["id"] == "1" and client.me()["id"] == "1"
    assert [app for app, _ in sent].count("2") == (1 if trouble == "premium" else 0)
    held = quota._read(both, quota.gate_key("all", "2"))["retry_at"]
    assert quota._parse(held) - datetime.now(timezone.utc) <= quota.REFUSED
    assert quota.retry_at(both, datetime.now(timezone.utc), quota.SYNC) is None


def test_real_errors_and_the_first_apps_trouble_are_not_hidden(settings):
    for status, text in [(500, "x"), (403, "Forbidden"), (403, "user may not be registered")]:
        _, client, sent = two_apps(settings, lambda app, r: httpx.Response(status, text=text))
        with pytest.raises(httpx.HTTPStatusError):
            client.add_items("P", ["spotify:track:a"])
        assert sent == [("1", "POST")], "an unknown outcome is never sent again"
    dead = httpx.Response(400, json={"error": "invalid_grant"})
    _, client, _ = two_apps(settings, ok, token=lambda app: dead if app == "1" else None)
    with pytest.raises(SpotifyAuthError):
        client.me()


def test_a_token_limit_holds_only_the_app_that_met_it(settings):
    slow = httpx.Response(429, headers={"Retry-After": "600"})
    both, client, _ = two_apps(
        settings, ok, role="sync", token=lambda app: slow if app == "2" else None
    )
    assert client.me()["id"] == "1"
    now = datetime.now(timezone.utc)
    assert quota.retry_at(settings, now) is None and quota._read(both, quota.gate_key("all", "2"))


@pytest.mark.parametrize("status, text", [(500, "x"), (403, "Forbidden")])
def test_an_unknown_outcome_on_the_second_app_is_not_sent_again(settings, status, text):
    _, client, sent = two_apps(
        settings, lambda app, r: httpx.Response(status, text=text), role="sync"
    )
    with pytest.raises(httpx.HTTPStatusError):
        client.add_items("P", ["spotify:track:a"])
    assert sent == [("2", "POST")]


def test_each_app_counts_its_own_requests(settings):
    both, sync, _ = two_apps(settings, ok, role="sync")
    sync.me()
    day = datetime.now(timezone.utc).date().isoformat()
    usage = f"music-sync/spotify-usage/{day}/sync"
    assert quota._read(both, f"{usage}-app-2.json.gz") == {"other": 1}
    assert quota._read(both, f"{usage}.json.gz") is None


# --- reading only what changed


class Library:
    def __init__(self, count):
        self.rows = [self.row(i) for i in range(count)]
        self.pages = 0

    @staticmethod
    def row(i, playable=True):
        return {"added_at": f"t{i}", "track": {"id": f"s{i}", "is_playable": playable}}

    def get_liked_page(self, market, offset):
        self.pages += 1
        return {"total": len(self.rows), "items": self.rows[offset : offset + 50]}

    def get_liked(self, market):
        self.pages += -(-len(self.rows) // 50)
        return list(self.rows)


@pytest.mark.parametrize(
    "change,most",
    [
        (lambda rows: rows, 2),
        (lambda rows: [Library.row(9001), Library.row(9000), *rows], 2),
        (lambda rows: rows[:3777] + rows[3778:], 12),
        (lambda rows: rows[1:], 12),
        (lambda rows: rows[:-1], 12),
        (lambda rows: [Library.row(9000), *rows[:100], *rows[101:6000], *rows[6001:]], 22),
        (
            lambda rows: [
                {"added_at": "again", "track": {"id": "s4000"}},
                *rows[:4000],
                *rows[4001:],
            ],
            2,
        ),
        (lambda rows: [Library.row(9000 + i) for i in range(600)] + rows, 200),
        (lambda rows: [], 200),
        (
            lambda rows: [
                *rows[:5],
                Library.row(9005),
                *rows[6:3000],
                Library.row(9006),
                *rows[3001:],
            ],
            200,
        ),
    ],
)
def test_liked_songs_are_brought_up_to_date_from_a_few_pages(change, most):
    library = Library(7817)
    cached = list(library.rows)
    library.rows = change(library.rows)
    assert spotify_cache.liked(library, "US", cached) == library.rows
    assert library.pages <= most


def test_every_liked_page_is_read_again_within_its_slices():
    library = Library(700)
    cached = [Library.row(i) for i in range(700)]
    library.rows = [Library.row(i, playable=False) for i in range(700)]
    for day in range(spotify_cache.SLICES):
        cached = spotify_cache.liked(library, "US", cached, spotify_cache.due(day))
    assert cached == library.rows


def test_playlists_are_read_again_only_when_their_snapshot_moves():
    from core import mirror

    class Account(Library):
        reads = []
        snapshots = {"C": "1", "OLD": "1"}

        def get_playlists(self):
            return [
                {"id": pid, "name": pid, "owner": {"id": "me"}, "snapshot_id": snap}
                for pid, snap in self.snapshots.items()
            ]

        def get_playlist_items(self, pid, market):
            self.reads = [*self.reads, pid]
            return []

    m = Mirror(
        {},
        {
            pid: Playlist(pid, pid, kind, None, None, None, 1, None)
            for pid, kind in (("C", "curated"), ("OLD", "archive"))
        },
        {},
        [],
        set(),
    )
    account, cache = Account(0), {}

    def pull():
        return mirror.pull_live(account, "US", "me", m, full=True, cache=cache)

    pull(), pull()
    assert account.reads == ["C"], "an archive is never read, an unchanged playlist once"
    account.snapshots = {"C": "2", "OLD": "2"}
    assert pull().playlists["C"].items == []
    assert account.reads == ["C", "C"]


def test_a_lookup_that_keeps_failing_is_left_to_the_sync(settings):
    sp, hub = FakeSpotify([song()]), Hub(liked=0)

    def down(*args):
        raise HubError("down")

    hub.derive = hub.query = down
    sorting.enqueue(settings, ISRC, song())
    for day in range(sorting.MAX_ATTEMPTS):
        sort(settings, hub, sp, NOW + timedelta(days=day))
    assert archive.keys(settings, "music-sync/sort-queue/") == [] and sp.calls == []
