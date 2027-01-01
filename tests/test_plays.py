import json

import httpx
import pytest

import app
from core import plays, rules
from core.hub import HubError
from core.model import Mirror, Playlist, Song

T = "2030-01-01T00:00:00.000Z"


def song(isrc, title, *tids, liked=1, artist="Artist", **kw):
    return Song(isrc, liked, T, T, spotify_ids=list(tids), title=title, artists=[artist], **kw)


def songs(*rows):
    return {s.id: s for s in rows}


def row(ts, tid="t1", title="Song", ms=30_000, **kw):
    return {
        "ts": ts,
        "ms_played": ms,
        "ip_addr": "192.0.2.1",
        "spotify_track_uri": tid and f"spotify:track:{tid}",
        "master_metadata_track_name": title,
        "master_metadata_album_artist_name": "Artist",
        **kw,
    }


def item(at, tid="t1", title="Song"):
    return {
        "played_at": at,
        "context": None,
        "track": {"id": tid, "name": title, "artists": [{"name": "Artist"}]},
    }


class Spotify:
    def __init__(self, *items):
        self.items = list(items)

    def get_recent_plays(self):
        return {"items": self.items}


class Hub:
    def __init__(self):
        self.stream, self.pushed = [], []

    def append(self, stream, records):
        assert stream == "spotify_plays"
        self.stream += records

    def push(self, table, rows):
        assert table == "songs"
        self.pushed.append(rows)


@pytest.mark.parametrize(
    "other",
    [
        "Song - 2013 Remaster",
        "Song - Remastered 2009",
        "Song - 2007 Remastered Version",
        "Song (Remastered)",
        "Song - Single Version",
        "Song - Stereo Version",
        "Song - Radio Edit",
        "Song - Bonus Track",
        'Song - From "A Film" Soundtrack',
        "Song (feat. Someone)",
        "Song (feat. Someone) - Remastered",
        "Song feat. Mr. Someone",
        "SONG!",
    ],
)
def test_remasters_and_rereleases_are_the_same_song(other):
    assert plays.same_song(other, "Artist") == plays.same_song("Song", "ARTIST")


@pytest.mark.parametrize(
    "other",
    [
        "Song - Someone Remix",
        "Song (feat. A & B Remix)",
        "Song - Live",
        "Song - Live at a Place / Remastered",
        "Song - Acoustic",
        "Song (Acoustic Version)",
        "Song - Demo",
        "Song (Part Two)",
        "Song Two",
    ],
)
def test_other_recordings_stay_apart(other):
    assert plays.same_song(other, "Artist") != plays.same_song("Song", "Artist")


def test_a_title_that_is_only_a_tag_or_symbols_still_names_a_song():
    assert plays.same_song("(Remastered)", "A") != plays.same_song("", "A")
    assert plays.same_song("???", "A") != plays.same_song("!!!", "A")


def test_an_export_drops_ip_addresses_and_repeats_and_counts_only_real_plays():
    rows = [
        row("2025-01-02T00:00:00Z"),
        row("2025-01-01T00:00:00Z"),
        row("2025-01-01T00:00:00Z"),
        row("2025-01-03T00:00:00Z", ms=29_999),
        row("2025-01-04T00:00:00Z", tid=None, title=None),
    ]
    records = plays.export_records(rows)
    assert len(records) == 4 and "192.0.2.1" not in json.dumps(records)
    assert plays.export_tally(records) == {
        "end": "2025-01-04T00:00:00.000Z",
        "tracks": {"t1": ["Song", "Artist", 2, "2025-01-02T00:00:00.000Z"]},
    }


def test_versions_count_together_on_the_liked_row():
    export = {
        "end": T,
        "tracks": {
            "gone": ["Song - 2013 Remaster", "Artist", 5, "2025-01-01T00:00:00.000Z"],
            "t1": ["Song", "Artist", 1, "2025-02-01T00:00:00.000Z"],
            "t9": ["Song - Live", "Artist", 9, "2025-03-01T00:00:00.000Z"],
        },
    }
    held = songs(song("A", "Song", "t1", liked=0), song("B", "Song (Remastered)", "t2"))
    assert plays.counts(export, [], held) == {"B": (6, "2025-02-01T00:00:00.000Z")}


def test_a_play_the_export_covers_does_not_count_twice():
    export = {"end": "2025-01-02T00:00:00.000Z", "tracks": {"t1": ["Song", "Artist", 2, "x"]}}
    new = [
        ["2025-01-02T00:00:00.000Z", "t1", "Song", "Artist"],
        ["2025-01-02T00:00:00.001Z", "t1", "Song", "Artist"],
    ]
    assert plays.counts(export, new, songs(song("A", "Song", "t1")))["A"][0] == 3


