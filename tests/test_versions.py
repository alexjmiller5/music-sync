import gzip
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from core import archive, capture, lane, quick_likes, sorting, spotify_cache, versions
from core.model import Live, LiveItem, LivePlaylist, Mirror, Song
from tests.test_capture import ScopedHub

NOW = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
LIKED_AT = "2026-12-01T00:00:00.000Z"
SWAP_AT = "2026-12-29T12:00:00Z"
A, B, C = "USAAA2600001", "USAAA2600002", "USAAA2600003"
LONE, UNSEEN = "USAAA2600004", "USAAA2600005"


def tr(tid, isrc=A, kind="single", album="Song", name="Song", ms=200_000, year=2020, **more):
    extra = {"ep": True} if kind == "ep" else {}
    return {
        "id": tid,
        "uri": f"spotify:track:{tid}",
        "name": name,
        "is_playable": True,
        "duration_ms": ms,
        "artists": [{"name": "Artist"}],
        "external_ids": {"isrc": isrc},
        "album": {
            "name": album,
            "album_type": "single" if kind == "ep" else kind,
            "release_date": f"{year}-01-01",
            **extra,
        },
        **more,
    }


SINGLE = tr("single")
ALBUM = tr("album", kind="album", album="Record")


# --- which copy


@pytest.mark.parametrize(
    "kind,album,expected",
    [
        ("album", "Record", "album"),
        ("album", "Record (Deluxe)", "special edition"),
        ("album", "Record (2011 Remaster)", "special edition"),
        ("album", "Greatest Hits", "compilation"),
        ("album", "Super Hits", "compilation"),
        ("album", "16 Most Requested Songs", "compilation"),
        ("album", "The Greatest Relaxing Pieces", "compilation"),
        ("album", "15 Years, Mixed by Someone", "compilation"),
        ("compilation", "Summer", "compilation"),
        ("ep", "Four Songs", "ep"),
        ("single", "Song", "single"),
    ],
)
def test_release_type(kind, album, expected):
    assert versions.release_type(tr("x", kind=kind, album=album)) == expected


@pytest.mark.parametrize(
    "others,verdict,chosen",
    [
        ([ALBUM], "swap", "album"),
        ([tr("ep", kind="ep"), ALBUM], "swap", "album"),
        ([tr("ep", kind="ep")], "swap", "ep"),
        ([tr("comp", kind="compilation")], "keep", None),
        ([tr("dlx", kind="album", album="Record (Deluxe)"), ALBUM], "swap", "album"),
        ([tr("dlx", kind="album", album="Record (Deluxe)")], "swap", "dlx"),
        # Copies of one recording may be listed a few seconds apart; a shared code on
        # something longer is not the same recording.
        ([tr("album", kind="album", album="Record", ms=205_000)], "swap", "album"),
        ([tr("album", kind="album", album="Record", ms=205_001)], "ask", "album"),
        ([tr("ep", kind="ep", ms=260_000)], "keep", None),
        # A release of remixes is not a better home for the original.
        ([tr("ep", kind="ep", album="Song (Remixes)")], "keep", None),
        ([tr("fast", kind="album", album="Song (Sped Up)")], "keep", None),
        ([tr("twin"), tr("older", year=1990)], "keep", None),
        ([tr("old", B, "album", "R", year=1990), ALBUM], "swap", "album"),
        # Another recording: within two seconds, then not.
        ([tr("album", B, "album", "Record", ms=202_000)], "swap", "album"),
        ([tr("album", B, "album", "Record", ms=202_001)], "ask", "album"),
        ([tr("album", B, "album", "Record", ms=None)], "ask", "album"),
        (
            [tr("late", B, "album", "Later", year=2022), tr("first", B, "album", "R")],
            "swap",
            "first",
        ),
        (
            [tr("far", B, "album", "R", ms=300_000), tr("near", C, "album", "R", ms=210_000)],
            "ask",
            "near",
        ),
        # Never the same song.
        ([tr("live", B, "album", "Live in Paris")], "keep", None),
        ([tr("mix", B, "album", "Record", name="Song - Remix")], "keep", None),
        ([tr("dlx", B, "album", "Record (Deluxe)")], "keep", None),
        ([tr("else", B, "album", "Record", artists=[{"name": "Other"}])], "keep", None),
        ([{**ALBUM, "is_playable": False}], "keep", None),
        ([{**ALBUM, "external_ids": {}}], "keep", None),
    ],
)
def test_choose(others, verdict, chosen):
    got = versions.choose(SINGLE, others)
    assert (got[0], got[1] and got[1]["id"]) == (verdict, chosen)


