import json

import pytest

from core import archive, folders
from tests.gate_store import GateStore

ART, GEN, OLD = "a" * 16, "b" * 16, "c" * 16


def start(fid, name):
    return f"spotify:start-group:{fid}:{name}"


def end(fid):
    return f"spotify:end-group:{fid}"


def pl(pid):
    return f"spotify:playlist:{pid}"


LIBRARY = [
    pl("drake"),
    pl("followed"),
    start(OLD, "Other+Playlists"),
    pl("theirs"),
    start(ART, "Artists"),
    pl("miguel"),
    end(ART),
    end(OLD),
]


class Spotify:
    def __init__(self, uris):
        self.uris, self.revision, self.writes = list(uris), 1, 0
        self.names = {"followed": "Followed", "theirs": "Theirs"}

    def get_library_list(self):
        there = {u.split(":")[2] for u in self.uris if u.startswith("spotify:playlist:")}
        made = {p: {"name": self.names.get(p), "owner": "x"} for p in ("followed", "theirs")}
        return f"r{self.revision}", list(self.uris), {p: a for p, a in made.items() if p in there}

    def edit_library_list(self, revision, ops):
        assert revision == f"r{self.revision}"
        for op in ops:
            if op["kind"] == "REM":
                i = op["rem"]["fromIndex"]
                assert not self.uris[i].startswith("spotify:playlist:")
                del self.uris[i]
            elif op["kind"] == "ADD":
                i = op["add"]["fromIndex"]
                self.uris[i:i] = [x["uri"] for x in op["add"]["items"]]
            else:
                m = op["mov"]
                i, n, to = m["fromIndex"], m["length"], m["toIndex"]
                assert not i < to < i + n
                part = self.uris[i : i + n]
                rest = self.uris[:i] + self.uris[i + n :]
                to -= n * (to > i)
                self.uris = rest[:to] + part + rest[to:]
        self.revision += 1
        self.writes += 1

    @property
    def tree(self):
        return folders.tree(self.uris)


class Hub:
    def __init__(self, *playlists):
        self.tables = {
            "playlist_folders": {},
            "followed_playlists": {},
            "playlists": {p: {"id": p, "folder_id": None, "deleted_at": None} for p in playlists},
        }

    def scan(self, table, columns):
        return [{c: r.get(c) for c in columns} for r in self.tables[table].values()]

    def push(self, table, rows):
        for row in rows:
            self.tables[table].setdefault(row["id"], {}).update(row)

    def put(self, fid, **row):
        self.push("playlist_folders", [{"id": fid, **row}])

    def place(self, pid, fid):
        self.push("playlists", [{"id": pid, "folder_id": fid}])

    @property
    def folders(self):
        rows = self.tables["playlist_folders"].values()
        return {r["id"]: (r["name"], r.get("parent_id")) for r in rows if not r.get("deleted_at")}

    @property
    def placed(self):
        return {p: r["folder_id"] for p, r in self.tables["playlists"].items()}


@pytest.fixture
def world(settings, monkeypatch):
    store = GateStore()
    monkeypatch.setattr(archive, "_shared", lambda s: store)
    spotify, hub = Spotify(LIBRARY), Hub("drake", "miguel", "gone")
    folders.sync(settings, spotify, hub)  # the takeover
    assert spotify.writes == 0
    return spotify, hub, lambda: folders.sync(settings, spotify, hub)


def test_the_first_sync_takes_over_spotifys_folders(world):
    spotify, hub, sync = world
    assert hub.folders == {OLD: ("Other Playlists", None), ART: ("Artists", OLD)}
    assert hub.placed == {"drake": None, "miguel": ART, "gone": None}
    assert sync() == {"spotify": 0, "soma": 0}


def test_a_soma_edit_reaches_spotify_and_touches_nothing_else(world):
    spotify, hub, sync = world
    hub.put("made-in-soma", name="R&B + Soul/🇧🇷", parent_id=OLD)
    hub.put(ART, name="By artist", parent_id=None)
    hub.place("drake", ART)
    hub.place("miguel", "made-in-soma")
    sync()
    new = folders.spotify_id("made-in-soma")
    assert spotify.tree[0] == {
        OLD: ("Other Playlists", None),
        ART: ("By artist", None),
        new: ("R&B + Soul/🇧🇷", OLD),
    }
    assert spotify.tree[1] == {"drake": ART, "miguel": new, "followed": None, "theirs": OLD}
    assert start(new, "R%26B+%2B+Soul%2F%F0%9F%87%A7%F0%9F%87%B7") in spotify.uris
    assert set(hub.folders) == {OLD, ART, "made-in-soma"}
    assert sync() == {"spotify": 0, "soma": 0}


