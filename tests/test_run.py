from datetime import datetime, timezone
from copy import deepcopy
from unittest.mock import ANY
import gzip
import json

from core import actions, run
from core.hub import HubError
from core.model import Action, Mirror, Live
from core.spotify_client import SpotifyAuthError

import pytest


@pytest.fixture(autouse=True)
def archive_read(monkeypatch):
    # monkeypatch, like the tests that replace it again: with mocker the undo order left the
    # fake in place for every later test file.
    monkeypatch.setattr("core.archive.get", lambda *args, **kwargs: None)


class DeadSpotify:
    def me(self):
        raise SpotifyAuthError("invalid_grant: revoked")


def test_incomplete_liked_http_page_stops_before_any_mutation(settings, mocker):
    import httpx

    from core.spotify_client import SpotifyClient

    def handler(req):
        assert req.method == "GET" or req.url.path == "/api/token"
        if req.url.path == "/api/token":
            return httpx.Response(200, json={"access_token": "dummy"})
        if req.url.path == "/v1/me":
            return httpx.Response(200, json={"id": "me"})
        if req.url.path == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [], "next": None, "total": 0})
        assert req.url.path == "/v1/me/tracks"
        # A terminal page that omits the saved recording is not an unlike.
        return httpx.Response(200, json={"items": [], "next": None, "total": 1})

    mocker.patch("core.run.metadata.require_observed_contract")
    mocker.patch("core.run.mirror.load_mirror", return_value=Mirror({}, {}, {}, [], set()))
    put = mocker.patch("core.run.archive.put")
    apply = mocker.patch("core.run.actions.apply")
    file = mocker.patch("core.run.flags.file")
    client = SpotifyClient(settings, httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValueError, match="Spotify pagination"):
        run.reconcile(settings, dry_run=False, spotify=client, hub=object())
    saved = [call.args[1] for call in put.call_args_list]
    assert all(k.startswith(("music-sync/spotify-cache/", "music-sync/reading/")) for k in saved)
    apply.assert_not_called()
    file.assert_not_called()


@pytest.mark.parametrize(
    ("dry_run", "writes", "should_file"),
    [(False, True, True), (True, True, False), (False, False, False)],
)
def test_invalid_grant_respects_flag_delivery_mode(settings, mocker, dry_run, writes, should_file):
    mocker.patch("core.run.metadata.require_observed_contract")
    filed = mocker.patch("core.run.flags.file", return_value="task")
    log = run.reconcile(
        settings,
        dry_run=dry_run,
        writes=writes,
        now=datetime(2026, 9, 8, tzinfo=timezone.utc),
        spotify=DeadSpotify(),
        hub=object(),
    )
    assert log.errors and "invalid_grant" in log.errors[0]
    if should_file:
        filed.assert_called_once_with(settings, ANY, [], log.errors, "2026-09-08", False)
    else:
        filed.assert_not_called()


class LiveSpotify:
    def me(self):
        return {"id": "me"}


class FailingHub:
    def catalog(self):
        from tests.test_metadata_contract import catalog

        return catalog()

    def push(self, table, rows):
        raise HubError("boom")


def test_hub_error_is_filed_with_a_full_runlog(settings, mocker):
    mocker.patch("core.run.mirror.load_mirror", return_value=Mirror({}, {}, {}, [], set()))
    mocker.patch("core.run.mirror.pull_live", return_value=Live({}, {}, {}))
    mocker.patch("core.run.archive.put")
    mocker.patch(
        "core.run.reconcile_mod.plan",
        return_value=[
            Action("flag", text="something odd"),
            Action("upsert_song", row={"id": "A", "liked": 1}),
        ],
    )
    filed = mocker.patch("core.run.flags.file", return_value="page")

    log = run.reconcile(
        settings,
        dry_run=False,
        now=datetime(2026, 9, 8, tzinfo=timezone.utc),
        spotify=LiveSpotify(),
        hub=FailingHub(),
    )

    assert log.flags == ["something odd"]
    assert log.errors and "boom" in log.errors[0]
    assert filed.call_args.args[2] == ["something odd"]
    assert any("boom" in e for e in filed.call_args.args[3])


def test_writes_false_is_passed_through_to_apply(settings, mocker):
    mocker.patch("core.run.mirror.load_mirror", return_value=Mirror({}, {}, {}, [], set()))
    mocker.patch("core.run.mirror.pull_live", return_value=Live({}, {}, {}))
    mocker.patch("core.run.archive.put")
    mocker.patch("core.run.reconcile_mod.plan", return_value=[])
    mocker.patch("core.run.flags.file")
    spy = mocker.patch("core.run.actions.apply", wraps=actions.apply)

    run.reconcile(
        settings,
        dry_run=False,
        now=datetime(2026, 9, 8, tzinfo=timezone.utc),
        spotify=LiveSpotify(),
        hub=FailingHub(),
        writes=False,
    )

    assert spy.call_args.kwargs["writes"] is False