@pytest.mark.parametrize(
    "cut", ["Song - Radio Edit", "Song (Radio Mix)", "Song - Edit", "Song - Single Version"]
)
def test_a_radio_cut_is_the_same_song(cut):
    other = tr("album", B, "album", "Record", ms=390_000)
    assert versions.choose(tr("radio", name=cut), [other])[0] == "ask"


def test_an_album_by_other_artists_is_a_compilation():
    sampler = tr("x", kind="album", album="Beach Bar")
    for artists, kind in (("Various Artists", "compilation"), ("ARTIST", "album"), (None, "album")):
        sampler["album"]["artists"] = [{"name": artists}] if artists else []
        assert versions.release_type(sampler) == kind


def test_an_album_newer_than_the_compilation_is_not_the_original():
    hits = tr("hits", kind="compilation", album="Summer", year=2000)
    later = tr("later", kind="album", album="Tribute Show", year=2001)
    same_year = tr("first", kind="album", album="Record", year=2000)
    reissue = tr("dlx", kind="album", album="Record (Deluxe)", year=2020)
    undated = tr("undated", kind="album", album="Record")
    undated["album"]["release_date"] = None
    assert versions.choose(hits, [later]) == ("keep", None)
    for other in (same_year, reissue, undated):
        assert versions.choose(hits, [later, other]) == ("swap", other)
    assert versions.choose(tr("s", year=2000), [later]) == ("swap", later)


def test_a_remix_moves_to_its_remix_release():
    track = tr("one", name="Song - Remix")
    release = tr("all", kind="ep", album="Song (Remixes)", name="Song - Remix")
    assert versions.choose(track, [release]) == ("swap", release)


def test_another_recording_on_someone_elses_album_is_not_the_album_version():
    band = [{"name": "Artist"}, {"name": "Marching Band"}]
    cover = tr("cover", B, "album", "Season", artists=band)
    cover["album"]["artists"] = [{"name": "Marching Band"}]
    assert versions.choose(SINGLE, [cover]) == ("keep", None)
    cover["album"]["artists"] = [{"name": "ARTIST"}]
    assert versions.choose(SINGLE, [cover]) == ("swap", cover)


def test_a_radio_cut_on_an_album_does_not_replace_the_full_song():
    cut = tr("cut", B, "album", "Record", name="Song (Single Edit)")
    assert versions.choose(SINGLE, [cut]) == ("keep", None)
    assert versions.choose(tr("r", name="Song - Radio Edit"), [cut])[0] == "swap"


def test_a_named_mix_stays_apart():
    track = tr("mix", name="Song - Someone Remix Edit")
    assert versions.choose(track, [tr("album", B, "album", "Record")]) == ("keep", None)


def test_a_song_on_an_edition_or_with_an_edition_copy_raises_no_question():
    far = tr("album", B, "album", "Record", ms=300_000)
    edition = tr("dlx", kind="album", album="Record (Deluxe)")
    assert versions.choose(edition, [far]) == ("keep", None)
    assert versions.choose(SINGLE, [far, edition])[1]["id"] == "dlx"


# --- a stand-in for Spotify and Soma that keeps what is written