def test_poll_saves_each_play_once(settings):
    hub, spotify = Hub(), Spotify(item("2030-01-01T00:02:00Z"), item("2030-01-01T00:01:00.5Z"))
    assert plays.poll(settings, spotify, hub) == {"new": 2, "gap": False}
    assert [r["played_at"] for r in hub.stream] == [
        "2030-01-01T00:01:00.500Z",
        "2030-01-01T00:02:00.000Z",
    ]
    assert plays.poll(settings, spotify, hub) == {"new": 0, "gap": False}
    # An offline phone reports a play from between the ones already seen.
    spotify.items.insert(1, item("2030-01-01T00:01:30Z", "t2"))
    assert plays.poll(settings, spotify, hub) == {"new": 1, "gap": False}
    spotify.items = [item("2030-01-01T09:00:00Z")]
    assert plays.poll(settings, spotify, hub) == {"new": 1, "gap": True}
    assert plays.status(settings)["collected"] == 4 == len(hub.stream)


def test_a_failed_append_is_tried_again(settings, monkeypatch):
    hub, spotify = Hub(), Spotify(item("2030-01-01T00:02:00Z"))
    with monkeypatch.context() as m:

        def refuse(*args):
            raise HubError("no")

        m.setattr(hub, "append", refuse)
        with pytest.raises(HubError):
            plays.poll(settings, spotify, hub)
    assert plays.poll(settings, spotify, hub)["new"] == 1


def test_a_new_export_replaces_what_it_covers_and_counts_again(settings):
    hub = Hub()
    held = songs(song("A", "Song", "t1"), song("B", "Never"), song("C", "Old", play_count=3))
    plays.poll(settings, Spotify(item("2030-01-01T00:01:00Z"), item("2030-01-03T00:00:00Z")), hub)
    assert plays.count(settings, hub, held, "2030-01-03") == 2
    assert hub.pushed[-1] == [
        {"id": "A", "play_count": 2, "last_played_at": "2030-01-03T00:00:00.000Z"},
        {"id": "C", "play_count": None, "last_played_at": None},
    ]
    assert plays.count(settings, hub, held, "2030-01-03") == 0  # once a day
    tally = {"end": "2030-01-02T00:00:00.000Z", "tracks": {"t1": ["Song", "Artist", 7, T]}}
    plays.load_export(settings, tally)
    assert plays.status(settings)["collected"] == 1
    plays.count(settings, hub, held, "2030-01-03")
    assert hub.pushed[-1][0]["play_count"] == 8
    with pytest.raises(ValueError, match="already loaded"):
        plays.load_export(settings, {**tally, "end": "2029-01-01T00:00:00.000Z"})


def test_most_played_holds_the_top_liked_songs_in_order():
    held = songs(
        song("A", "a", play_count=5),
        song("B", "b", play_count=9),
        song("C", "c", play_count=7),
        song("U", "u", play_count=99, liked=0),
        song("Z", "z", play_count=0),
        song("N", "n"),
    )
    rule = {"v": 1, "most_played": 2}
    p = Playlist("R", "Most played", "smart", rule, None, None, 1, None)
    m = Mirror(held, {"R": p}, {}, [], set())
    assert rules.ranked(m, {})["R"] == ["B", "C"]
    rule["most_played"] = 10
    assert rules.ranked(m, {})["R"] == ["B", "C", "A"]
    assert "10 most played" in rules.describe(rule, "d")


def test_most_played_ranks_by_spotify_and_itunes_plays_together():
    held = songs(
        song("A", "a", play_count=5, itunes_play_count=10),
        song("B", "b", play_count=9),
        song("C", "c", itunes_play_count=12),
        song("N", "n", play_count=0, itunes_play_count=0),
    )
    p = Playlist("R", "Most played", "smart", {"v": 1, "most_played": 10}, None, None, 1, None)
    m = Mirror(held, {"R": p}, {}, [], set())
    assert rules.ranked(m, {})["R"] == ["A", "C", "B"]
    p.rule["most_played"] = 2
    assert rules.ranked(m, {})["R"] == ["A", "C"]


@pytest.mark.parametrize("bad", [{"most_played": 0}, {"most_played": True}, {"most_played": "5"}])
def test_most_played_is_a_positive_integer_alone_among_caps(bad):
    with pytest.raises(rules.RuleError, match="most_played"):
        rules.validate({"v": 1, **bad})
    with pytest.raises(rules.RuleError, match="most_played"):
        rules.validate({"v": 1, "most_played": 5, "latest_likes": 5})


def test_a_failing_collection_alerts_and_never_raises(settings, monkeypatch):
    from core import alerts, config

    monkeypatch.setattr(config, "Settings", lambda: settings)
    flushed = []
    monkeypatch.setattr(alerts, "flush", lambda s: flushed.append(dict(alerts._noted)))

    def refused(*args):
        request = httpx.Request("GET", "https://api.spotify.com/v1/me/player/recently-played")
        raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(403))

    monkeypatch.setattr(plays, "poll", refused)
    assert app.collect_plays.get_raw_f()() == {"error": "HTTPStatusError"}
    assert "403" in flushed[0]["plays"]


def test_a_workspace_without_history_reads_no_catalog(settings, monkeypatch):
    from core import mirror

    loads = []
    monkeypatch.setattr(mirror, "load_mirror", lambda *a, **kw: loads.append(1))
    app._count_plays(settings)
    assert loads == []


def test_a_failed_count_never_stops_the_sync(settings, monkeypatch):
    monkeypatch.setattr(plays, "status", lambda s: 1 / 0)
    assert app._count_plays(settings) is None