@pytest.mark.parametrize("writes", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_real_ingestion_keeps_metadata_archive_and_provenance_without_enrichment(
    settings, mocker, writes, dry_run
):
    from tests.test_release_regressions import Store, Spotify, A, raw

    hub, sp = Store(member=False), Spotify(items=[])
    hub.tables["songs"].clear()
    tr = raw()["item"]
    tr.update(
        album={"name": "Release", "release_date": "2019"},
        duration_ms=123456,
        linked_from={"id": "original"},
    )
    sp.liked = [{"added_at": "2020-01-01T00:00:00Z", "track": tr}]
    # Unexpected enrichment fails immediately; the real planner, normalizer and applicator run.
    mocker.patch.object(sp, "search_track", side_effect=AssertionError("unexpected enrichment"))
    before = deepcopy((hub.tables, sp.liked))
    saved = {}

    def put(settings, key, data):
        if key.startswith("raw/"):
            assert hub.tables == before[0] and sp.calls == []
        saved[key] = json.loads(gzip.decompress(data))

    mocker.patch("core.archive.put", side_effect=put)
    key = mocker.patch("core.archive.key_for", return_value="raw/spotify-pull/dummy.json.gz")
    mocker.patch("core.run.flags.file")
    out = run.reconcile(
        settings,
        spotify=sp,
        hub=hub,
        now=datetime(2026, 9, 12, 12, tzinfo=timezone.utc),
        writes=writes,
        dry_run=dry_run,
    )
    assert not out.errors
    row = next(a["row"] for a in out.planned if a["kind"] == "upsert_song")
    assert row["title"] == "Song" and row["album_year"] == 2019 and row["duration_ms"] == 123456
    assert row["spotify_ids"] == ["a", "original"]
    direct = [
        a["row"] for a in out.planned if a["kind"] == "edge" and a["row"]["rel"] == "evidence_of"
    ]
    assert direct and all(r["from_ref"] == "raw/spotify-pull/dummy.json.gz" for r in direct)
    assert all(r["detail"]["observed_at"] == "2026-09-12T12:00:00.000Z" for r in direct)
    assert key.call_count == 1
    if dry_run:
        assert not saved and not out.applied and not sp.calls
        assert (hub.tables, sp.liked) == before
    else:
        assert hub.tables["songs"][A]["album"] == "Release"
        assert saved["raw/spotify-pull/dummy.json.gz"]["liked"] == before[1]


@pytest.mark.parametrize("writes", [False, True])
def test_metadata_retry_keeps_original_archive_reference_and_observation_time(
    settings, mocker, writes
):
    from tests.test_release_regressions import Store, Spotify

    hub, sp = Store(member=False), Spotify(items=[])
    hub.tables["songs"].clear()
    hub.fail = "songs"
    objects, checkpoints = {}, []

    def put(settings, key, data):
        objects[key] = bytes(data)
        if key == run.archive.PENDING_KEY:
            checkpoints.append(json.loads(gzip.decompress(data)))

    mocker.patch("core.archive.put", side_effect=put)
    mocker.patch("core.archive.get", side_effect=lambda s, k: objects.get(k))
    mocker.patch("core.run.flags.file")
    first = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
    second = datetime(2026, 9, 12, 13, tzinfo=timezone.utc)
    out = run.reconcile(settings, spotify=sp, hub=hub, now=first, writes=writes)
    assert out.errors
    pending_bytes = objects[run.archive.PENDING_KEY]
    pending = json.loads(gzip.decompress(pending_bytes))
    direct = [
        r
        for op in pending["operations"]
        if op.get("table") == "provenance"
        for r in op["rows"]
        if r["rel"] == "evidence_of"
    ]
    assert direct and all(r["from_ref"] in objects for r in direct)
    assert all(r["detail"]["observed_at"] == "2026-09-12T12:00:00.000Z" for r in direct)
    save = run.archive.put

    def fail_raw(settings, key, data):
        if key.startswith("raw/"):
            raise RuntimeError("archive offline")
        save(settings, key, data)

    mocker.patch("core.archive.put", side_effect=fail_raw)
    if writes:
        for read in ("me", "get_playlists"):
            mocker.patch.object(sp, read, side_effect=AssertionError("Spotify read"))
    # Only hub operations remain, so no resume reads or writes Spotify again.
    assert not run.reconcile(settings, spotify=sp, hub=hub, now=second, writes=writes).errors
    assert all(hub.tables["provenance"][r["id"]] == r for r in direct)
    assert json.loads(gzip.decompress(objects[run.archive.PENDING_KEY])) is None


@pytest.mark.parametrize("writes", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_pending_replay_blocks_reconcile_before_spotify_setup(
    settings, monkeypatch, writes, dry_run
):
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

    def forbidden(*args, **kwargs):
        pytest.fail("pending replay reached Spotify, hub or archive write")

    monkeypatch.setattr(run.archive, "get", lambda *args: pending)
    monkeypatch.setattr(run.archive, "put", forbidden)
    monkeypatch.setattr(run, "connect", forbidden)
    monkeypatch.setattr(run, "Hub", forbidden)
    monkeypatch.setattr(run.flags, "file", forbidden)
    out = run.reconcile(settings, dry_run=dry_run, writes=writes)
    assert out.errors and "metadata" in out.errors[0].lower()
    assert not out.applied and not out.planned


def test_flag_delivery_failure_after_the_run_is_reported_not_raised(settings, mocker):
    """The run's work is done; a flag destination failure must not read as 'nothing applied'."""
    mocker.patch("core.run.mirror.load_mirror", return_value=Mirror({}, {}, {}, [], set()))
    mocker.patch("core.run.mirror.pull_live", return_value=Live({}, {}, {}))
    mocker.patch("core.run.archive.put")
    mocker.patch("core.run.reconcile_mod.plan", return_value=[Action("flag", text="odd")])
    mocker.patch("core.run.flags.file", side_effect=ValueError("flag destination moved"))
    reviews = mocker.patch("core.soma_flags.deliver_reviews")

    log = run.reconcile(
        settings,
        dry_run=False,
        now=datetime(2026, 9, 8, tzinfo=timezone.utc),
        spotify=LiveSpotify(),
        hub=FailingHub(),
    )

    assert log.flags == ["odd"]
    assert log.errors == ["flag delivery failed after the run finished: ValueError"]
    reviews.assert_not_called()


def test_the_scheduled_run_reuses_unchanged_smart_playlists(settings, mocker):
    mocker.patch("core.run.mirror.load_mirror", return_value=Mirror({}, {}, {}, [], set()))
    pulled = mocker.patch("core.run.mirror.pull_live", return_value=Live({}, {}, {}))
    mocker.patch("core.run.archive.put")
    mocker.patch("core.run.reconcile_mod.plan", return_value=[])
    mocker.patch("core.run.flags.file")
    run.reconcile(
        settings,
        dry_run=False,
        now=datetime(2026, 9, 8, tzinfo=timezone.utc),
        spotify=LiveSpotify(),
        hub=FailingHub(),
    )
    kwargs = dict(pulled.call_args.kwargs)
    assert kwargs.pop("cache") == {"items": {}} and callable(kwargs.pop("audit_due"))
    assert kwargs == {
        "full": True,
        "smart_orders": {},
        "availability_audit": True,
        "previous_holds": [],
        "previous_likes": [],
    }


@pytest.mark.parametrize("dry_run", [False, True])
def test_likes_are_marked_as_being_read_only_during_the_read(settings, mocker, dry_run):
    from core import lane

    now, objects, marked = datetime(2026, 9, 8, tzinfo=timezone.utc), {}, []
    mocker.patch("core.archive.put", side_effect=lambda s, k, data: objects.update({k: data}))
    mocker.patch("core.archive.get", side_effect=lambda s, k: objects.get(k))
    mocker.patch("core.archive.delete", side_effect=lambda s, k: objects.pop(k, None))
    mocker.patch("core.run.mirror.load_mirror", return_value=Mirror({}, {}, {}, [], set()))

    def pull(*a, **kw):
        marked.append(lane.being_read(settings, now))
        raise ValueError("read failed")

    mocker.patch("core.run.mirror.pull_live", side_effect=pull)
    with pytest.raises(ValueError, match="read failed"):
        run.reconcile(settings, dry_run=dry_run, now=now, spotify=LiveSpotify(), hub=FailingHub())
    assert marked == [not dry_run] and not lane.being_read(settings, now)


@pytest.mark.parametrize("mode", ["snapshot_changed", "interrupted", "success"])
def test_playback_preference_from_workspace_to_spotify_and_recovery(settings, mocker, mode):
    from core import archive, workspaces
    from tests.test_reconcile import T, item, live_pl, pl, song

    source, preferred, unrelated = "USZZZ1012345", "USZZZ1012346", "USZZZ1012347"
    original, album, extra = item(source), item(preferred), item(unrelated)
    year, year_rule = (2006, {"gte": 2000}) if mode == "interrupted" else (1971, {"lt": 2000})
    original.duration_ms, album.duration_ms = 269000, 266880
    playlists = {
        "TARGET": pl("TARGET", "Target", "smart", {"v": 1, "first_year": year_rule}),
        "SHAZAM": pl("SHAZAM", "Capture History", "curated"),
    }
    captures = {(source, "shazam")}
    catalog = Mirror(
        {source: song(source, year=year), preferred: song(preferred, year=year)},
        playlists,
        {},
        [],
        captures,
    )
    storage = {}
    hub = mocker.Mock()
    mocker.patch("core.archive.get", side_effect=lambda settings, key: storage.get(key))
    mocker.patch(
        "core.archive.put", side_effect=lambda settings, key, value: storage.__setitem__(key, value)
    )
    for target in (
        "core.run.metadata.require_observed_contract",
        "core.run.mirror.load_cache",
        "core.run.mirror.save_cache",
        "core.run.flags.file",
    ):
        mocker.patch(target)
    mocker.patch("core.run.mirror.load_mirror", return_value=catalog)
    workspaces.save(
        settings,
        "default",
        playback_preferences=[
            {
                "playlist_id": "TARGET",
                "recognized_isrc": source,
                "preferred_isrc": preferred,
                "preferred_track_id": album.track_id,
            }
        ],
    )

    class Spotify:
        def __init__(self):
            self.items = [original] if mode == "interrupted" else [original, album]
            self.snapshot = "snap2"
            self.interrupt = mode == "interrupted"
            self.removals = []
            self.additions = []

        def me(self):
            return {"id": "owner"}

        def get_playlist(self, pid):
            assert pid == "TARGET"
            return {"snapshot_id": self.snapshot}

        def get_playlist_items(self, pid, market):
            assert (pid, market) == ("TARGET", "US")
            return [{"track": {"uri": entry.uri}} for entry in self.items]

        def set_description(self, pid, text):
            assert pid == "TARGET"

        def remove_items(self, pid, uris):
            assert pid == "TARGET"
            self.removals.extend(uris)
            self.items = [entry for entry in self.items if entry.uri not in uris]
            return "after-removal"

        def add_items(self, pid, uris, position=None):
            assert pid == "TARGET"
            self.additions.extend(uris)
            for uri in uris:
                idx = len(self.items) if position is None else position
                self.items.insert(idx, {album.uri: album, original.uri: original}[uri])
            if self.interrupt:
                self.interrupt = False
                raise RuntimeError("Spotify accepted the add but acknowledgement was lost")
            return "after-add"

    spotify = Spotify()

    def pull(*args, **kwargs):
        return Live(
            {
                "TARGET": live_pl("TARGET", "Target", list(spotify.items)),
                "SHAZAM": live_pl("SHAZAM", "Capture History", [original]),
            },
            {source: original, preferred: album},
            {"items": {"TARGET": [], "SHAZAM": []}},
        )

    pulls = mocker.patch("core.run.mirror.pull_live", side_effect=pull)
    pending_key = archive.pending_key(settings)
    now = datetime.fromisoformat(T)

    def reconcile():
        return run.reconcile(
            workspaces.settings_for(settings, "default"),
            spotify=spotify,
            hub=hub,
            http=object(),
            now=now,
        )

    if mode == "snapshot_changed":
        spotify.snapshot = "other"
        result = reconcile()
        assert any(
            "playlist changed before applying playback preference" in msg for msg in result.errors
        )
        assert spotify.items == [original, album] and not spotify.removals
        assert pending_key not in storage
        hub.push.assert_not_called()
        return

    result = reconcile()
    if mode == "interrupted":
        assert result.errors and storage[pending_key]
        assert spotify.items == [album]
        assert spotify.additions == [album.uri]
        spotify.items.append(extra)
        resumed = reconcile()
        assert any("unexpected membership changes" in msg for msg in resumed.errors)
        assert spotify.items == [album, extra] and storage[pending_key]
        spotify.items.remove(extra)
        result = reconcile()
        assert spotify.additions == [album.uri]
    assert not result.errors, result.errors
    assert json.loads(gzip.decompress(storage[pending_key])) is None
    assert spotify.items == [album] and original.uri in spotify.removals
    assert not reconcile().errors
    assert spotify.items == [album]
    assert pulls.call_args.kwargs["smart_orders"] == {}
    assert catalog.captures == captures
    assert all(catalog.songs[isrc].liked for isrc in (source, preferred))


def test_songs_naming_a_capture_requeue_it_and_a_failure_never_stops_the_sync(settings, mocker):
    from core.model import Song

    def song(capture):
        return Song(
            "I", 0, None, "2026-01-01", title="T", artists=["A", "B"], resolves_capture=capture
        )

    m = Mirror({"USAAA2600002": song("cap-1"), "USAAA2600003": song(None)}, {}, {}, [], set())
    requeue = mocker.patch("core.run.capture_clients.requeue_picked", return_value=1)
    run.requeue_picked(settings, m)
    requeue.assert_called_once_with(
        settings, {"cap-1": "USAAA2600002"}, {"cap-1": {"title": "T", "artist": "A, B"}}
    )
    requeue.side_effect = RuntimeError("storage down")
    run.requeue_picked(settings, m)