class Spotify:
    def __init__(self, tracks, liked=(), playlists=None):
        self.tracks = {t["id"]: t for t in tracks}
        self.liked = [{"added_at": at, "track": self.tracks[i]} for i, at in liked]
        self.playlists = playlists or {}
        self.calls, self.searches, self.lose_like = [], [], False

    def find_tracks(self, q, market):
        self.searches.append(q)
        if q.startswith("isrc:"):
            return [t for t in self.tracks.values() if versions._isrc(t) == q[5:]]
        return list(self.tracks.values())

    def search_isrc(self, isrc, market):
        return [t for t in self.tracks.values() if versions._isrc(t) == isrc]

    def get_track(self, tid, market):
        if tid not in self.tracks:
            request = httpx.Request("GET", "https://api.spotify.com/v1/tracks/x")
            raise httpx.HTTPStatusError(
                "", request=request, response=httpx.Response(404, request=request)
            )
        return self.tracks[tid]

    def get_recent_likes(self, market):
        rows = self.liked[:50]
        return {"items": rows, "total": len(self.liked), "offset": 0, "next": None}

    def like(self, uris):
        self.calls.append(("like", uris))
        if self.lose_like:
            raise httpx.ReadTimeout("")
        self.liked[:0] = [
            {"added_at": SWAP_AT, "track": self.tracks[u.split(":")[2]]} for u in uris
        ]

    def unlike(self, uris):
        self.calls.append(("unlike", uris))
        self.liked = [r for r in self.liked if r["track"]["uri"] not in uris]

    def get_playlist_items(self, pid, market):
        return [{"added_at": LIKED_AT, "item": self.tracks[i]} for i in self.playlists[pid]]

    def add_items(self, pid, uris, position=None):
        self.calls.append(("add", pid, uris))
        at = len(self.playlists[pid]) if position is None else position
        self.playlists[pid][at:at] = [u.split(":")[2] for u in uris]
        return "s"

    def remove_items(self, pid, uris):
        self.calls.append(("remove", pid, uris))
        self.playlists[pid] = [i for i in self.playlists[pid] if f"spotify:track:{i}" not in uris]
        return "s"


class Hub(ScopedHub):
    def push(self, table, rows):
        for row in rows:
            held = next((r for r in self.tables[table] if r["id"] == row["id"]), None)
            if held is None:
                self.tables[table].append(dict(row))
            else:
                held.update(row)
        return super().push(table, rows)

    def row(self, table, row_id):
        return next((r for r in self.tables[table] if r["id"] == row_id), None)


KINDS = {"CUR": "curated", "SMART": "smart", "IN": "inbox", "OLD": "archive"}


@pytest.fixture(autouse=True)
def raw(monkeypatch):
    """What was archived in Soma before a change."""
    saved, put = {}, archive.put

    def store(settings, key, data):
        if key.startswith("raw/"):
            saved[key] = data
        else:
            put(settings, key, data)

    monkeypatch.setattr(archive, "put", store)
    return saved


def world(tracks, song=None, held=("CUR", "SMART", "IN"), liked=True):
    song = {
        "id": A,
        "liked": int(liked),
        "liked_at": LIKED_AT if liked else None,
        "first_seen": LIKED_AT,
        "spotify_ids": ["single"],
        **(song or {}),
    }
    playlists = [
        {"id": pid, "name": pid, "kind": kind, "rule": None, "pinned": 1}
        for pid, kind in KINDS.items()
    ]
    members = [
        {
            "id": f"{pid}:{A}",
            "playlist_id": pid,
            "song_id": A,
            "spotify_track_id": "single",
            "added_at": LIKED_AT,
        }
        for pid in held
    ]
    contents = {pid: ["other", "single"] if pid in held else ["other"] for pid in KINDS}
    spotify = Spotify(
        [*tracks, tr("other", C, "album", "Z", name="Other")],
        [("single", "2026-12-01T00:00:00Z")] if liked else [],
        contents,
    )
    return spotify, Hub(playlists, [song], members)


def go(settings, spotify, hub, now=NOW, **kw):
    return versions.drain(settings, spotify, hub, now, **kw)


def test_the_same_recording_is_swapped_everywhere_and_keeps_its_like_date(settings):
    spotify, hub = world([SINGLE, ALBUM], held=("CUR", "SMART", "IN", "OLD"))
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub) == {"checked": 1, "swapped": 1, "waiting": 0}
    assert [r["track"]["id"] for r in spotify.liked] == ["album"]
    for pid in ("CUR", "SMART", "IN"):
        assert spotify.playlists[pid] == ["other", "album"]
        row = hub.row("playlist_songs", f"{pid}:{A}")
        assert (row["spotify_track_id"], row["added_at"]) == ("album", LIKED_AT)
    assert spotify.playlists["OLD"] == ["other", "single"]
    kinds = [c[0] for c in spotify.calls]
    assert kinds[0] == "like" and kinds[-1] == "unlike"  # never without a like in between
    row = hub.row("songs", A)
    assert (row["release_type"], row["release_reason"]) == ("album", "album version")
    assert row["liked_at"] == LIKED_AT and row["spotify_ids"] == ["single", "album"]
    assert archive.keys(settings, "music-sync/version-queue/") == []
    # What the next poll and the next sync see.
    kept = versions.load(settings)["kept"]
    assert versions.own_like(kept, "album", SWAP_AT) == LIKED_AT
    assert versions.own_like(kept, "album", "2027-01-01T00:00:00Z") is None  # liked again by hand
    live = Live({}, {A: LiveItem(A, "album", ALBUM["uri"], SWAP_AT, True, False, "Song", [])}, {})
    versions.carry(live, kept)
    assert live.liked[A].added_at == LIKED_AT