def test_a_spotify_edit_reaches_soma(world):
    spotify, hub, sync = world
    hub.put("mine", name="Mine")
    sync()
    mine = folders.spotify_id("mine")
    spotify.uris = [start(GEN, "Genres"), pl("miguel"), end(GEN), start(mine, "Ours")]
    spotify.uris += [pl("drake"), end(mine), pl("theirs"), pl("followed")]
    sync()
    assert hub.folders == {GEN: ("Genres", None), "mine": ("Ours", None)}
    assert hub.placed["miguel"] == GEN and hub.placed["drake"] == "mine"
    assert spotify.writes == 1


def test_followed_playlists_are_listed_and_filed(world):
    spotify, hub, sync = world
    rows = hub.tables["followed_playlists"]
    assert rows["theirs"] == {
        "id": "theirs",
        "name": "Theirs",
        "owner": "x",
        "folder_id": OLD,
        "deleted_at": None,
    }
    hub.push("followed_playlists", [{"id": "followed", "folder_id": ART}])
    spotify.names["theirs"] = None
    sync()
    assert spotify.tree[1]["followed"] == ART
    assert rows["theirs"]["name"] == "Unavailable"
    assert sync() == {"spotify": 0, "soma": 0}


def test_a_playlist_removed_in_spotify_is_marked_deleted(world):
    spotify, hub, sync = world
    spotify.uris = [u for u in spotify.uris if u not in (pl("drake"), pl("theirs"))]
    sync()
    assert hub.tables["playlists"]["drake"]["deleted_at"]
    assert hub.tables["followed_playlists"]["theirs"]["deleted_at"]
    assert not hub.tables["playlists"]["gone"]["deleted_at"]  # was never in the library
    assert sync() == {"spotify": 0, "soma": 0}
    spotify.uris.insert(0, pl("theirs"))  # followed again
    sync()
    row = hub.tables["followed_playlists"]["theirs"]
    assert (row["deleted_at"], row["folder_id"]) == (None, None)


def test_soma_wins_when_both_moved_a_playlist(world):
    spotify, hub, sync = world
    hub.place("drake", ART)
    spotify.uris.remove(pl("drake"))
    spotify.uris.insert(spotify.uris.index(end(OLD)), pl("drake"))
    sync()
    assert spotify.tree[1]["drake"] == ART == hub.placed["drake"]


def test_deleting_a_folder_in_soma_keeps_its_playlists_one_level_up(world):
    spotify, hub, sync = world
    hub.put(ART, deleted_at="2030-01-01T00:00:00.000Z")
    sync()
    assert spotify.tree[0] == {OLD: ("Other Playlists", None)}
    assert spotify.tree[1]["miguel"] == OLD == hub.placed["miguel"]
    assert sync() == {"spotify": 0, "soma": 0}


def test_missing_soma_rows_delete_nothing(world):
    spotify, hub, sync = world
    hub.tables["playlist_folders"].clear()
    sync()
    assert spotify.writes == 0
    assert hub.folders == {OLD: ("Other Playlists", None), ART: ("Artists", OLD)}


def test_folders_swap_places_and_a_loop_is_broken(world):
    spotify, hub, sync = world
    hub.put(ART, parent_id=None)
    hub.put(OLD, parent_id=ART)
    sync()
    assert spotify.tree[0] == {ART: ("Artists", None), OLD: ("Other Playlists", ART)}
    hub.put(ART, parent_id=OLD)
    sync()
    assert sorted(p or "" for _, p in spotify.tree[0].values())[0] == ""
    assert hub.folders == spotify.tree[0]
    assert sync() == {"spotify": 0, "soma": 0}


def test_an_interrupted_sync_settles_next_time(world, monkeypatch):
    spotify, hub, sync = world
    hub.place("drake", ART)
    with monkeypatch.context() as m:
        m.setattr(archive, "put", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError()))
        with pytest.raises(RuntimeError):
            sync()
    sync()
    assert spotify.writes == 1 and hub.placed["drake"] == ART


def test_a_closed_web_route_waits(settings):
    spotify = Spotify([])
    spotify.get_library_list = lambda: None
    assert folders.sync(settings, spotify, None) == {"skipped": True}


@pytest.mark.parametrize("uris", [[start(ART, "a")], [end(ART)], [start(ART, "a"), end(OLD)]])
def test_a_broken_library_is_refused(uris):
    with pytest.raises(ValueError):
        folders.tree(uris)


def test_a_folder_failure_is_reported_without_details(settings, monkeypatch):
    import app

    owner = settings.model_copy(update={"spotify_sp_dc": "dc", "spotify_sp_t": "t"})
    monkeypatch.setattr(folders, "sync", lambda *a: json.loads("secret"))
    assert app._sync_folders(owner) == ["playlist folders not synced: JSONDecodeError"]
    assert app._sync_folders(settings) == []
