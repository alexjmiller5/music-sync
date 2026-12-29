"""User flows at the service boundaries; all state and transports are dummy fixtures."""

import copy
import gzip
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from core import actions, archive, capture, run
from core.hub import Hub, HubError
from tests.hubsim import HubReads

NOW = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
T = "2026-09-07T00:00:00.000Z"
A, B = "USAAA2600001", "USAAA2600002"


def raw(isrc=A, tid="a", added=T, playable=True):
    return {
        "added_at": added,
        "item": {
            "id": tid,
            "uri": f"spotify:track:{tid}",
            "name": "Song",
            "artists": [{"name": "Artist"}],
            "is_playable": playable,
            "external_ids": {"isrc": isrc},
        },
    }


class Store(HubReads):
    def catalog(self):
        from tests.test_metadata_contract import catalog

        return catalog()

    def __init__(self, kind="curated", liked=1, member=True):
        self.tables = {
            "songs": {
                A: {
                    "id": A,
                    "liked": liked,
                    "liked_at": T if liked else None,
                    "first_seen": T,
                    "spotify_ids": ["a"],
                    "spotify_playable": 1,
                }
            },
            "playlists": {
                "P": {
                    "id": "P",
                    "name": "Playlist",
                    "kind": kind,
                    "pinned": 1,
                    "snapshot_id": "old",
                }
            },
            "playlist_songs": {},
            "provenance": {},
        }
        if member:
            self.tables["playlist_songs"][f"P:{A}"] = {
                "id": f"P:{A}",
                "playlist_id": "P",
                "song_id": A,
                "spotify_track_id": "a",
                "added_at": T,
                "deleted_at": None,
            }
        self.fail = None

    def pull(self, table, columns, since="", where=None):
        rows = list(self.tables[table].values())
        rows = [r for r in rows if all(r.get(k) == v for k, v in (where or {}).items())]
        return [{c: copy.deepcopy(r.get(c)) for c in columns} for r in rows]

    def insert_rows(self, table, rows):
        inserted, existing = [], []
        for row in rows:
            if row["id"] in self.tables[table]:
                existing.append(row["id"])
            else:
                self.tables[table][row["id"]] = copy.deepcopy(row)
                inserted.append(row["id"])
        return {"inserted": inserted, "existing": existing, "rejected": []}

    def push(self, table, rows):
        if self.fail == table:
            self.fail = None
            raise HubError("injected hub failure")
        for row in rows:
            self.tables[table].setdefault(row["id"], {}).update(copy.deepcopy(row))
        return {"upserted": len(rows), "rejected": []}


class Spotify:
    def __init__(self, items=None, liked=True):
        self.items = copy.deepcopy([raw()] if items is None else items)
        self.liked = [raw()] if liked else []
        self.calls = []
        self.fail = None
        self.partial_add = False
        self.snapshot = 0

    def get_track(self, tid, market):
        return next(
            (r["item"] for r in [*self.items, *self.liked] if r["item"]["id"] == tid),
            raw(tid=tid)["item"],
        )

    def search_isrc(self, *args):
        return []

    def find_tracks(self, *args):
        return []

    def me(self):
        return {"id": "owner"}

    def get_playlists(self):
        return [
            {
                "id": "P",
                "name": "Playlist",
                "owner": {"id": "owner"},
                "snapshot_id": str(self.snapshot),
            }
        ]

    def get_playlist_items(self, pid, market):
        return copy.deepcopy(self.items)

    def get_liked(self, market):
        return copy.deepcopy(self.liked)

    def get_liked_page(self, market, offset):
        rows = self.get_liked(market)
        return {"total": len(rows), "items": rows[offset : offset + 50], "offset": offset}

    def search_track(self, *args):
        return [raw()["item"]]

    def _call(self, kind, uris):
        self.calls.append((kind, list(uris)))
        if self.fail == kind:
            self.fail = None
            raise RuntimeError("injected Spotify failure")

    def like(self, uris):
        self._call("like", uris)
        self.liked = [raw()]

    def add_items(self, pid, uris, position=None):
        self._call("add", uris)
        for uri in uris:
            source = next((row for row in self.liked if row["item"]["uri"] == uri), None)
            isrc = source["item"]["external_ids"]["isrc"] if source else A
            at = len(self.items) if position is None else position
            self.items.insert(at, raw(isrc, tid=uri.split(":")[-1]))
            self.snapshot += 1
            if self.partial_add:
                self.partial_add = False
                raise RuntimeError("failed after first client chunk")

    def remove_items(self, pid, uris):
        self._call("remove", uris)
        self.items = [r for r in self.items if r["item"]["uri"] not in uris]
        self.snapshot += 1

    def set_description(self, pid, text):
        self._call("describe", [])

    def unfollow_playlist(self, pid):
        self._call("unfollow", [])
        self.items = []


@pytest.fixture
def archive_store(mocker):
    objects = {}

    def put(settings, key, data, **kwargs):
        objects[key] = bytes(data)

    def update(settings, key, change):
        data = change(objects.get(key))
        if data is not None:
            objects[key] = bytes(data)
        return objects.get(key)

    mocker.patch("core.archive.put", side_effect=put)
    mocker.patch("core.archive.update", side_effect=update)
    mocker.patch("core.archive.get", side_effect=lambda s, k, **kw: objects.get(k), create=True)
    mocker.patch("core.archive.delete", side_effect=lambda s, k, **kw: objects.pop(k, None))
    mocker.patch(
        "core.archive.keys",
        side_effect=lambda s, prefix, **kw: sorted(k for k in objects if k.startswith(prefix)),
    )
    mocker.patch("core.run.flags.file")
    return objects


def shown_rows(settings):
    """The rows of ruled playlists, which a sync keeps in the bucket (core/shown.py)."""
    from core import shown

    return (shown.Routed(None, settings)._state() or {"rows": {}})["rows"]