def test_an_album_recording_within_two_seconds_takes_the_songs_place(settings):
    album = tr("album", B, "album", "Record", ms=201_000)
    shazam = "2026-12-20T00:00:00.000Z"
    spotify, hub = world([SINGLE, album], {"shazam_last_at": shazam})
    sorting.enqueue(settings, A, SINGLE)
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["swapped"] == 1
    old, new = hub.row("songs", A), hub.row("songs", B)
    assert (old["liked"], old["liked_at"], old["shazam_last_at"]) == (0, None, shazam)
    assert old["new_songs_left_at"] and "release_type" not in old
    assert (new["liked"], new["liked_at"], new["found_at"]) == (1, LIKED_AT, shazam)
    assert new["spotify_ids"] == ["album"] and new["release_reason"] == "album version"
    assert spotify.playlists["CUR"] == ["other", "album"]
    assert spotify.playlists["SMART"] == ["other", "single"]  # its rule decides, at the next sync
    assert hub.row("playlist_songs", f"CUR:{A}")["deleted_at"]
    assert hub.row("playlist_songs", f"CUR:{B}")["added_at"] == LIKED_AT
    assert [e["to_ref"] for e in hub.inserted] == [B]
    assert archive.keys(settings, "music-sync/sort-queue/") == [
        f"music-sync/sort-queue/default/{B}.json.gz"
    ]


def test_the_earliest_like_wins_when_the_album_was_liked_too(settings):
    album = tr("album", B, "album", "Record")
    spotify, hub = world([SINGLE, album])
    early = "2020-01-01T00:00:00.000Z"
    hub.tables["songs"].append(
        {"id": B, "liked": 1, "liked_at": early, "first_seen": early, "spotify_ids": ["album"]}
    )
    spotify_cache.save(settings, {"liked": [{"added_at": early, "track": album}]})
    versions.enqueue(settings, A, "single")
    go(settings, spotify, hub)
    assert hub.row("songs", B)["liked_at"] == early and hub.inserted == []
    assert "like" not in [c[0] for c in spotify.calls]


def test_a_pick_already_liked_beside_the_old_copy_replaces_it_and_keeps_the_first_like(settings):
    tid = "4uLU6hMCjMI75M1A2tKUQC"
    album = tr(tid, kind="album", album="Record")
    spotify, hub = world([SINGLE, album], {"liked_at": SWAP_AT, "spotify_ids": [tid, "single"]})
    spotify.liked.insert(0, {"added_at": SWAP_AT, "track": album})
    spotify_cache.save(settings, {"liked": spotify.liked})
    versions.decide(settings, hub, {A: tid})
    assert go(settings, spotify, hub)["swapped"] == 1
    assert [r["track"]["id"] for r in spotify.liked] == [tid]
    assert spotify.playlists["CUR"] == ["other", tid]
    assert "like" not in [c[0] for c in spotify.calls]
    kept = versions.load(settings)["kept"]
    assert versions.own_like(kept, tid, SWAP_AT) == "2026-12-01T00:00:00Z"


def test_a_swap_is_labelled_even_when_soma_drops_the_last_write(settings, monkeypatch):
    spotify, hub = world([SINGLE, ALBUM])
    push = hub.push

    def drop(table, rows):
        alone = {"id", "release_type", "release_reason"}
        return None if any(set(r) == alone for r in rows) else push(table, rows)

    monkeypatch.setattr(hub, "push", drop)
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["swapped"] == 1
    row = hub.row("songs", A)
    assert (row["release_type"], row["release_reason"]) == ("album", "album version")


def test_itunes_plays_follow_the_song_to_its_new_recording(settings):
    album = tr("album", B, "album", "Record")
    spotify, hub = world([SINGLE, album], {"itunes_play_count": 5})
    hub.tables["songs"].append(
        {"id": B, "liked": 0, "first_seen": LIKED_AT, "spotify_ids": [], "itunes_play_count": 2}
    )
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["swapped"] == 1
    assert hub.row("songs", A)["itunes_play_count"] is None
    assert hub.row("songs", B)["itunes_play_count"] == 7


