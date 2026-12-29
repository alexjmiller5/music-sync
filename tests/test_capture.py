from datetime import datetime, timezone
import gzip
import json
from copy import deepcopy

import pytest

from core import capture
from tests.hubsim import HubReads


@pytest.fixture(autouse=True)
def archive_io(monkeypatch):
    # monkeypatch, like the tests below: mixing it with mocker leaves the fakes behind.
    monkeypatch.setattr("core.archive.get", lambda *a, **kw: None)
    monkeypatch.setattr("core.archive.put", lambda *a, **kw: None)


NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)


def track(tid, name, artist, isrc="USUM71703861", playable=True):
    return {
        "id": tid,
        "uri": f"spotify:track:{tid}",
        "name": name,
        "is_playable": playable,
        "artists": [{"name": artist}],
        "external_ids": {"isrc": isrc},
        "album": {"name": "a", "release_date": "2017-01-01"},
    }


def test_best_match_normalizes_title_and_artist():
    tracks = [
        track("1", "Money Trees", "Kendrick Lamar"),
        track("2", "Money Trees - Live", "Kendrick Lamar"),
    ]
    assert capture.best_match("money trees", "Kendrick Lamar", tracks)["id"] == "1"
    assert capture.best_match("Nope", "Kendrick Lamar", tracks) is None


def test_best_match_preserves_version_suffixes():
    tracks = [
        track("1", "T-Shirt", "Migos"),
        track("2", "T", "Migos"),
    ]
    assert capture.best_match("T-Shirt", "Migos", tracks)["id"] == "1"
    tracks = [
        track("2", "Money Trees - Live", "Kendrick Lamar"),
    ]
    assert capture.best_match("Money Trees", "Kendrick Lamar", tracks) is None


def test_best_match_prefers_the_exact_release_over_a_live_version():
    tracks = [
        track("live", "Song - Live", "Artist"),
        track("studio", "Song", "Artist"),
    ]

    assert capture.best_match("Song", "Artist", tracks)["id"] == "studio"


@pytest.mark.parametrize(
    "title,artist,tracks",
    [
        ("Song - Remix", "Artist", [track("studio", "Song", "Artist")]),
        ("Song", "Artist", [track("unrelated", "Song", "Unrelated")]),
    ],
)
def test_best_match_rejects_wrong_version_and_artist(title, artist, tracks):
    assert capture.best_match(title, artist, tracks) is None


class FakeSpotify:
    def __init__(self, tracks, inbox_items=()):
        self.tracks, self.inbox_items, self.calls, self.searches = (
            tracks,
            list(inbox_items),
            [],
            [],
        )

    def search_track(self, title, artist, market):
        self.searches.append(("metadata", title, artist, market))
        return self.tracks

    def search_isrc(self, isrc, market):
        self.searches.append(("isrc", isrc, market))
        return self.tracks

    def find_tracks(self, q, market):
        return []  # no other version (tests/test_versions.py has those)

    def add_items(self, pid, uris, position=None):
        self.calls.append(("add", pid, uris))
        self.positions = [*getattr(self, "positions", []), position]
        # Add the matched track to inbox_items so it shows up in get_playlist_items
        at = len(self.inbox_items) if position is None else position
        for uri in uris:
            for t in self.tracks:
                if t["uri"] == uri:
                    self.inbox_items.insert(
                        at,
                        {
                            "added_at": "2026-09-08T12:00:00.000Z",
                            "item": t,
                        },
                    )
                    break

    def remove_items(self, pid, uris):
        self.calls.append(("remove", pid, uris))

    def get_playlist_items(self, pid, market):
        return self.inbox_items


class FakeHub(HubReads):
    def catalog(self):
        from tests.test_metadata_contract import catalog

        return catalog()

    def __init__(self, playlists, songs=(), memberships=()):
        self.tables = {
            "playlists": playlists,
            "songs": list(songs),
            "playlist_songs": list(memberships),
            "provenance": [],
        }
        self.pushed, self.inserted = [], []

    def pull(self, table, columns, since="", where=None):
        rows = self.tables[table]
        rows = [r for r in rows if all(r.get(k) == v for k, v in (where or {}).items())]
        return [{c: r.get(c) for c in columns} for r in rows]

    def insert_rows(self, table, rows):
        self.inserted.extend(rows)
        return {"inserted": [r["id"] for r in rows], "existing": [], "rejected": []}

    def push(self, table, rows):
        self.pushed.append((table, rows))
        return {"upserted": len(rows), "rejected": []}


