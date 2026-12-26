"""Ruled playlists' rows live in Music Sync's bucket, not in Soma (core/shown.py)."""

import gzip
import json
from types import SimpleNamespace

import pytest

from core import archive, shown
from core.hub import HubError

STAMP = "2026-12-26T08:00:00.000Z"


class FakeHub:
    def __init__(self, rows=()):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.songs, self.queries, self.fail, self.budget = [], 0, False, None

    def push(self, table, rows):
        if self.budget and len(rows) > self.budget:
            raise HubError("too much", rejected=[{"rule": "write-budget", "col": None}])
        if table == "songs":
            self.songs += rows
            return
        if self.fail:
            raise HubError("down", status=503)
        for row in rows:
            self.rows.setdefault(row["id"], {}).update(row)

    def query(self, table, columns, filter=None):
        self.queries += 1
        return [r for r in self.rows.values() if r[filter["column"]] in filter["value"]]

    def live(self):
        return sorted(i for i, r in self.rows.items() if not r.get("deleted_at"))


def member(pid, isrc, deleted_at=None, added_at="2026-01-01T00:00:00.000Z"):
    return {
        "id": f"{pid}:{isrc}",
        "playlist_id": pid,
        "song_id": isrc,
        "spotify_track_id": "t" + isrc,
        "added_at": added_at,
        "deleted_at": deleted_at,
    }


def mirror(kinds, deleted=(), songs=("A", "B", "C", "OLD")):
    return SimpleNamespace(
        playlists={pid: SimpleNamespace(id=pid, kind=kind) for pid, kind in kinds.items()},
        songs={i: SimpleNamespace(new_songs_left_at=None) for i in songs},
        deleted_memberships=[
            SimpleNamespace(playlist_id=pid, isrc=isrc, deleted_at=at) for pid, isrc, at in deleted
        ],
    )


KINDS = {"S": "smart", "IN": "inbox", "C": "curated"}


@pytest.fixture
def synced(settings):
    """A hub after its first sync: one smart, one inbox and one curated membership."""
    hub = FakeHub([member("S", "A"), member("IN", "B"), member("C", "A")])
    routed = shown.route(settings, hub)
    routed.shown(list(hub.rows.values()))
    shown.adopt(settings, routed, mirror(KINDS), STAMP)
    return hub, routed


def stored(settings):
    return json.loads(gzip.decompress(archive.get(settings, shown._key(settings))))


def test_before_the_first_sync_everything_still_goes_to_soma(settings):
    hub = FakeHub([member("S", "A")])
    routed = shown.route(settings, hub)
    routed.push("playlist_songs", [member("S", "B")])
    assert hub.live() == ["S:A", "S:B"]
    assert routed.shown(list(hub.rows.values())) == list(hub.rows.values())
    assert len(routed.query("playlist_songs", ["id"], {"column": "song_id", "value": ["A"]})) == 1


def test_the_first_sync_takes_ruled_rows_over_and_retires_them_in_soma(synced, settings):
    hub, _ = synced
    state = stored(settings)
    assert sorted(state["rows"]) == ["IN:B", "S:A"] and state["ruled"] == ["IN", "S"]
    assert state["rows"]["S:A"] == {
        "playlist_id": "S",
        "song_id": "A",
        "spotify_track_id": "tA",
        "added_at": "2026-01-01T00:00:00.000Z",
    }
    assert hub.live() == ["C:A"], "only the hand-made playlist keeps rows in Soma"
    assert hub.rows["S:A"]["deleted_at"] == STAMP and state["retiring"] == []


def test_the_first_sync_records_when_a_song_left_new_songs(settings):
    hub = FakeHub([member("IN", "B")])
    routed = shown.route(settings, hub)
    routed.shown(list(hub.rows.values()))
    m = mirror(KINDS, deleted=[("IN", "OLD", "2026-03-01T00:00:00.000Z"), ("IN", "OLD", STAMP)])
    m.songs["A"].new_songs_left_at = "kept"
    m.deleted_memberships.append(SimpleNamespace(playlist_id="IN", isrc="A", deleted_at=STAMP))
    m.deleted_memberships.append(SimpleNamespace(playlist_id="S", isrc="C", deleted_at=STAMP))
    shown.adopt(settings, routed, m, STAMP)
    assert hub.songs == [{"id": "OLD", "new_songs_left_at": STAMP}]
    assert m.songs["OLD"].new_songs_left_at == STAMP
    hub.songs.clear()
    shown.adopt(settings, routed, m, STAMP)
    assert hub.songs == [], "only the first sync does this"


def test_ruled_writes_stay_out_of_soma_and_hand_made_ones_go_there(synced, settings):
    hub, routed = synced
    routed.push(
        "playlist_songs",
        [member("S", "B"), {"id": "S:A", "deleted_at": STAMP}, member("C", "B")],
    )
    assert sorted(stored(settings)["rows"]) == ["IN:B", "S:B"]
    assert hub.live() == ["C:A", "C:B"] and "S:B" not in hub.rows


def test_a_patch_changes_only_the_columns_it_names(synced, settings):
    _, routed = synced
    routed.push("playlist_songs", [{"id": "S:A", "added_at": "2026-02-02T00:00:00.000Z"}])
    assert stored(settings)["rows"]["S:A"] == {
        "playlist_id": "S",
        "song_id": "A",
        "spotify_track_id": "tA",
        "added_at": "2026-02-02T00:00:00.000Z",
    }