def test_an_unliked_song_is_swapped_without_a_like(settings):
    spotify, hub = world([SINGLE, ALBUM], liked=False)
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["swapped"] == 1
    assert {c[0] for c in spotify.calls} == {"add", "remove"}


def test_a_longer_album_version_is_asked_about_and_nothing_changes(settings):
    spotify, hub = world([SINGLE, tr("album", B, "album", "Record", ms=390_000)])
    versions.enqueue(settings, A, "single")
    asked = []
    assert go(settings, spotify, hub, ask=asked.append)["swapped"] == 0
    assert (
        spotify.calls == [] and hub.row("songs", A)["release_reason"] == "waiting for your answer"
    )
    assert asked[0]["id"] == f"version:{A}"
    assert "3:20" in asked[0]["notes"] and "6:30" in asked[0]["notes"]
    # The owner's answers.
    versions.decide(settings, hub, {A: "keep"})
    go(settings, spotify, hub, ask=asked.append)
    assert spotify.calls == [] and len(asked) == 1
    assert hub.row("songs", A)["release_reason"] == "your pick"
    assert versions.prefer(settings, spotify, SINGLE) is SINGLE


def test_a_picked_copy_is_swapped_whatever_its_length(settings):
    tid = "4y1LsJpmMti1PfRQV9AWWe"
    spotify, hub = world([SINGLE, tr(tid, B, "album", "Record", ms=390_000)])
    versions.decide(settings, hub, {A: tid})
    assert go(settings, spotify, hub)["swapped"] == 1
    assert [r["track"]["id"] for r in spotify.liked] == [tid]
    assert versions.prefer(settings, spotify, SINGLE)["id"] == tid


@pytest.mark.parametrize("answers", [{A: "album"}, {B: "keep"}])
def test_a_bad_answer_is_refused_before_anything_is_kept(settings, answers):
    spotify, hub = world([SINGLE])
    with pytest.raises(ValueError):
        versions.decide(settings, hub, answers)
    assert versions.load(settings)["picks"] == {}


def test_no_album_version_is_recorded(settings):
    spotify, hub = world([SINGLE])
    versions.enqueue(settings, A, "single")
    go(settings, spotify, hub)
    row = hub.row("songs", A)
    assert (row["release_type"], row["release_reason"]) == ("single", "no album version found")
    assert spotify.calls == []


def test_a_song_an_agent_added_gets_its_name_even_when_nothing_is_swapped(settings, raw):
    spotify, hub = world([tr("lone", A, name="Lone")], {"spotify_ids": ["lone"]}, (), liked=False)
    versions.enqueue(settings, A, "lone")
    go(settings, spotify, hub)
    row = hub.row("songs", A)
    assert (row["title"], row["artists"], row["album"]) == ("Lone", ["Artist"], "Song")
    assert row["liked"] == 0 and row["release_reason"] == "no album version found"
    ((_, data),) = raw.items()  # what the name was read from
    assert json.loads(gzip.decompress(data))["resolved_track"]["id"] == "lone"
    versions.enqueue(settings, A, "lone")
    go(settings, spotify, hub)
    assert len(raw) == 1  # a named song is left alone


def test_a_nameless_song_is_marked_again_though_it_was_checked(settings):
    versions._remember(settings, "since", {"at": "2026-12-01T00:00:00.000Z"})
    new = "2026-12-29T00:00:00.000Z"
    m = catalog(Song(A, 0, None, new, ["a"]), Song(B, 0, None, new, ["b"], title="Named"))
    versions._remember(settings, "checked", {A: new, B: new})
    assert versions.arrivals(settings, None, live_with(), m, set(), NOW, False) == [[A, "a"]]


def test_an_unplayable_album_copy_is_passed_over(settings):
    gone = {**ALBUM, "is_playable": False}
    spotify, _ = world([SINGLE, gone, tr("ep", kind="ep")])
    spotify.find_tracks = lambda q, market: [
        {k: v for k, v in t.items() if k != "is_playable"} for t in spotify.tracks.values()
    ]
    assert versions.find(spotify, "US", SINGLE)[1]["id"] == "ep"


def test_a_lost_like_is_never_sent_twice_and_the_old_copy_stays(settings):
    spotify, hub = world([SINGLE, ALBUM])
    spotify.lose_like = True
    versions.enqueue(settings, A, "single")
    now = NOW
    for _ in range(versions.MAX_ATTEMPTS):
        go(settings, spotify, hub, now)
        now += timedelta(days=1)
    assert [c[0] for c in spotify.calls] == ["like"]
    assert spotify.playlists["CUR"] == ["other", "single"]
    assert archive.keys(settings, "music-sync/version-queue/") == []