INBOX = [
    {
        "id": "IN",
        "name": "new songs",
        "kind": "inbox",
        "rule": None,
        "description": None,
        "snapshot_id": None,
        "pinned": 1,
        "expires_at": None,
        "deleted_at": None,
    }
]


def test_resolve_track_uses_isrc_and_requires_candidate_isrc(settings):
    matching = track("match", "Different metadata", "Someone", isrc="USAAA2600001")
    spotify = FakeSpotify([matching])
    payload = {"title": "Song", "artist": "Artist", "isrc": "USAAA2600001"}

    assert capture.resolve_track(payload, spotify, settings) == matching
    assert spotify.searches == [("isrc", "USAAA2600001", "US")]

    spotify = FakeSpotify([track("wrong", "Song", "Artist", isrc="USAAA2600002")])
    assert capture.resolve_track(payload, spotify, settings) is None
    assert spotify.searches == [("isrc", "USAAA2600001", "US")]


def test_capture_adds_new_song_with_shazam_edge(settings):
    sp, hub = FakeSpotify([track("1", "Money Trees", "Kendrick Lamar")]), FakeHub(INBOX)
    out = capture.capture(
        {
            "title": "Money Trees",
            "artist": "Kendrick Lamar",
            "apple_music_id": "12",
            "shazam_url": "https://s",
        },
        sp,
        hub,
        settings,
        NOW,
    )
    assert out == {
        "ok": True,
        "message": "Money Trees by Kendrick Lamar added to new songs",
        "isrc": "USUM71703861",
    }
    assert ("add", "IN", ["spotify:track:1"]) in sp.calls
    tables = dict(hub.pushed)
    assert tables["songs"][0]["id"] == "USUM71703861" and tables["songs"][0]["liked"] == 0
    assert tables["playlist_songs"][0]["id"] == "IN:USUM71703861"
    edge = tables["provenance"][0]
    assert (
        edge["id"] == "shazam:12:USUM71703861"
        and edge["from_kind"] == "shazam"
        and edge["detail"]["created_row"] == 1
    )


def test_capture_outside_the_worker_resumes_the_mirror_cache_but_never_writes_it(settings, mocker):
    # The serialized worker owns the incremental cache; a concurrent writer could
    # leave its cursor ahead of its rows. Queue delivery starts from it, so it
    # pulls only what arrived since, and never writes it back.
    from core import mirror

    store, puts = {}, []
    mocker.patch("core.archive.get", side_effect=lambda s, key: store.get(key))
    mocker.patch(
        "core.archive.put",
        side_effect=lambda s, key, data: (puts.append(key), store.__setitem__(key, data)),
    )
    stamped = "2026-10-01T00:00:00.000Z"
    sp, hub = (
        FakeSpotify([track("1", "Money Trees", "Kendrick Lamar")]),
        FakeHub([{**INBOX[0], "hub_at": stamped}]),
    )
    reads, read = [], hub.read
    hub.read = lambda route, body: (reads.append((route, body)), read(route, body))[1]
    payload = {
        "title": "Money Trees",
        "artist": "Kendrick Lamar",
        "apple_music_id": "12",
        "shazam_url": "https://s",
    }
    capture.capture(payload, sp, hub, settings, NOW)
    assert mirror.cache_key(settings.workspace) in puts, "the worker path still checkpoints"
    puts.clear()
    reads.clear()
    out = capture.capture(payload, sp, hub, settings, NOW, use_cache=False)
    assert out["ok"] is True
    assert [key for key in puts if key.startswith("music-sync/mirror-cache/")] == []
    # Nothing new on the hub: the held cache answers after one cursor request.
    assert [route for route, _ in reads] == ["/v1/cursor"]


def test_capture_already_in_inbox(settings, capture_path):
    hub = FakeHub(
        INBOX,
        songs=[{"id": "USUM71703861", "liked": 0, "deleted_at": None}],
        memberships=[
            {
                "id": "IN:USUM71703861",
                "playlist_id": "IN",
                "song_id": "USUM71703861",
                "spotify_track_id": "1",
                "added_at": "t",
                "deleted_at": None,
            }
        ],
    )
    tr = track("1", "Money Trees", "Kendrick Lamar")
    sp = FakeSpotify([tr], inbox_items=[{"added_at": "t", "item": tr}])
    out = capture.capture(
        {"title": "Money Trees", "artist": "Kendrick Lamar"}, sp, hub, settings, NOW
    )
    assert out["ok"] and "already" in out["message"] and sp.calls == []