def member_of(settings, hub, row_id):
    """A membership wherever it is kept, in the columns both places share."""
    from core import shown

    row = shown_rows(settings).get(row_id) or hub.tables["playlist_songs"][row_id]
    return {key: row[key] for key in shown.COLUMNS}


def execute(settings, sp, hub, **kw):
    return run.reconcile(settings, spotify=sp, hub=hub, now=NOW, **kw)


def test_mixed_hub_patches_preserve_identity_and_explicit_null():
    store = {
        f"P:{A}": {
            "id": f"P:{A}",
            "playlist_id": "P",
            "song_id": A,
            "spotify_track_id": "a",
            "added_at": T,
            "deleted_at": None,
        }
    }
    bodies = []

    def handler(req):
        if req.url.path == "/v1/catalog":
            return httpx.Response(200, json=store.catalog())
        body = json.loads(req.content)
        bodies.append(body)
        # The live worker rejects missing/null updated_at before catalog validation.
        rejected = [
            {"id": row["id"], "col": "updated_at", "rule": "required"}
            for row in body["rows"]
            if row.get("updated_at") is None
        ]
        if rejected:
            return httpx.Response(200, json={"upserted": 0, "rejected": rejected})
        for row in body["rows"]:
            # Model the hub's partial-column update contract.
            store.setdefault(row["id"], {}).update({c: row.get(c) for c in body["columns"]})
        return httpx.Response(200, json={"upserted": len(body["rows"]), "rejected": []})

    hub = Hub("https://hub.test", "dummy", httpx.Client(transport=httpx.MockTransport(handler)))
    hub.push(
        "playlist_songs",
        [
            {"id": f"P:{A}", "deleted_at": T},
            {
                "id": f"P:{B}",
                "playlist_id": "P",
                "song_id": B,
                "spotify_track_id": "b",
                "added_at": T,
                "deleted_at": None,
            },
        ],
    )
    assert store[f"P:{A}"]["song_id"] == A
    assert store[f"P:{A}"]["added_at"] == T
    assert store[f"P:{B}"]["deleted_at"] is None
    assert len(bodies) == 2


@pytest.mark.parametrize("kind", ["curated", "inbox"])
def test_import_observes_without_inventing_likes_or_fifo(settings, archive_store, kind):
    hub = Store(kind=kind, liked=0, member=False)
    sp = Spotify([raw(), raw(B, "b")], liked=False)
    settings.inbox_cap = 1
    for _ in range(2):
        out = execute(settings, sp, hub, writes=False)
        assert not out.errors
        assert hub.tables["songs"][A]["liked"] == 0
        assert all(not r.get("deleted_at") for r in hub.tables["playlist_songs"].values())
        assert len(hub.tables["playlist_songs"]) == 2
        assert sp.calls == []


@pytest.mark.parametrize("gesture", ["remove", "add"])
def test_failed_mutation_preserves_baseline_and_recovers_next_run(settings, archive_store, gesture):
    hub, sp = Store(kind="smart"), Spotify()
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    if gesture == "remove":
        sp.liked = []
    else:
        sp.items = []
    sp.fail = gesture
    baseline = copy.deepcopy(hub.tables)
    kept = member_of(settings, hub, f"P:{A}")
    out = execute(settings, sp, hub)
    assert out.errors and member_of(settings, hub, f"P:{A}") == kept
    assert all(hub.tables[t] == baseline[t] for t in ("songs", "playlists", "provenance"))
    assert not execute(settings, sp, hub).errors
    assert len(sp.items) == (0 if gesture == "remove" else 1)
    assert not execute(settings, sp, hub).errors
    assert len(sp.items) == (0 if gesture == "remove" else 1)


@pytest.mark.parametrize("liked,count", [(False, 2), (True, 3)])
def test_curated_duplicates_are_preserved_for_review(settings, archive_store, liked, count):
    sp, hub = Spotify([raw()] * count, liked=liked), Store()
    assert not execute(settings, sp, hub).errors
    assert len(sp.items) == count
    assert not execute(settings, sp, hub).errors
    assert len(sp.items) == count


def test_new_owned_playlist_requires_initial_classification(settings, archive_store):
    hub, sp = Store(liked=0, member=False), Spotify(liked=False)
    hub.tables["playlists"].clear()
    assert not execute(settings, sp, hub).errors
    assert not sp.liked
    assert not execute(settings, sp, hub).errors
    assert not sp.calls


def test_dry_run_exposes_reviewable_removal(settings, archive_store):
    sp, hub = Spotify(liked=False), Store(kind="smart")
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    out = execute(settings, sp, hub, dry_run=True)
    assert sp.calls == [] and archive_store == {}
    details = getattr(out, "planned", [])
    removal = next((a for a in details if a["kind"] == "remove_item"), None)
    assert removal and removal["playlist_id"] == "P" and removal["isrc"] == A
    assert removal["playlist_name"] == "Playlist" and removal["title"] == "Song"
    assert removal["reason"] == "removed by rule"
    assert out.applied == {}
    assert A in out.summary() and "Playlist" in out.summary()