def test_a_like_that_landed_despite_the_error_is_picked_up(settings):
    spotify, hub = world([SINGLE, ALBUM])
    spotify.lose_like = True
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["waiting"] == 1
    spotify.liked.insert(0, {"added_at": SWAP_AT, "track": ALBUM})
    assert go(settings, spotify, hub, NOW + timedelta(hours=1))["swapped"] == 1
    assert [c[0] for c in spotify.calls].count("like") == 1


@pytest.mark.parametrize("step", ["add_items", "remove_items", "unlike"])
def test_an_interrupted_swap_continues(settings, step):
    spotify, hub = world([SINGLE, ALBUM])
    real, failed = getattr(spotify, step), []

    def flaky(*args, **kw):
        if not failed:
            failed.append(1)
            raise httpx.ReadTimeout("")
        return real(*args, **kw)

    setattr(spotify, step, flaky)
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["swapped"] == 0
    assert go(settings, spotify, hub, NOW + timedelta(hours=1))["swapped"] == 1
    assert [r["track"]["id"] for r in spotify.liked] == ["album"]
    assert all(spotify.playlists[p] == ["other", "album"] for p in ("CUR", "SMART", "IN"))


def test_a_pending_sync_goes_first(settings):
    spotify, hub = world([SINGLE, ALBUM])
    versions.enqueue(settings, A, "single")
    key = archive.pending_key(settings)
    archive.put(
        settings, key, gzip.compress(json.dumps({"operations": [{"kind": "like"}]}).encode())
    )
    assert go(settings, spotify, hub) == {"checked": 0, "swapped": 0, "waiting": 1}
    archive.put(settings, key, gzip.compress(b"null"))
    assert go(settings, spotify, hub)["swapped"] == 1


def test_swaps_wait_for_a_running_sync(settings):
    spotify, hub = world([SINGLE, ALBUM])
    versions.enqueue(settings, A, "single")
    with lane.syncing(settings, NOW):
        assert go(settings, spotify, hub) == {"checked": 0, "swapped": 0, "waiting": 1}
        # A sync that was killed does not hold the queue for good.
        assert not lane.sync_running(settings, NOW + timedelta(minutes=15))
    assert go(settings, spotify, hub)["swapped"] == 1


def test_every_playlist_edit_is_announced_to_the_sync(settings):
    spotify, hub = world([SINGLE, ALBUM])
    versions.enqueue(settings, A, "single")
    go(settings, spotify, hub)
    edits = lane.load(settings, lane.keys(settings))
    assert sorted(e["playlist_id"] for e in edits) == ["CUR", "IN", "SMART"]


@pytest.mark.parametrize("song", [{"resolves_capture": "x"}, {}])
def test_hand_set_versions_are_left_alone(settings, song):
    from core.config import PlaybackPreference

    if not song:
        settings.playback_preferences = (
            PlaybackPreference(
                playlist_id="SMART", recognized_isrc=A, preferred_isrc=B, preferred_track_id="x"
            ),
        )
    spotify, hub = world([SINGLE, ALBUM], song)
    versions.enqueue(settings, A, "single")
    go(settings, spotify, hub)
    assert spotify.calls == [] and hub.row("songs", A)["release_reason"] == "your pick"


# --- every way in


def test_a_shazam_of_a_single_goes_in_as_the_album_version(settings):
    spotify = Spotify([SINGLE, ALBUM])
    payload = {"title": "Song", "artist": "Artist", "isrc": A}
    assert capture.resolve_track(payload, spotify, settings)["id"] == "album"


def test_a_failed_version_search_never_loses_the_shazam(settings):
    spotify = Spotify([SINGLE, ALBUM])

    def limited(*args):
        raise httpx.ReadTimeout("")

    spotify.find_tracks = limited
    payload = {"title": "Song", "artist": "Artist", "isrc": A}
    assert capture.resolve_track(payload, spotify, settings)["id"] == "single"