def test_reads_find_each_row_where_it_lives(synced):
    hub, routed = synced
    by_song = routed.query("playlist_songs", ["id"], {"column": "song_id", "value": ["A"]})
    assert sorted(r["id"] for r in by_song) == ["C:A", "S:A"]
    assert all(r["deleted_at"] is None for r in by_song)
    hub.queries = 0
    inbox = routed.query("playlist_songs", ["id"], {"column": "playlist_id", "value": ["IN"]})
    assert [r["id"] for r in inbox] == ["IN:B"] and hub.queries == 0
    loaded = routed.shown(list(hub.rows.values()))
    assert sorted(r["id"] for r in loaded) == ["C:A", "IN:B", "S:A"]
    assert all(r["deleted_at"] is None for r in loaded), "retired rows are not memberships"


def test_a_row_another_writer_left_in_soma_is_taken_over_by_the_next_sync(synced, settings):
    hub, routed = synced
    hub.rows["S:C"] = member("S", "C")
    hub.rows["S:A"] = member("S", "A", added_at="2026-05-05T00:00:00.000Z")
    loaded = {r["id"]: r for r in routed.shown(list(hub.rows.values()))}
    assert "S:C" in loaded, "the sync that finds it already plans with it"
    assert loaded["S:A"]["added_at"] == "2026-05-05T00:00:00.000Z" and len(loaded) == 4
    shown.adopt(settings, routed, mirror(KINDS), STAMP)
    assert "S:C" in stored(settings)["rows"] and hub.live() == ["C:A"]


def test_a_row_still_waiting_to_be_retired_never_comes_back(settings):
    hub = FakeHub([member("S", "A"), member("S", "B")])
    routed = shown.route(settings, hub)
    routed.shown(list(hub.rows.values()))
    hub.fail = True
    shown.adopt(settings, routed, mirror(KINDS), STAMP)  # Soma refuses the retirement
    assert stored(settings)["retiring"] == ["S:A", "S:B"] and hub.live() == ["S:A", "S:B"]
    routed.push("playlist_songs", [{"id": "S:A", "deleted_at": STAMP}])  # removed meanwhile
    hub.fail = False
    routed.shown(list(hub.rows.values()))
    shown.adopt(settings, routed, mirror(KINDS), STAMP)
    assert sorted(stored(settings)["rows"]) == ["S:B"]
    assert hub.live() == [] and stored(settings)["retiring"] == []


def test_a_playlist_made_hand_edited_gets_its_rows_back_in_soma(synced, settings):
    hub, routed = synced
    routed.shown(list(hub.rows.values()))
    shown.adopt(settings, routed, mirror({**KINDS, "S": "curated"}), STAMP)
    assert hub.live() == ["C:A", "S:A"]
    assert sorted(stored(settings)["rows"]) == ["IN:B"] and stored(settings)["ruled"] == ["IN"]


def test_a_deleted_playlist_drops_its_rows(synced, settings):
    hub, routed = synced
    routed.shown(list(hub.rows.values()))
    shown.adopt(settings, routed, mirror({"IN": "inbox", "C": "curated"}), STAMP)
    assert sorted(stored(settings)["rows"]) == ["IN:B"] and hub.live() == ["C:A"]


def test_two_lanes_writing_at_once_both_land(synced, settings, recovery_bucket):
    _, routed = synced
    other = shown.route(settings, FakeHub())

    def rival():
        recovery_bucket.after_read = lambda: None
        other.push("playlist_songs", [member("IN", "C")])

    recovery_bucket.after_read = rival
    routed.push("playlist_songs", [member("S", "B")])
    assert sorted(stored(settings)["rows"]) == ["IN:B", "IN:C", "S:A", "S:B"]
    assert recovery_bucket.conflicts == 1


def test_a_large_takeover_is_retired_over_several_syncs(settings, monkeypatch):
    monkeypatch.setattr(shown, "RETIRE", 2)
    monkeypatch.setattr(shown, "CHUNK", 1)
    hub = FakeHub([member("S", i) for i in "ABC"])
    routed = shown.route(settings, hub)
    routed.shown(list(hub.rows.values()))
    shown.adopt(settings, routed, mirror(KINDS), STAMP)
    assert hub.live() == ["S:C"] and stored(settings)["retiring"] == ["S:C"]
    loaded = routed.shown(list(hub.rows.values()))
    assert sorted(r["id"] for r in loaded) == ["S:A", "S:B", "S:C"]
    shown.adopt(settings, routed, mirror(KINDS), STAMP)
    assert hub.live() == [] and len(stored(settings)["rows"]) == 3


def test_a_batch_soma_finds_too_costly_is_sent_in_halves(settings):
    hub = FakeHub([member("S", i) for i in "ABCDE"])
    hub.budget = 2
    routed = shown.route(settings, hub)
    routed.shown(list(hub.rows.values()))
    m = mirror(KINDS, deleted=[("IN", i, STAMP) for i in "ABC"])
    shown.adopt(settings, routed, m, STAMP)
    assert sorted(r["id"] for r in hub.songs) == ["A", "B", "C"]
    assert hub.live() == [] and stored(settings)["retiring"] == []


def test_another_refusal_is_not_retried(settings):
    hub = FakeHub()
    hub.fail = True
    with pytest.raises(HubError):
        shown._push(hub, "playlist_songs", [member("C", "A"), member("C", "B")])