def test_capture_no_match_and_missing_fields(settings):
    sp, hub = FakeSpotify([]), FakeHub(INBOX)
    assert capture.capture({"title": "X", "artist": "Y"}, sp, hub, settings, NOW) == {
        "ok": False,
        "message": "Could not find X by Y on Spotify",
        "isrc": None,
    }
    assert (
        capture.capture({"title": "X"}, sp, hub, settings, NOW)["message"]
        == "title and artist required"
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_capture_does_not_guess_between_recordings_with_identical_metadata(settings, reverse):
    tracks = [
        track("recording-a", "Song", "Artist", isrc="USAAA2600001"),
        track("recording-b", "Song", "Artist", isrc="USAAA2600002"),
    ]
    sp, hub = FakeSpotify(tracks[::-1] if reverse else tracks), FakeHub(INBOX)
    result = capture.capture({"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW)
    assert result["ok"] is False
    assert result["isrc"] is None
    assert sp.calls == []
    assert hub.pushed == []


def test_best_match_keeps_aliases_of_one_recording():
    tracks = [track("alias-a", "Song", "Artist"), track("alias-b", "Song", "Artist")]
    assert capture.best_match("Song", "Artist", tracks) == tracks[0]


def test_capture_trims_inbox(settings, capture_path):
    items = [
        {
            "added_at": f"2026-08-{i + 1:02d}T00:00:00.000Z",
            "item": track(str(i), "n", "a", isrc=f"US{i:010d}"[:12]),
        }
        for i in range(3)
    ]
    members = [
        {
            "id": f"IN:US{i:010d}"[:15],
            "playlist_id": "IN",
            "song_id": f"US{i:010d}"[:12],
            "spotify_track_id": str(i),
            "added_at": items[i]["added_at"],
            "deleted_at": None,
        }
        for i in range(3)
    ]
    sp, hub = (
        FakeSpotify([track("9", "New", "A", isrc="GBBTV1101287")], inbox_items=items),
        FakeHub(INBOX, memberships=members),
    )
    settings.inbox_cap = 2
    capture.capture({"title": "New", "artist": "A"}, sp, hub, settings, NOW)
    # With 3 existing items + 1 new = 4 total, inbox_cap=2 removes the 2 that came
    # your way longest ago (these have no catalog time, so their Spotify add time)
    removed = [sorted(c[2]) for c in sp.calls if c[0] == "remove"]
    assert removed == [["spotify:track:0", "spotify:track:1"]]
    # The new song (track:9) must not be in any remove call
    for call in sp.calls:
        if call[0] == "remove":
            assert "spotify:track:9" not in call[2]
    # Each trimmed song records when it left, so the rules view keeps it out.
    left = [r for t, rows in hub.pushed if t == "songs" for r in rows if "new_songs_left_at" in r]
    assert sorted(r["id"] for r in left) == ["US0000000000", "US0000000001"]


def test_capture_never_evicts_an_inbox_song_the_catalog_has_not_imported(settings, capture_path):
    items = [
        {
            "added_at": f"2026-08-{i + 1:02d}T00:00:00.000Z",
            "item": track(str(i), "n", "a", isrc=f"US{i:010d}"[:12]),
        }
        for i in range(2)
    ]
    cataloged = {
        "id": "IN:US0000000001",
        "playlist_id": "IN",
        "song_id": "US0000000001",
        "spotify_track_id": "1",
        "added_at": items[1]["added_at"],
        "deleted_at": None,
    }
    sp = FakeSpotify([track("9", "New", "A", isrc="GBBTV1101287")], inbox_items=items)
    hub = FakeHub(INBOX, memberships=[cataloged])
    settings.inbox_cap = 1
    capture.capture({"title": "New", "artist": "A"}, sp, hub, settings, NOW)
    removed = [uri for call in sp.calls if call[0] == "remove" for uri in call[2]]
    # Item 0 was added by hand and never imported: it waits for reconciliation.
    assert removed == ["spotify:track:1"]


@pytest.mark.parametrize("known", [False, True])
def test_capture_first_write_keeps_resolved_and_expiring_metadata(
    settings, mocker, known, capture_path
):
    tr = track("resolved", "Title", "Artist", isrc="USAAA2600001")
    tr.update(duration_ms=123456, linked_from={"id": "original"})
    old = {
        "added_at": "2020-01-01T00:00:00Z",
        "track": track("old", "Old title", "Old artist", isrc="USAAA2600002"),
    }
    sp = FakeSpotify([tr], [old])
    member = {
        "id": "IN:USAAA2600002",
        "playlist_id": "IN",
        "song_id": "USAAA2600002",
        "spotify_track_id": "old",
        "added_at": old["added_at"],
        "deleted_at": None,
    }
    hub = FakeHub(
        INBOX, songs=[{"id": "USAAA2600001", "liked": 1}] if known else [], memberships=[member]
    )
    settings.inbox_cap = 1
    saved = {}
    before = deepcopy(sp.inbox_items)

    def archive(settings, key, data):
        if key.startswith(
            (
                "music-sync/mirror-cache/",
                "music-sync/live-edits/",
                "music-sync/sort-queue/",
                "music-sync/version-queue/",
            )
        ):
            return  # not capture evidence
        assert sp.calls == [] and hub.pushed == []
        saved[key] = json.loads(gzip.decompress(data))

    mocker.patch("core.archive.put", side_effect=archive)
    out = capture.capture({"title": "Title", "artist": "Artist"}, sp, hub, settings, NOW)
    assert out["ok"]
    source, body = next(iter(saved.items()))
    assert body == {
        "playlist_id": "IN",
        "items": before,
        "resolved_track": tr,
        "capture": {"title": "Title", "artist": "Artist"},
        "received_at": "2026-09-08T12:00:00.000Z",
        "market": "US",
    }
    songs = [r for table, rows in hub.pushed if table == "songs" for r in rows]
    resolved = next(r for r in songs if r["id"] == "USAAA2600001")
    assert resolved["title"] == "Title" and resolved["duration_ms"] == 123456
    assert resolved["album"] == "a" and resolved["album_year"] == 2017
    assert resolved["spotify_ids"] == ["original", "resolved"]
    assert ("liked" in resolved) is (not known)
    expired = next(r for r in songs if r["id"] == "USAAA2600002")
    assert expired["title"] == "Old title" and expired["spotify_ids"] == ["old"]
    assert ("remove", "IN", ["spotify:track:old"]) in sp.calls
    edges = [r for table, rows in hub.pushed if table == "provenance" for r in rows]
    direct = [r for r in edges if r["rel"] == "evidence_of"]
    assert direct and all(r["from_ref"] == source for r in direct)
    assert all(r["detail"]["observed_at"] == "2026-09-08T12:00:00.000Z" for r in direct)
    origin = next(r for r in [*edges, *hub.inserted] if r["from_kind"] == "shazam")
    assert origin["rel"] == "imported_from" and origin["detail"]["created_row"] == int(not known)


def test_known_capture_refreshes_metadata_even_when_already_in_inbox(settings, capture_path):
    tr = track("observed", "Title", "Artist", isrc="USAAA2600001")
    sp = FakeSpotify([tr], [{"added_at": "2020-01-01T00:00:00Z", "item": tr}])
    hub = FakeHub(INBOX, songs=[{"id": "USAAA2600001", "liked": 1, "title": "Stale title"}])
    assert capture.capture({"title": "Title", "artist": "Artist"}, sp, hub, settings, NOW)["ok"]
    assert sp.calls == []
    song = next(r for table, rows in hub.pushed if table == "songs" for r in rows)
    assert song["title"] == "Title" and "liked" not in song


def test_pending_replay_blocks_capture_before_search_or_hub_read(settings, monkeypatch):
    pending = gzip.compress(
        json.dumps(
            {
                "intent": "metadata_replay",
                "writes": False,
                "planned": [],
                "operations": [],
            }
        ).encode()
    )
    monkeypatch.setattr(capture.archive, "get", lambda *args: pending)
    out = capture.capture({"title": "Title", "artist": "Artist"}, object(), object(), settings, NOW)
    assert not out["ok"] and "recovery" in out["message"]


def test_capture_archive_retains_recognition_request_without_inventing_recognition_time(
    settings, mocker
):
    import gzip
    import json
    from tests.test_release_regressions import Store, Spotify, NOW
    from core import capture, archive

    objects = {}
    mocker.patch.object(archive, "get", return_value=None)
    mocker.patch.object(
        archive,
        "put",
        side_effect=lambda settings, key, body: objects.__setitem__(
            key, json.loads(gzip.decompress(body))
        ),
    )
    payload = {
        "capture_id": "00000000-0000-4000-8000-000000000001",
        "title": "Song",
        "artist": "Artist",
        "apple_music_id": "123",
        "shazam_url": "https://example.test/recognition",
    }
    out = capture.capture(
        payload, Spotify(items=[]), Store(kind="inbox", member=False), settings, NOW
    )
    assert out["ok"]
    original = next(
        v for k, v in objects.items() if k.startswith("raw/spotify-capture/") and "events" not in k
    )
    assert original["capture"] == payload
    assert original["received_at"] == "2026-09-08T12:00:00.000Z"
    assert "recognized_at" not in original
    assert original["market"] == "US"


def test_recognition_events_survive_retries_and_repeat_recognition(settings, monkeypatch):
    from datetime import timedelta

    objects = {}
    monkeypatch.setattr(capture.archive, "get", lambda s, k: objects.get(k))
    monkeypatch.setattr(capture.archive, "put", lambda s, k, v: objects.__setitem__(k, v))
    tr = track("observed", "Song", "Artist")
    sp = FakeSpotify([tr])
    hub = FakeHub(INBOX)
    inserted = {}

    def insert(table, rows):
        assert table == "provenance"
        for row in rows:
            inserted.setdefault(row["id"], row)

    hub.insert_rows = insert
    payload = {
        "capture_id": "capture-one",
        "title": "Song",
        "artist": "Artist",
        "recognized_at": "2026-09-01T08:12:34.123456-04:00",
    }
    capture.capture(payload, sp, hub, settings, NOW, client_id="phone")
    original = dict(objects)
    capture.capture(payload, sp, hub, settings, NOW + timedelta(days=1), client_id="phone")
    assert len(inserted) == 1
    edge = next(iter(inserted.values()))
    key, locator = edge["from_ref"], edge["detail"]["locator"]
    assert locator == "/event" and objects[key] == original[key]
    event = json.loads(gzip.decompress(objects[key]))["event"]
    assert event["payload"] == payload
    assert event["received_at"] == "2026-09-08T12:00:00.000Z"
    assert event["recognized_at"] == payload["recognized_at"]
    assert edge["detail"] == {"kind": "shazam_recognition", "locator": "/event"}
    assert edge["from_kind"] == "takeout" and edge["rel"] == "evidence_of"
    assert edge["updated_at"] == event["received_at"] and edge["field"] is None
    capture.capture(
        {**payload, "capture_id": "capture-two"},
        sp,
        hub,
        settings,
        NOW + timedelta(days=2),
        client_id="phone",
    )
    assert len(inserted) == 2
    assert len([c for c in sp.calls if c[0] == "add"]) == 1


def test_recognition_identity_is_client_scoped_and_missing_date_stays_unknown(
    settings, monkeypatch
):
    objects, events = {}, []
    monkeypatch.setattr(capture.archive, "get", lambda s, k: objects.get(k))
    monkeypatch.setattr(capture.archive, "put", lambda s, k, v: objects.__setitem__(k, v))
    tr = track("observed", "Song", "Artist")
    sp, hub = FakeSpotify([tr]), FakeHub(INBOX)
    hub.insert_rows = lambda table, rows: events.extend(rows)
    payload = {"capture_id": "same-id", "title": "Song", "artist": "Artist"}
    for client in ["one", "two"]:
        capture.capture(payload, sp, hub, settings, NOW, client_id=client)
    assert len({row["id"] for row in events}) == 2
    for row in events:
        event = json.loads(gzip.decompress(objects[row["from_ref"]]))["event"]
        assert event["recognized_at"] is None


def test_changed_recognition_payload_cannot_overwrite_retained_event(settings, monkeypatch):
    objects = {}
    monkeypatch.setattr(capture.archive, "get", lambda s, k: objects.get(k))
    monkeypatch.setattr(capture.archive, "put", lambda s, k, v: objects.__setitem__(k, v))
    sp, hub = FakeSpotify([track("t", "Song", "Artist")]), FakeHub(INBOX)
    hub.insert_rows = lambda *args: None
    payload = {"capture_id": "same-id", "title": "Song", "artist": "Artist"}
    capture.capture(payload, sp, hub, settings, NOW, client_id="phone")
    before = dict(objects)
    sp.calls.clear()
    with pytest.raises(ValueError, match="different payload"):
        capture.capture(
            {**payload, "shazam_url": "https://example.test/changed"},
            sp,
            hub,
            settings,
            NOW,
            client_id="phone",
        )
    assert all(objects[key] == value for key, value in before.items())
    assert sp.calls == []


def test_event_insert_failure_retries_same_evidence_without_another_spotify_add(
    settings, monkeypatch, capture_path
):
    from datetime import timedelta

    from core.hub import HubError

    objects, attempts = {}, []
    monkeypatch.setattr(capture.archive, "get", lambda s, k: objects.get(k))
    monkeypatch.setattr(capture.archive, "put", lambda s, k, v: objects.__setitem__(k, v))
    sp, hub = FakeSpotify([track("t", "Song", "Artist")]), FakeHub(INBOX)

    def insert(table, rows):
        attempts.append(deepcopy(rows))
        if len(attempts) == 1:
            raise HubError("incomplete or rejected insert receipt")
        return {"inserted": [], "existing": [rows[0]["id"]], "rejected": []}

    hub.insert_rows = insert
    payload = {"capture_id": "same-event", "title": "Song", "artist": "Artist"}
    with pytest.raises(HubError):
        capture.capture(payload, sp, hub, settings, NOW, client_id="phone")
    original = dict(objects)
    assert capture.capture(payload, sp, hub, settings, NOW + timedelta(days=1), client_id="phone")[
        "ok"
    ]
    assert attempts[0] == attempts[1]
    assert all(objects[key] == value for key, value in original.items())
    assert len([c for c in sp.calls if c[0] == "add"]) == 1


def test_a_capture_lands_in_new_songs_at_its_listening_time(settings, capture_path):
    # New songs is newest first; a capture heard between two songs goes between them.
    newer = {
        "added_at": "2026-09-08T00:00:00.000Z",
        "item": track("n", "N", "a", isrc="USAAA2600001"),
    }
    older = {
        "added_at": "2026-09-01T00:00:00.000Z",
        "item": track("o", "O", "a", isrc="USAAA2600002"),
    }
    sp = FakeSpotify([track("9", "Heard", "A", isrc="GBBTV1101287")], inbox_items=[newer, older])
    hub = FakeHub(
        INBOX,
        songs=[
            {"id": "USAAA2600001", "liked": 0, "shazam_last_at": "2026-09-08T00:00:00.000Z"},
            {"id": "USAAA2600002", "liked": 1, "liked_at": "2026-09-01T00:00:00.000Z"},
        ],
    )
    payload = {
        "title": "Heard",
        "artist": "A",
        "capture_id": "00000000-0000-4000-8000-000000000009",
    }
    payload["recognized_at"] = "2026-09-05T00:00:00.000Z"
    out = capture.capture(payload, sp, hub, settings, NOW, client_id="c")
    assert out["ok"] and sp.positions == [1]
    assert [i["item"]["id"] for i in sp.inbox_items] == ["n", "9", "o"]


def test_a_shazam_of_a_liked_song_lands_at_its_listening_time_not_its_like(settings, capture_path):
    newer = {
        "added_at": "2026-09-08T00:00:00.000Z",
        "item": track("n", "N", "a", isrc="USAAA2600001"),
    }
    older = {
        "added_at": "2026-09-01T00:00:00.000Z",
        "item": track("o", "O", "a", isrc="USAAA2600002"),
    }
    sp = FakeSpotify([track("9", "Heard", "A", isrc="GBBTV1101287")], inbox_items=[newer, older])
    hub = FakeHub(
        INBOX,
        songs=[
            {"id": "USAAA2600001", "liked": 0, "shazam_last_at": "2026-09-08T00:00:00.000Z"},
            {"id": "USAAA2600002", "liked": 1, "liked_at": "2026-09-01T00:00:00.000Z"},
            # Liked after it was heard: the like does not place it.
            {"id": "GBBTV1101287", "liked": 1, "liked_at": "2026-09-09T00:00:00.000Z"},
        ],
    )
    payload = {
        "title": "Heard",
        "artist": "A",
        "capture_id": "00000000-0000-4000-8000-000000000009",
        "recognized_at": "2026-09-05T00:00:00.000Z",
    }
    out = capture.capture(payload, sp, hub, settings, NOW, client_id="c")
    assert out["ok"] and sp.positions == [1]
    assert [i["item"]["id"] for i in sp.inbox_items] == ["n", "9", "o"]


class PickHub(FakeHub):
    def __init__(self, rows):
        super().__init__(INBOX, songs=rows)


def picking_spotify(*tracks):
    sp = FakeSpotify([track("searched", "Song", "Artist", isrc="USAAA2600009")])
    by_id = {t["id"]: t for t in tracks}
    sp.get_track = lambda track_id, market: by_id[track_id]
    return sp


def test_a_version_picked_for_a_capture_is_used_instead_of_a_search(settings):
    cid = "00000000-0000-4000-8000-000000000007"
    pick = track("picked", "Song (Live)", "Artist", isrc="USAAA2600002")
    hub = PickHub(
        [{"id": "USAAA2600002", "liked": 0, "spotify_ids": '["picked"]', "resolves_capture": cid}]
    )
    sp = picking_spotify(pick)
    payload = {"title": "Song", "artist": "Artist", "capture_id": cid}
    assert capture.resolve_track(payload, sp, settings, hub=hub) == pick
    assert sp.searches == []


def test_a_pick_whose_recording_does_not_match_its_row_is_ignored(settings):
    cid = "00000000-0000-4000-8000-000000000007"
    wrong = track("picked", "Song", "Artist", isrc="USAAA2600003")
    hub = PickHub(
        [{"id": "USAAA2600002", "liked": 0, "spotify_ids": '["picked"]', "resolves_capture": cid}]
    )
    sp = picking_spotify(wrong)
    payload = {"title": "Song", "artist": "Artist", "capture_id": cid}
    # The pick is refused, so the ordinary exact search decides.
    assert capture.resolve_track(payload, sp, settings, hub=hub)["id"] == "searched"
    assert sp.searches == [("metadata", "Song", "Artist", "US")]


class ScopedHub(FakeHub):
    def pull_many(self, table, columns, key, values, where):
        return self.query(
            table,
            columns,
            {
                "and": [
                    *({"column": k, "op": "eq", "value": v} for k, v in where.items()),
                    {"column": key, "op": "in", "value": list(values)},
                ]
            },
        )

    def supports_queries(self):
        return True

    def query(self, table, columns, filter=None):
        def matches(row, predicate):
            if "and" in predicate:
                return all(matches(row, p) for p in predicate["and"])
            value = row.get(predicate["column"])
            return (
                value in predicate["value"]
                if predicate["op"] == "in"
                else value == predicate["value"]
            )

        assert filter is not None, "capture may not scan an entire table"
        rows = [r for r in self.tables[table] if matches(r, filter)]
        self.__dict__.setdefault("queries", []).append((table, filter, [r["id"] for r in rows]))
        assert all(r["id"] != "unrelated" for r in rows)
        return [{c: r.get(c) for c in columns} for r in rows]

    def pull(self, table, columns, since="", where=None):
        assert where and (where.get("to_ref") or where.get("resolves_capture")), "broad mirror read"
        return super().pull(table, columns, since, where)


def test_queued_capture_uses_only_inbox_context_and_retains_deleted_curation(settings, mocker):
    from core import mirror

    old = "USAAA2600001"
    sp = FakeSpotify(
        [track("new", "Song", "Artist")],
        inbox_items=[
            {"added_at": "2026-09-07T00:00:00.000Z", "item": track("old", "Old", "Artist", old)}
        ],
    )
    hub = ScopedHub(
        [*INBOX, {"id": "curated", "kind": "curated"}],
        songs=[
            {
                "id": old,
                "liked": 1,
                "liked_at": "2026-09-07T00:00:00.000Z",
                "shazam_last_at": "2026-09-01T00:00:00.000Z",
            },
            {"id": "unrelated"},
        ],
        memberships=[
            {
                "id": "curated:" + old,
                "playlist_id": "curated",
                "song_id": old,
                "added_at": "2026-08-01T00:00:00.000Z",
                "deleted_at": "gone",
            }
        ],
    )
    hub.tables["provenance"] = [
        {
            "id": "unrelated",
            "to_kind": "songs",
            "to_ref": "unrelated",
            "rel": "evidence_of",
            "asserted_by": "music-sync",
        }
    ]
    hub.queries = []
    cache = mocker.patch.object(
        mirror, "load_cache", side_effect=AssertionError("mirror cache read")
    )
    save = mocker.patch.object(
        mirror, "save_cache", side_effect=AssertionError("mirror cache write")
    )
    outcome = []
    result = capture.capture(
        {"title": "Song", "artist": "Artist", "recognized_at": "2026-09-05T00:00:00.000Z"},
        sp,
        hub,
        settings,
        NOW,
        use_cache=False,
        record_outcome=outcome.append,
    )
    assert result["ok"] is True and sp.positions == [0]
    assert outcome == ["unknown", "added"]
    assert {q[0] for q in hub.queries} == {"playlists", "songs", "playlist_songs", "provenance"}
    assert len(hub.queries) == 4
    evidence = [f["and"][-1]["value"] for t, f, _ in hub.queries if t == "provenance"]
    assert evidence == [[result["isrc"]]]  # a request per four songs: only this one's
    assert not any(e.get("to_ref") == old for e in hub.tables["provenance"])
    cache.assert_not_called()
    save.assert_not_called()


def test_scoped_context_failure_stops_before_spotify_add(settings):
    from core.hub import HubError

    hub = ScopedHub(INBOX)
    hub.queries = []

    def unavailable(*args, **kw):
        raise HubError("query unavailable")

    hub.query = unavailable
    sp = FakeSpotify([track("new", "Song", "Artist")])
    with pytest.raises(HubError, match="query unavailable"):
        capture.capture(
            {"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW, use_cache=False
        )
    assert sp.calls == []


@pytest.fixture(params=["worker", "queued"])
def capture_path(request, monkeypatch):
    if request.param == "queued":
        original = capture.capture
        monkeypatch.setattr(
            capture, "capture", lambda *a, **kw: original(*a, **{**kw, "use_cache": False})
        )
        monkeypatch.setattr(FakeHub, "supports_queries", lambda self: True, raising=False)
        monkeypatch.setattr(FakeHub, "query", ScopedHub.query, raising=False)
        monkeypatch.setattr(FakeHub, "pull_many", ScopedHub.pull_many, raising=False)


@pytest.mark.parametrize(("playable", "expects_intent"), [(True, True), (False, False)])
def test_new_queued_capture_requests_like_only_when_playable(settings, playable, expects_intent):
    settings.shazam_auto_like_since = "2026-01-01T00:00:00Z"
    selected = track("only", "New song", "Artist", playable=playable)
    sp, hub = FakeSpotify([selected]), FakeHub(INBOX)
    transitions = []

    def record(value, *, new_like_uri=None):
        transitions.append((value, new_like_uri))

    out = capture.capture(
        {
            "capture_id": "a5504812-e12c-46f1-95f5-3edeb4818bbe",
            "title": "New song",
            "artist": "Artist",
            "apple_music_id": "12",
            "shazam_url": "https://s",
        },
        sp,
        hub,
        settings,
        NOW,
        resolved_track=selected,
        record_outcome=record,
        client_id="fixture",
    )
    assert out["ok"]
    assert transitions == [
        ("unknown", None),
        ("added", "spotify:track:only" if expects_intent else None),
    ]


def test_capture_saves_the_song_in_soma_before_adding_it_to_spotify(settings):
    """Soma holds the facts: a song and its Shazam are kept even when Spotify fails."""
    order = []
    sp, hub = FakeSpotify([track("1", "Money Trees", "Kendrick Lamar")]), FakeHub(INBOX)
    push, insert = hub.push, hub.insert_rows
    hub.push = lambda table, rows: (order.append(table), push(table, rows))[1]
    hub.insert_rows = lambda table, rows: (order.append(table), insert(table, rows))[1]

    def refuse(pid, uris, position=None):
        order.append("spotify add")
        raise RuntimeError("Spotify is down")

    sp.add_items = refuse
    payload = {"title": "Money Trees", "artist": "Kendrick Lamar", "apple_music_id": "12"}
    with pytest.raises(RuntimeError):
        capture.capture(dict(payload), sp, hub, settings, NOW)

    assert order.index("songs") < order.index("spotify add")
    assert order.index("provenance") < order.index("spotify add")
    assert "playlist_songs" not in order  # Spotify never confirmed the playlist
    tables = dict(hub.pushed)
    assert tables["songs"][0]["id"] == "USUM71703861"
    assert tables["provenance"][0]["detail"]["created_row"] == 1


def test_capture_retry_keeps_the_record_of_who_created_the_song(settings):
    known = {"id": "USUM71703861", "liked": 0, "spotify_ids": ["1"], "first_seen": "2026-09-08"}
    sp = FakeSpotify([track("1", "Money Trees", "Kendrick Lamar")])
    hub = FakeHub(INBOX, songs=[known])
    payload = {"title": "Money Trees", "artist": "Kendrick Lamar", "apple_music_id": "12"}
    capture.capture(payload, sp, hub, settings, NOW)

    pushed = [r for table, rows in hub.pushed if table == "provenance" for r in rows]
    assert not any(r["id"] == "shazam:12:USUM71703861" for r in pushed)  # never overwritten
    edge = next(r for r in hub.inserted if r["id"] == "shazam:12:USUM71703861")
    assert edge["detail"]["created_row"] == 0