def test_a_liked_single_ends_as_a_liked_album_track_without_a_second_event(settings):
    settings.quick_likes_enabled = True
    spotify, hub = world([SINGLE, ALBUM], held=())
    hub.tables["songs"].clear()
    other = {"added_at": "2026-11-01T00:00:00Z", "track": spotify.tracks["other"]}
    spotify.liked = [other]
    quick_likes.run(settings, spotify=spotify, hub=hub, now=NOW)  # the baseline
    spotify.liked.insert(0, {"added_at": "2026-12-29T11:59:00Z", "track": SINGLE})
    assert quick_likes.run(settings, spotify=spotify, hub=hub, now=NOW)["completed"] == 1
    assert go(settings, spotify, hub)["swapped"] == 1
    assert [r["track"]["id"] for r in spotify.liked] == ["album", "other"]
    assert spotify.playlists["IN"] == ["album", "other"]
    assert quick_likes.run(settings, spotify=spotify, hub=hub, now=NOW)["changes"] == 0
    assert hub.row("songs", A)["liked_at"] == "2026-12-29T11:59:00.000Z"


def catalog(*songs):
    return Mirror({s.id: s for s in songs}, {}, {}, [], set())


def live_with(*items):
    held = [LiveItem(i, t, f"spotify:track:{t}", LIKED_AT, True, False, "S", []) for i, t in items]
    return Live({"CUR": LivePlaylist("CUR", "c", None, None, held)}, {}, {})


def test_a_sync_marks_only_what_is_new(settings):
    versions._remember(settings, "since", {"at": "2026-12-01T00:00:00.000Z"})
    old = "2020-01-01T00:00:00.000Z"
    m = catalog(
        Song(A, 1, old, old, ["a"]),
        Song(B, 0, None, old, ["b"]),
        Song(C, 0, None, "2026-12-29T00:00:00.000Z", ["c"], title="C"),  # an agent's row
    )
    live = live_with((A, "a"), (B, "b"))
    previous = {"baseline": {"liked": [A], "curated": []}}
    found = versions.arrivals(settings, previous, live, m, {("CUR", A), ("CUR", B)}, NOW, False)
    assert found == [[B, "b"], [C, "c"]]
    # The first sync takes the library as it is, and a checked song is not looked up again.
    versions._remember(settings, "checked", {C: "2026-12-29T01:00:00.000Z"})
    assert versions.arrivals(settings, None, live, m, {("CUR", B)}, NOW, False) == []


def test_recent_releases_without_an_album_are_looked_up_again_monthly(settings):
    old, reason = "2020-01-01T00:00:00.000Z", versions.NONE
    m = catalog(
        Song(A, 1, old, old, ["a"], album_year=2026, release_reason=reason),
        Song(B, 1, old, old, ["b"], album_year=2020, release_reason=reason),
        Song(C, 1, old, old, ["c"], album_year=2026, release_reason=versions.ALBUM),
    )
    versions._remember(settings, "checked", dict.fromkeys((A, B, C), "2026-11-20T00:00:00.000Z"))
    again = lambda now, audit: versions.arrivals(settings, None, live_with(), m, set(), now, audit)  # noqa: E731
    assert again(NOW, True) == [[A, "a"]]
    assert again(NOW, False) == []
    assert again(NOW - timedelta(days=15), True) == []


# --- the library


def test_the_library_scan_proposes_and_changes_nothing_in_spotify(settings):
    far = tr("far", B, "album", "Far", name="Long", ms=400_000)
    radio, lone = tr("radio", B[:-1] + "9", name="Long - Radio Edit"), tr("lone", LONE, name="Lone")
    spotify, hub = world([SINGLE, ALBUM, far, radio, lone])
    done = tr("done", "USAAA2600007", "album", "Done", name="Done")
    ids = [A, B[:-1] + "9", LONE, "USAAA2600007"]
    hub.tables["songs"] = [{"id": i, "liked": 1, "spotify_ids": []} for i in ids]
    rows = [
        {"added_at": LIKED_AT, "track": t} for t in (SINGLE, radio, lone, done, tr("new", UNSEEN))
    ]
    spotify_cache.save(settings, {"liked": rows})
    spotify.tracks["new"] = tr("new", UNSEEN, name="Unseen")

    allowed = iter([True, False])
    out = versions.scan(settings, spotify, hub, NOW, float("inf"), may_read=lambda: next(allowed))
    assert out == {"pending": 3, "found": 1, "kept": 0}
    out = versions.scan(settings, spotify, hub, NOW, float("inf"))
    assert out == {"pending": 0, "found": 2, "kept": 2}
    found = versions.report(settings)["found"]
    assert [(f["action"], f["from"]["track_id"], f["to"]["track_id"]) for f in found] == [
        ("swap", "single", "album"),
        ("ask", "radio", "far"),
    ]
    del spotify.tracks["far"]  # looking again replaces the proposals, and only those
    out = versions.scan(settings, spotify, hub, NOW, float("inf"), recheck=True)
    assert out == {"pending": 0, "found": 1, "kept": 3}
    assert [f["from"]["track_id"] for f in versions.report(settings)["found"]] == ["single"]
    assert spotify.calls == []
    reasons = {r["id"]: r["release_reason"] for r in hub.tables["songs"]}
    assert reasons == dict(zip(ids, [versions.ASK, versions.NONE, versions.NONE, versions.ALBUM]))