def test_capture_archives_before_add_and_failure_prevents_writes(settings, archive_store, mocker):
    sp, hub = Spotify(items=[], liked=False), Store(kind="inbox", member=False)

    def fail(*args):
        assert sp.calls == []
        raise RuntimeError("archive offline")

    mocker.patch("core.archive.put", side_effect=fail)
    with pytest.raises(RuntimeError, match="archive offline"):
        capture.capture({"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW)
    assert sp.calls == []


def test_capture_provenance_retry_uses_live_presence(settings, archive_store):
    sp, hub = Spotify(items=[], liked=False), Store(kind="inbox", member=False)
    hub.fail = "provenance"
    payload = {"title": "Song", "artist": "Artist", "apple_music_id": "dummy"}
    with pytest.raises(HubError):
        capture.capture(payload, sp, hub, settings, NOW)
    out = capture.capture(payload, sp, hub, settings, NOW)
    assert out["ok"] and len(sp.items) == 1
    assert hub.tables["provenance"][f"shazam:dummy:{A}"]["from_kind"] == "shazam"
    backups = [gzip.decompress(v) for k, v in archive_store.items() if "capture" in k]
    assert backups


def test_activation_manifest_roundtrip_default_off():
    from scripts import provision, sync_secrets

    manifest = Path(".env.tpl").read_text()
    ref = "op://Music Sync/Music Sync ENV/RECONCILE_ENABLED"
    assert f"RECONCILE_ENABLED={ref}" in manifest
    assert "RECONCILE_ENABLED" in provision.FIELDS
    for value in ["0", "1"]:
        assert sync_secrets.parse_dotenv(manifest.replace(ref, value))["RECONCILE_ENABLED"] == value


def test_empty_manual_request_cannot_mutate_disabled(monkeypatch):
    import app

    monkeypatch.delenv("RECONCILE_ENABLED", raising=False)
    called = []
    monkeypatch.setattr(app, "_run", lambda **kw: called.append(kw))
    # Route remote dispatch locally, without contacting Modal.
    if hasattr(app, "worker"):
        monkeypatch.setattr(app.worker, "remote", app.worker.get_raw_f())
    assert app.reconcile.get_raw_f()({}) == {"skipped": True}
    assert called == []


def test_partial_client_add_and_hub_failure_recover_without_duplicate(
    settings, archive_store, mocker
):
    hub, sp = Store(kind="smart"), Spotify(items=[])
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    hub.tables["songs"][B] = {**hub.tables["songs"][A], "id": B, "spotify_ids": ["b"]}
    sp.liked.append(raw(B, "b"))
    sp.partial_add = True
    assert execute(settings, sp, hub).errors
    assert len(sp.items) == 1
    push = mocker.patch("core.shown.Routed.push", side_effect=HubError("injected"))
    assert execute(settings, sp, hub).errors
    assert len(sp.items) == 2
    mocker.stop(push)
    assert not execute(settings, sp, hub).errors
    assert sorted(r["item"]["id"] for r in sp.items) == ["a", "b"]
    assert len(shown_rows(settings)) == 2


def test_checkpoint_failure_after_remove_leaves_durable_repair(settings, archive_store, mocker):
    from core import archive

    hub, sp = Store(kind="smart"), Spotify([raw()], liked=False)
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    original = archive.put
    failed = False

    def put(settings, key, data):
        nonlocal failed
        if key == archive.PENDING_KEY and not sp.items and not failed:
            failed = True
            raise RuntimeError("checkpoint outage after destructive remove")
        return original(settings, key, data)

    mocker.patch("core.archive.put", side_effect=put)
    assert execute(settings, sp, hub).errors
    assert sp.items == []
    assert not execute(settings, sp, hub).errors
    assert sp.items == []


def test_pending_archive_failure_prevents_first_mutation(settings, archive_store, mocker):
    from core import archive

    hub, sp = Store(), Spotify(liked=False)
    original = archive.put

    def put(settings, key, data):
        if key == archive.PENDING_KEY:
            raise RuntimeError("pending storage outage")
        return original(settings, key, data)

    mocker.patch("core.archive.put", side_effect=put)
    assert execute(settings, sp, hub).errors
    assert sp.calls == []


def test_incomplete_repair_blocks_capture_and_observation(settings, archive_store):
    hub, sp = Store(kind="smart"), Spotify(items=[])
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    sp.fail = "add"
    assert execute(settings, sp, hub).errors
    hub.tables["playlists"]["P"]["kind"] = "inbox"
    before = copy.deepcopy(hub.tables), copy.deepcopy(sp.calls)
    assert execute(settings, sp, hub, writes=False).errors
    out = capture.capture({"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW)
    assert not out["ok"] and "recovery" in out["message"]
    assert before == (hub.tables, sp.calls)


@pytest.mark.parametrize("expired", [False, True])
def test_duplicate_smart_exclusion_and_expiry_never_readd(settings, archive_store, expired):
    hub, sp = Store(kind="smart"), Spotify([raw(), raw(), raw()])
    p = hub.tables["playlists"]["P"]
    p["rule"] = {"v": 1, "first_year": {"lt": 1900}}
    if expired:
        p.update(pinned=0, expires_at=T)
    assert not execute(settings, sp, hub).errors
    assert len(sp.items) == (0 if expired else 3)
    assert not any(kind == "add" for kind, _ in sp.calls)


def test_capture_raw_archive_precedes_add_and_trim(settings, archive_store, mocker):
    from core import archive

    sp, hub = Spotify([raw(B, "b")], liked=False), Store(kind="inbox", member=False)
    hub.tables["playlist_songs"][f"P:{B}"] = {
        "id": f"P:{B}",
        "playlist_id": "P",
        "song_id": B,
        "spotify_track_id": "b",
        "added_at": T,
        "deleted_at": None,
    }
    settings.inbox_cap = 1
    before = copy.deepcopy(sp.items)
    original = archive.put

    def put(settings, key, data):
        if key.startswith(
            (
                "music-sync/mirror-cache/",
                "music-sync/live-edits/",
                "music-sync/sort-queue/",
                "music-sync/version-queue/",
            )
        ):
            return original(settings, key, data)
        assert sp.calls == []
        saved = json.loads(gzip.decompress(data))
        if "event" in saved:
            assert saved["event"]["recognized_at"] is None
            assert saved["event"]["observation_ref"] in archive_store
        else:
            assert saved["items"] == before
        return original(settings, key, data)

    mocker.patch("core.archive.put", side_effect=put)
    assert capture.capture({"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW)["ok"]
    assert [c[0] for c in sp.calls] == ["add", "remove"]
    assert sp.items[0]["item"]["id"] == "a"
    assert any(key.startswith("raw/spotify-capture/") for key in archive_store)


@pytest.mark.parametrize("path", ["reconcile", "capture"])
@pytest.mark.parametrize("second_isrc", [A, B])
def test_duplicate_inbox_occurrences_hold_fifo_and_preserve_existing_membership(
    settings, archive_store, path, second_isrc
):
    hub = Store(kind="inbox")
    sp = Spotify([raw(A, "a"), raw(second_isrc, "a"), raw(B, "b")], liked=False)
    settings.inbox_cap = 1
    member = hub.tables["playlist_songs"][f"P:{A}"]
    member["spotify_track_id"] = "previous-evidence"
    member["added_at"] = "2020-01-01T00:00:00.000Z"
    before = member_of(settings, hub, f"P:{A}")
    if second_isrc != A:
        with pytest.raises(ValueError, match="conflicting recording"):
            if path == "reconcile":
                execute(settings, sp, hub)
            else:
                capture.capture({"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW)
        assert sp.calls == [] and member_of(settings, hub, f"P:{A}") == before
        return
    if path == "reconcile":
        out = execute(settings, sp, hub)
        assert any("review" in flag for flag in out.flags)
    else:
        assert capture.capture({"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW)["ok"]
    assert sp.calls == []
    assert member_of(settings, hub, f"P:{A}") == before
    assert len(sp.items) == 3


def test_capture_revalidates_fresh_inbox_before_fifo(settings, archive_store, mocker):
    sp, hub = Spotify(items=[], liked=False), Store(kind="inbox", member=False)
    settings.inbox_cap = 1
    mocker.patch.object(sp, "get_playlist_items", side_effect=[[], [raw(A, "a"), raw(B, "a")]])
    with pytest.raises(ValueError, match="conflicting recording"):
        capture.capture({"title": "Song", "artist": "Artist"}, sp, hub, settings, NOW)
    assert [call[0] for call in sp.calls] == ["add"]


def test_all_entrypoints_share_one_serial_modal_worker(monkeypatch):
    import app
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    assert hasattr(app, "worker"), "all callers need one shared worker"
    # Capture SDK decorator arguments by importing against a local recording App.
    # Runtime dispatch below uses this same declared concurrency contract.
    source = Path("app.py").read_text()
    import ast

    tree = ast.parse(source)
    worker_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "worker"
    )
    keywords = {
        k.arg: ast.literal_eval(k.value)
        for d in worker_node.decorator_list
        if isinstance(d, ast.Call)
        for k in d.keywords
        if k.arg in {"max_containers", "max_inputs"}
    }
    assert keywords == {"max_containers": 1, "max_inputs": 1}
    gate = Lock()
    calls = []

    def remote(operation, body=None):
        with gate:
            calls.append(operation)
            return app.worker.get_raw_f()(operation, body)

    from types import SimpleNamespace

    def spawn(operation, body=None):
        remote(operation, body)
        return SimpleNamespace(object_id="fc-test")

    monkeypatch.setattr(app.worker, "remote", remote)
    monkeypatch.setattr(app.worker, "spawn", spawn)
    from tests.test_app import cron_at

    cron_at(monkeypatch, 10)
    monkeypatch.setattr(app.capture_drain, "spawn", lambda *a: None)
    monkeypatch.setenv("RECONCILE_ENABLED", "1")
    monkeypatch.setattr(app, "_run", lambda *a, **kw: {"reconciled": True})
    monkeypatch.setattr(app, "_workspace_ids", lambda: ["default"])
    monkeypatch.setattr(app, "_capture", lambda body: {"captured": body})
    inputs = [
        (app.reconcile_cron.get_raw_f(), ()),
        (app.reconcile.get_raw_f(), ({},)),
        (app.capture.get_raw_f(), ({"id": 1},)),
        (app.capture.get_raw_f(), ({"id": 2},)),
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda pair: pair[0](*pair[1]), inputs))
    assert calls.count("reconcile") == 2
    assert calls.count("capture") == 2
    assert results == [
        {"call_id": "fc-test"},  # the cron submits the same serialized worker
        {"reconciled": True},
        {"captured": {"id": 1}},
        {"captured": {"id": 2}},
    ]


def test_disabled_worker_allows_explicit_dry_run_and_capture(monkeypatch):
    import app

    assert hasattr(app, "worker")
    monkeypatch.delenv("RECONCILE_ENABLED", raising=False)
    monkeypatch.setattr(app, "_run", lambda **kw: kw)
    monkeypatch.setattr(app, "_capture", lambda body: {"ok": True})
    worker = app.worker.get_raw_f()
    assert worker("reconcile", {"dry_run": True}) == {"dry_run": True}
    assert worker("reconcile", {"dry_run": "false"}) == {"skipped": True}
    assert worker("capture", {}) == {"ok": True}


def test_activation_provision_outputs_zero_without_services(capsys, monkeypatch):
    from scripts import provision

    monkeypatch.setattr("sys.argv", ["provision.py", "--field", "RECONCILE_ENABLED"])
    provision.main()
    assert capsys.readouterr().out == "0\n"


def test_conflicting_new_membership_unheart_preserves_original_membership(settings, archive_store):
    hub, sp = Store(member=False), Spotify(liked=False)
    assert not execute(settings, sp, hub).errors
    row = hub.tables["playlist_songs"][f"P:{A}"]
    assert row.get("song_id") == A and row.get("playlist_id") == "P"
    assert row["added_at"] == T and row["spotify_track_id"] == "a" and row["deleted_at"] is None
    sp.liked = [raw()]
    assert not execute(settings, sp, hub).errors
    assert len(sp.items) == 1


def test_recovery_applies_the_frozen_plan_without_reading_the_library(
    settings, archive_store, mocker
):

    hub, sp = Store(kind="smart"), Spotify(items=[])
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    sp.fail = "add"
    assert execute(settings, sp, hub).errors
    sp.calls.clear()
    backups_before = {k for k in archive_store if k.startswith("raw/")}
    mocker.patch.object(sp, "get_playlists", side_effect=AssertionError("library read"))
    mocker.patch.object(sp, "get_liked", side_effect=AssertionError("library read"))
    assert not execute(settings, sp, hub).errors
    assert {k for k in archive_store if k.startswith("raw/")} == backups_before


def test_real_spotify_client_chunk_failure_replays_only_missing_uris(settings):
    from core.model import Action
    from core.spotify_client import SpotifyClient

    uris = [f"spotify:track:dummy{i}" for i in range(101)]
    present, posts, pending = [], [], []

    def handler(req):
        if req.url.path == "/api/token":
            return httpx.Response(200, json={"access_token": "dummy"})
        if req.method == "GET":
            return httpx.Response(
                200,
                json={
                    "items": [{"item": {"uri": uri}} for uri in present],
                    "next": None,
                    "total": len(present),
                },
            )
        chunk = json.loads(req.content)["uris"]
        posts.append(chunk)
        if len(posts) == 2:
            return httpx.Response(500, json={"error": "second chunk failed"})
        present.extend(chunk)
        return httpx.Response(201, json={"snapshot_id": "dummy"})

    client = SpotifyClient(settings, httpx.Client(transport=httpx.MockTransport(handler)))
    plan = [Action("add_item", playlist_id="P", uri=uri) for uri in uris]

    def checkpoint(remaining):
        pending[:] = copy.deepcopy(remaining)

    out = actions.apply(
        plan, client, Store(), False, checkpoint=checkpoint, market=settings.spotify_market
    )
    assert out.errors and len(present) == 100 and pending
    out = actions.apply(
        plan,
        client,
        Store(),
        False,
        checkpoint=checkpoint,
        pending=copy.deepcopy(pending),
        market=settings.spotify_market,
    )
    assert not out.errors and present == uris and pending == []
    assert [len(p) for p in posts] == [100, 1, 1]


def test_provision_requests_read_and_write_for_recovery(mocker):
    from scripts import provision

    bodies = []

    def handler(req):
        if req.url.path.endswith("permission_groups"):
            return httpx.Response(
                200,
                json={
                    "result": [
                        {"name": "Workers R2 Storage Bucket Item Read", "id": "read"},
                        {"name": "Workers R2 Storage Bucket Item Write", "id": "write"},
                    ]
                },
            )
        if req.url.path == "/accounts":
            return httpx.Response(200, json={"result": [{"id": "account"}]})
        if req.url.path.endswith("/r2/buckets"):
            return httpx.Response(200, json={"result": {"buckets": [{"name": "music-sync-state"}]}})
        if req.method == "GET":
            return httpx.Response(200, json={"result": []})
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"result": {"value": "dummy"}})

    client = httpx.Client(base_url="https://cf.test", transport=httpx.MockTransport(handler))
    mocker.patch.object(provision, "op_read", return_value="dummy")
    mocker.patch.object(provision.httpx, "Client", return_value=client)
    assert provision.mint_r2_token() == "dummy"
    assert bodies[0]["policies"][0]["permission_groups"] == [{"id": "read"}, {"id": "write"}]


def test_failed_observation_import_can_resume_without_enabling_writes(settings, archive_store):
    sp, hub = Spotify(liked=False), Store(liked=0, member=False)
    hub.fail = "playlist_songs"
    assert execute(settings, sp, hub, writes=False).errors
    assert not execute(settings, sp, hub, writes=False).errors
    assert sp.calls == []
    assert hub.tables["songs"][A]["liked"] == 0
    assert hub.tables["playlist_songs"][f"P:{A}"]["song_id"] == A


@pytest.mark.parametrize(
    "liked_at",
    ["2026-09-07T00:00:00Z", "2026-09-07T00:00:00+00:00", "2026-09-06T20:00:00-04:00"],
)
def test_observation_import_meets_hub_datetime_contract_and_recovers(
    settings, archive_store, liked_at
):
    import re

    store, sp = Store(member=False), Spotify()
    store.tables["songs"].clear()
    store.fail = "playlist_songs"
    sp.items = [raw(added="2026-09-07T00:00:00Z")]
    sp.liked = [raw(added=liked_at)]

    def handler(req):
        if req.url.path == "/v1/catalog":
            return httpx.Response(200, json=store.catalog())
        body = json.loads(req.content)
        if req.url.path == "/v1/cursor" or "batch" in body:
            return httpx.Response(200, json=store.read(req.url.path, body))
        table = body["table"]
        if req.url.path.endswith("/insert"):
            return httpx.Response(200, json=store.insert_rows(table, body["rows"]))
        if req.url.path.endswith("/pull"):
            return httpx.Response(
                200, json={"next_cursor": None, "rows": store.pull(table, body["columns"])}
            )
        # Match the worker's required stamp and catalog datetime validation.
        for row in body["rows"]:
            for col in ("updated_at", "first_seen", "liked_at", "added_at"):
                value = row.get(col)
                if (col == "updated_at" or value is not None) and not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", value or ""
                ):
                    return httpx.Response(
                        200,
                        json={
                            "upserted": 0,
                            "rejected": [{"id": row["id"], "col": col, "rule": "type"}],
                        },
                    )
        try:
            return httpx.Response(200, json=store.push(table, body["rows"]))
        except HubError as exc:
            return httpx.Response(500, text=str(exc))

    hub = Hub("https://hub.test", "dummy", httpx.Client(transport=httpx.MockTransport(handler)))
    out = execute(settings, sp, hub, writes=False)
    assert len(out.errors) == 1 and "injected hub failure" in out.errors[0]
    pending = json.loads(gzip.decompress(archive_store[run.archive.PENDING_KEY]))
    # Saved operations retain the original value; normalization is a wire concern.
    assert pending["operations"][0]["rows"][0]["added_at"] == "2026-09-07T00:00:00Z"
    assert not execute(settings, sp, hub, writes=False).errors
    assert json.loads(gzip.decompress(archive_store[run.archive.PENDING_KEY])) is None
    assert sp.calls == []
    assert store.tables["songs"][A]["first_seen"] == "2026-09-08T12:00:00.000Z"
    assert store.tables["songs"][A]["liked_at"] == T
    assert store.tables["playlist_songs"][f"P:{A}"]["added_at"] == T

    before = copy.deepcopy((sp.liked, archive_store))
    preview = execute(settings, sp, hub, dry_run=True)
    assert not preview.errors
    assert not any(a["kind"] == "upsert_song" for a in preview.planned)
    assert (sp.liked, archive_store) == before
    for key, data in archive_store.items():
        if key.startswith("raw/"):
            assert json.loads(gzip.decompress(data))["liked"][0]["added_at"] == liked_at

    # A genuinely later like must still produce a song patch.
    sp.liked = [raw(added="2026-09-07T00:00:01Z")]
    later = execute(settings, sp, hub, dry_run=True)
    assert not later.errors
    patches = [a["row"] for a in later.planned if a["kind"] == "upsert_song"]
    assert patches == [{"id": A, "liked": 1, "liked_at": "2026-09-07T00:00:01.000Z"}]


def test_naive_live_like_fails_before_writes(settings, archive_store):
    sp, hub = Spotify(), Store()
    sp.liked = [raw(added="2026-09-07T00:00:00")]
    with pytest.raises(ValueError, match="timezone"):
        execute(settings, sp, hub, dry_run=True)
    assert sp.calls == [] and archive_store == {}


def test_pending_observation_blocks_activation_preview_until_recovered(
    settings, archive_store, mocker
):
    sp, hub = Spotify(liked=False), Store(kind="smart", liked=0, member=False)
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    hub.fail = "playlist_songs"
    assert execute(settings, sp, hub, writes=False).errors
    pending = archive_store[run.archive.PENDING_KEY]
    assert json.loads(gzip.decompress(pending))["operations"]

    push = mocker.spy(hub, "push")
    put = run.archive.put
    filed = run.flags.file
    put.reset_mock()
    filed.reset_mock()
    before = copy.deepcopy((hub.tables, vars(sp), archive_store))
    for writes in (True, False):
        out = execute(settings, sp, hub, dry_run=True, writes=writes)
        assert out.errors == [
            "Activation preview blocked by pending recovery; "
            "complete recovery, then request a fresh dry run"
        ]
        assert out.dry_run and not out.applied and not out.planned
        assert (hub.tables, vars(sp), archive_store) == before
        assert archive_store[run.archive.PENDING_KEY] == pending
        push.assert_not_called()
        put.assert_not_called()
        filed.assert_not_called()

    assert not execute(settings, sp, hub, writes=False).errors
    assert json.loads(gzip.decompress(archive_store[run.archive.PENDING_KEY])) is None
    assert sp.calls == []
    out = execute(settings, sp, hub, dry_run=True)
    assert not out.errors
    assert any(
        a["kind"] == "remove_item"
        and a["playlist_id"] == "P"
        and a["isrc"] == A
        and a["reason"] == "removed by rule"
        for a in out.planned
    )
    assert sp.calls == [] and not out.applied


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("writes", [False, True])
@pytest.mark.parametrize("failure", ["hub-response", "first-checkpoint"])
def test_retry_timestamp_survives_restart_and_preserves_newer_edit(
    settings, archive_store, mocker, legacy, writes, failure
):
    from core import hub as hub_mod
    from core.model import Action

    class Clock(datetime):
        value = datetime(2026, 9, 9, 12, 0, 0, 123456, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.value

    mocker.patch.object(hub_mod, "datetime", Clock)
    mocker.patch.object(actions, "datetime", Clock, create=True)
    stamp = "2026-09-09T12:00:00.123Z"
    newer = "2026-09-09T12:30:00.000Z"
    plan = [
        Action("like", uri="spotify:track:a"),
        Action("upsert_song", row={"id": A, "liked": 0}),
        Action("upsert_playlist", row={"id": "P", "snapshot_id": "new"}),
        Action("delete_membership", row={"id": f"P:{A}", "deleted_at": T}),
        Action("edge", row={"id": "edge", "detail": {"created_row": 0}}),
    ]
    original_plan = copy.deepcopy(plan)
    mocker.patch.object(run.reconcile_mod, "plan", return_value=plan)
    if legacy:
        archive_store[run.archive.PENDING_KEY] = gzip.compress(
            json.dumps(
                {
                    "planned": [actions.asdict(a) for a in plan],
                    "policy_version": 1,
                    "operations": actions._batches(plan, writes),
                    "writes": writes,
                }
            ).encode()
        )
    store, sp = Store(), Spotify()
    initial_tables = copy.deepcopy(store.tables)
    save = run.archive.put
    checkpoints, received = [], []
    interrupted = False

    def put(settings, key, data):
        nonlocal interrupted
        save(settings, key, data)
        if key == run.archive.PENDING_KEY:
            checkpoints.append(json.loads(gzip.decompress(data)))
            if failure == "first-checkpoint" and not interrupted:
                interrupted = True
                # The object was stored, but the response was lost.
                raise RuntimeError("first checkpoint response lost")

    mocker.patch.object(run.archive, "put", side_effect=put)

    def handler(req):
        if req.url.path == "/v1/catalog":
            return httpx.Response(200, json=store.catalog())
        nonlocal interrupted
        body = json.loads(req.content)
        if req.url.path == "/v1/cursor" or "batch" in body:
            return httpx.Response(200, json=store.read(req.url.path, body))
        table = body["table"]
        if req.url.path.endswith("/insert"):
            return httpx.Response(200, json=store.insert_rows(table, body["rows"]))
        if req.url.path.endswith("/pull"):
            return httpx.Response(
                200, json={"next_cursor": None, "rows": store.pull(table, body["columns"])}
            )
        received.append(body)
        for row in body["rows"]:
            old = store.tables[table].get(row["id"], {})
            # Model strict-newer last-write-wins at the external boundary.
            if row["updated_at"] > old.get("updated_at", ""):
                store.push(table, [row])
        if failure == "hub-response" and not interrupted:
            interrupted = True
            raise httpx.ReadTimeout("hub response lost")
        return httpx.Response(200, json={"upserted": len(body["rows"]), "rejected": []})

    def client():
        return Hub(
            "https://hub.test", "dummy", httpx.Client(transport=httpx.MockTransport(handler))
        )

    out = execute(settings, sp, client(), writes=writes)
    assert out.errors and interrupted
    if failure == "first-checkpoint":
        assert received == [] and sp.calls == [] and store.tables == initial_tables
    initial_intent = checkpoints[0]
    assert all(
        row.get("updated_at") == stamp
        for op in initial_intent["operations"]
        if op["kind"] == "hub"
        for row in op["rows"]
    )
    assert [a["row"] for a in initial_intent["planned"] if a["kind"] != "insert_edge"] == [
        a.row for a in original_plan
    ]
    assert [a.row for a in plan] == [a.row for a in original_plan]
    # Simulate an independent edit while this process is down.
    store.tables["songs"][A].update(liked=1, updated_at=newer)
    Clock.value = datetime(2026, 9, 9, 13, tzinfo=timezone.utc)
    out = execute(settings, sp, client(), writes=writes)
    assert not out.errors
    assert store.tables["songs"][A]["liked"] == 1
    assert store.tables["songs"][A]["updated_at"] == newer
    assert store.tables["playlist_songs"][f"P:{A}"]["deleted_at"] == T
    assert store.tables["playlist_songs"][f"P:{A}"]["updated_at"] == stamp
    assert store.tables["provenance"]["edge"]["detail"] == {"created_row": 0}
    assert all(row["updated_at"] == stamp for body in received for row in body["rows"])
    assert json.loads(gzip.decompress(archive_store[run.archive.PENDING_KEY])) is None
    assert len(sp.calls) == (1 if writes else 0)


def test_failed_legacy_checkpoint_leaves_original_pending_untouched():
    from core.model import Action

    plan = [Action("upsert_song", row={"id": A, "liked": 0})]
    pending = actions._batches(plan, writes=False)
    before = copy.deepcopy(pending)
    store, sp = Store(), Spotify()
    tables = copy.deepcopy(store.tables)

    def fail(remaining):
        assert remaining[0]["rows"][0].get("updated_at") is not None
        raise RuntimeError("storage unavailable")

    out = actions.apply(plan, sp, store, False, checkpoint=fail, pending=pending)
    assert out.errors == ["checkpoint: storage unavailable"]
    assert pending == before and plan[0].row == {"id": A, "liked": 0}
    assert store.tables == tables and sp.calls == []


@pytest.mark.parametrize("flow", ["capture"])
def test_direct_imports_keep_hub_timestamp_fallback(settings, archive_store, flow):
    import re

    store, sp = Store(kind="inbox", member=False), Spotify(items=[], liked=False)
    store.tables["songs"].clear()
    received = []

    def handler(req):
        if req.url.path == "/v1/catalog":
            return httpx.Response(200, json=store.catalog())
        body = json.loads(req.content)
        if req.url.path == "/v1/cursor" or "batch" in body:
            return httpx.Response(200, json=store.read(req.url.path, body))
        table = body["table"]
        if req.url.path.endswith("/insert"):
            return httpx.Response(200, json=store.insert_rows(table, body["rows"]))
        if req.url.path.endswith("/pull"):
            return httpx.Response(
                200, json={"next_cursor": None, "rows": store.pull(table, body["columns"])}
            )
        received.append(body)
        for row in body["rows"]:
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", row["updated_at"])
        return httpx.Response(200, json=store.push(table, body["rows"]))

    hub = Hub("https://hub.test", "dummy", httpx.Client(transport=httpx.MockTransport(handler)))
    if flow == "capture":
        out = capture.capture(
            {"title": "Song", "artist": "Artist"},
            sp,
            hub,
            settings.model_copy(update={"inbox_cap": 0}),
            NOW,
        )
        assert out["ok"] and sp.items == []
        assert store.tables["playlist_songs"][f"P:{A}"]["deleted_at"] is not None
        assert [body["table"] for body in received] == [
            "songs",
            "provenance",
            "playlist_songs",
            "playlist_songs",
            "songs",
        ]


class OrderingSpotify(Spotify):
    """Writes report the new snapshot and descriptions stick, like Spotify; reads count."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.reads, self.description = 0, None

    def get_playlists(self):
        return [{**p, "description": self.description} for p in super().get_playlists()]

    def get_playlist_items(self, pid, market):
        self.reads += 1
        return super().get_playlist_items(pid, market)

    def add_items(self, pid, uris, position=None):
        super().add_items(pid, uris, position)
        self.calls[-1] = ("add", list(uris), position)
        return str(self.snapshot)

    def remove_items(self, pid, uris):
        super().remove_items(pid, uris)
        return str(self.snapshot)

    def reorder_items(self, pid, start, before):
        self._call("move", [start, before])
        self.items.insert(before, self.items.pop(start))
        self.snapshot += 1
        return str(self.snapshot)

    def set_description(self, pid, text):
        super().set_description(pid, text)
        self.description = text


def test_a_smart_playlist_stays_newest_first_without_rereading_or_rewriting_it(
    settings, archive_store
):
    later = "2026-09-07T06:00:00.000Z"
    hub = Store(kind="smart")
    hub.tables["playlists"]["P"]["rule"] = {"v": 1}
    sp = OrderingSpotify(items=[raw(A, "a"), raw(B, "b", added=later)])
    sp.liked.append(raw(B, "b", added=later))

    # First run: read it, move the newer like to the top, describe it.
    assert not execute(settings, sp, hub).errors
    assert [r["item"]["id"] for r in sp.items] == ["b", "a"]
    assert sp.calls == [("move", [1, 0]), ("describe", [])]
    # A description change leaves the snapshot unknown, so the next run reads it once
    # and finds nothing to do; after that the recorded order stands in for a read.
    sp.calls.clear()
    assert not execute(settings, sp, hub).errors
    assert sp.calls == [] and sp.reads == 2
    assert not execute(settings, sp, hub).errors
    assert sp.calls == [] and sp.reads == 2

    # A new like lands on top with one positioned add, still without a read.
    newest = "2026-09-08T00:00:00.000Z"
    sp.liked.append(raw("USAAA2600003", "c", added=newest))
    assert not execute(settings, sp, hub).errors
    assert sp.calls == [("add", ["spotify:track:c"], 0)] and sp.reads == 2
    assert [r["item"]["id"] for r in sp.items] == ["c", "b", "a"]
    sp.calls.clear()
    assert not execute(settings, sp, hub).errors
    assert sp.calls == [] and sp.reads == 2


def test_a_cover_set_in_soma_is_uploaded_once_and_restored_if_changed_in_spotify(
    settings, archive_store
):
    import hashlib

    from core import covers

    jpeg = b"\xff\xd8\xff\xe0cover"
    old = "https://i.scdn.co/image/ab67706c0000bebb" + "1" * 24
    new = "https://i.scdn.co/image/ab67706c0000bebb" + "2" * 24

    class CoverSpotify(OrderingSpotify):
        image = old

        def get_playlists(self):
            return [{**p, "images": [{"url": self.image}]} for p in super().get_playlists()]

        def upload_cover(self, pid, data):
            self._call("cover", [data])
            self.image = new

        def get_cover(self, pid):
            return self.image

    hub, sp = Store(), CoverSpotify()
    hub.get_file = lambda key: hub.files.get(key)
    hub.put_file = lambda key, data, content_type: hub.files.__setitem__(key, data)
    hub.files = {}
    from core.model import Mirror, Playlist

    mirror_now = Mirror(
        {}, {"P": Playlist("P", "Playlist", "curated", None, None, None, 1, None)}, {}, [], set()
    )
    covers.set_cover(hub, mirror_now, "P", jpeg)
    sha = hashlib.sha256(jpeg).hexdigest()

    assert not execute(settings, sp, hub).errors
    assert sp.calls == [("cover", [jpeg])]
    assert hub.tables["playlists"]["P"]["cover_applied"] == {"sha256": sha, "spotify_url": new}
    sp.calls.clear()
    assert not execute(settings, sp, hub).errors
    assert sp.calls == []  # unchanged: never rewritten
    sp.image = old  # someone changed it in the Spotify app: soma's cover wins
    assert not execute(settings, sp, hub).errors
    assert sp.calls == [("cover", [jpeg])]


def test_outage_preserves_catalog_across_runs_and_restores_delivery(settings, archive_store):
    from datetime import timedelta

    from core import spotify_cache

    hub, sp = Store(), Spotify()
    hub.tables["songs"][A].update(title="Song", artists=["Artist"], duration_ms=180000)
    sp.items[0]["item"]["duration_ms"] = 180000
    sp.liked[0]["item"]["duration_ms"] = 180000
    assert not execute(settings, sp, hub).errors
    sp.items, sp.liked = [], []
    available = False

    def lookup(*args):
        return {**raw(playable=available)["item"], "duration_ms": 180000}

    sp.get_track = lookup
    assert not run.reconcile(settings, spotify=sp, hub=hub, now=NOW + timedelta(days=1)).errors
    assert hub.tables["songs"][A]["liked"] == 1
    assert not hub.tables["playlist_songs"][f"P:{A}"]["deleted_at"]
    assert sp.calls == []
    # Another outage observation keeps the original membership and first-seen time.
    assert not run.reconcile(settings, spotify=sp, hub=hub, now=NOW + timedelta(days=2)).errors
    available = True
    for day in range(3, 3 + spotify_cache.SLICES):  # each unavailable song is rechecked in turn
        assert not run.reconcile(
            settings, spotify=sp, hub=hub, now=NOW + timedelta(days=day)
        ).errors
    assert any(c[0] == "add" for c in sp.calls) and any(c[0] == "like" for c in sp.calls)
    assert hub.tables["songs"][A]["first_seen"] == T
    assert hub.tables["playlist_songs"][f"P:{A}"]["added_at"] == T
    assert not hub.tables["playlist_songs"][f"P:{A}"]["deleted_at"]


def test_successful_full_sync_reanchors_quick_window_without_an_extra_poll(settings, archive_store):
    from core import quick_likes

    settings.quick_likes_enabled = True
    sp, hub = Spotify(), Store()
    out = execute(settings, sp, hub)
    assert not out.errors
    assert quick_likes._load(settings, quick_likes.key(settings)) == {
        "a": "2026-09-07T00:00:00.000+00:00"
    }


def test_a_sync_queues_new_likes_for_an_album_check_and_keeps_a_swapped_songs_like_date(
    settings, archive_store
):
    from core import versions

    sp, hub = Spotify([], liked=False), Store(liked=0, member=False)
    assert not execute(settings, sp, hub).errors
    assert archive.keys(settings, "music-sync/version-queue/") == []
    swapped = "2026-09-08T11:00:00Z"
    versions._remember(settings, "kept", {"a": {"at": swapped, "liked_at": T}})
    sp.liked = [raw(added=swapped)]
    assert not execute(settings, sp, hub).errors
    song = hub.tables["songs"][A]
    assert (song["liked"], song["liked_at"]) == (1, T)
    (key,) = archive.keys(settings, "music-sync/version-queue/")
    assert json.loads(gzip.decompress(archive.get(settings, key))) == {"isrc": A, "track_id": "a"}