def test_the_first_sync_leaves_yesterdays_songs_to_the_owner(settings):
    m = catalog(Song(C, 0, None, "2026-12-28T00:00:00.000Z", ["c"]))
    args = (settings, None, live_with(), m, set())
    assert versions.arrivals(*args, NOW, False) == []
    assert versions.arrivals(*args, NOW + timedelta(hours=1), False) == []
    m.songs[A] = Song(A, 0, None, "2026-12-29T12:30:00.000Z", ["a"])
    assert versions.arrivals(*args, NOW + timedelta(hours=1), False) == [[A, "a"]]


def test_a_duplicate_in_a_playlist_stops_the_swap_before_anything_changes(settings):
    spotify, hub = world([SINGLE, ALBUM])
    spotify.playlists["CUR"].append("single")
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["waiting"] == 1
    assert spotify.calls == [] and hub.row("songs", A)["liked"] == 1


def test_a_refused_like_is_tried_again(settings):
    spotify, hub = world([SINGLE, ALBUM])
    real, refused = spotify.like, []

    def like(uris):
        if not refused:
            refused.append(1)
            request = httpx.Request("PUT", "https://api.spotify.com/v1/me/tracks")
            raise httpx.HTTPStatusError("", request=request, response=httpx.Response(403))
        real(uris)

    spotify.like = like
    versions.enqueue(settings, A, "single")
    assert go(settings, spotify, hub)["swapped"] == 0
    assert go(settings, spotify, hub, NOW + timedelta(hours=1))["swapped"] == 1


def test_a_lost_like_is_not_sent_again_by_a_new_marker(settings):
    spotify, hub = world([SINGLE, ALBUM])
    spotify.lose_like = True
    for hours in (0, 5):
        versions.enqueue(settings, A, "single")
        go(settings, spotify, hub, NOW + timedelta(hours=hours))
    assert [c[0] for c in spotify.calls] == ["like"]


def test_the_state_before_a_swap_is_archived_and_the_new_song_is_described(settings, raw):
    spotify, hub = world([SINGLE, tr("album", B, "album", "Record", year=2021)])
    versions.enqueue(settings, A, "single")
    go(settings, spotify, hub)
    ((key, data),) = raw.items()
    before = json.loads(gzip.decompress(data))
    assert key.startswith("raw/spotify-capture/")
    assert [r["item"]["id"] for r in before["playlists"]["CUR"]] == ["other", "single"]
    row = hub.row("songs", B)
    assert (row["title"], row["album"], row["album_year"]) == ("Song", "Record", 2021)
    assert row["artists"] == ["Artist"]


def test_an_edition_is_never_exchanged_for_another_recording():
    edition = tr("dlx", kind="album", album="Record (Deluxe)")
    assert versions.choose(edition, [tr("album", B, "album", "Record")]) == ("keep", None)
    assert versions.choose(edition, [ALBUM])[1]["id"] == "album"


def test_a_shazam_whose_album_version_is_longer_goes_in_as_heard(settings):
    spotify = Spotify([SINGLE, tr("album", B, "album", "Record", ms=390_000)])
    assert versions.prefer(settings, spotify, SINGLE) is SINGLE


def test_a_song_still_to_be_sorted_is_sorted_as_the_album_copy(settings):
    spotify, hub = world([SINGLE, ALBUM])
    sorting.enqueue(settings, A, SINGLE)
    versions.enqueue(settings, A, "single")
    go(settings, spotify, hub)
    marker = archive.get(settings, f"music-sync/sort-queue/default/{A}.json.gz")
    assert json.loads(gzip.decompress(marker))["track"]["id"] == "album"
