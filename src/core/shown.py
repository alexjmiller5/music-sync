"""What Spotify last showed in each ruled playlist (the smart playlists and New songs).

Which songs belong in a ruled playlist is decided by the rules view from the facts in
Soma, so a membership row there would only repeat that answer. Music Sync still has to
know what it last left in Spotify, to tell a hand edit from its own, and keeps those rows
in its own bucket: one object per workspace. `route` wraps a hub client so every read and
write of `playlist_songs` finds a ruled playlist's rows here and the rest in Soma.
"""

import gzip
import json

import httpx
import structlog

from core import archive
from core.hub import HubError

TABLE = "playlist_songs"
KINDS = ("smart", "inbox")
COLUMNS = ("playlist_id", "song_id", "spotify_track_id", "added_at")
CHUNK = 500
RETIRE = 2000  # rows retired in Soma per sync, so taking a large playlist over stays gentle


def _key(settings) -> str:
    return f"music-sync/shown/{settings.workspace}.json.gz"


def _decode(data: bytes | None) -> dict | None:
    return json.loads(gzip.decompress(data)) if data else None


def _encode(state: dict) -> bytes:
    return gzip.compress(json.dumps(state, sort_keys=True).encode())


def _update(settings, change) -> dict | None:
    """`change` maps the stored state (None before the first sync) to the new one, or to
    None to leave it alone."""

    def step(data):
        state = change(_decode(data))
        return None if state is None else _encode(state)

    return _decode(archive.update(settings, _key(settings), step))


def _hub_row(row_id: str, row: dict) -> dict:
    return {"id": row_id, **row, "deleted_at": None}


def _push(hub, table: str, rows: list[dict]) -> None:
    """Soma answers a batch that costs it too much with `write-budget`: send it in halves."""
    try:
        hub.push(table, rows)
    except HubError as exc:
        if exc.diagnostic.get("rule") != "write-budget" or len(rows) < 2:
            raise
        half = len(rows) // 2
        _push(hub, table, rows[:half])
        _push(hub, table, rows[half:])


class Routed:
    """A hub client whose `playlist_songs` rows of ruled playlists live in the bucket.
    Until the first sync adopts them there (`adopt`), everything passes straight through."""

    def __init__(self, hub, settings):
        self._hub, self._settings = hub, settings
        self.hub_rows: list[dict] = []

    def __getattr__(self, name):
        return getattr(self._hub, name)

    def _state(self) -> dict | None:
        return _decode(archive.get(self._settings, _key(self._settings)))

    def shown(self, rows: list[dict]) -> list[dict]:
        """The membership rows a full load works with, given the hub's own."""
        self.hub_rows = rows
        state = self._state()
        if state is None:
            return rows
        ruled, retiring = set(state["ruled"]), set(state["retiring"])
        # A live row Soma holds for a ruled playlist, unless it only waits to be retired,
        # was written past this store: it is the newer word until `adopt` takes it over.
        strays = {
            r["id"]: r
            for r in rows
            if r["playlist_id"] in ruled and not r.get("deleted_at") and r["id"] not in retiring
        }
        return [
            *(r for r in rows if r["playlist_id"] not in ruled),
            *(_hub_row(i, r) for i, r in state["rows"].items() if i not in strays),
            *strays.values(),
        ]

    def query(self, table, columns, filter=None):
        state = self._state() if table == TABLE else None
        if state is None:
            return self._hub.query(table, columns, filter)
        ruled, column, wanted = set(state["ruled"]), filter["column"], set(filter["value"])
        rows = []
        if not (column == "playlist_id" and wanted <= ruled):
            rows = [
                r for r in self._hub.query(table, columns, filter) if r["playlist_id"] not in ruled
            ]
        return rows + [
            _hub_row(i, r)
            for i, r in state["rows"].items()
            if (i if column == "id" else r[column]) in wanted
        ]

    def push(self, table, rows):
        if table != TABLE or not rows:
            return self._hub.push(table, rows)
        ruled: set[str] = set()

        def change(state):
            ruled.clear()
            ruled.update(state["ruled"] if state else ())
            mine = [r for r in rows if r["id"].split(":")[0] in ruled]
            for row in mine:
                if row.get("deleted_at"):
                    state["rows"].pop(row["id"], None)
                else:
                    held = state["rows"].setdefault(
                        row["id"], dict(zip(COLUMNS, [*row["id"].split(":", 1), None, None]))
                    )
                    held.update({k: row[k] for k in COLUMNS if k in row})
            return state if mine else None

        _update(self._settings, change)
        rest = [r for r in rows if r["id"].split(":")[0] not in ruled]
        return self._hub.push(table, rest) if rest else {"upserted": len(rows), "rejected": []}


def route(settings, hub) -> Routed:
    return hub if isinstance(hub, Routed) else Routed(hub, settings)


def adopt(settings, hub: Routed, mirror, stamp: str) -> None:
    """A sync's housekeeping after its full load: take over the rows of every ruled
    playlist still live in Soma, then retire them there. A playlist that stopped being
    ruled gets its rows back in Soma first."""
    kinds = {p.id: p.kind for p in mirror.playlists.values()}
    ruled = sorted(pid for pid, kind in kinds.items() if kind in KINDS)
    state = hub._state()
    if state is None:
        # shortcut: one-time, songs whose leaving New songs only a removed row recorded
        # get the fact itself; delete this block once every workspace has a store.
        inbox, left = {pid for pid, kind in kinds.items() if kind == "inbox"}, {}
        for gone in mirror.deleted_memberships:
            if gone.playlist_id in inbox and gone.isrc in mirror.songs:
                left[gone.isrc] = max(left.get(gone.isrc, ""), gone.deleted_at)
        rows = [
            {"id": isrc, "new_songs_left_at": at}
            for isrc, at in sorted(left.items())
            if not mirror.songs[isrc].new_songs_left_at
        ]
        for start in range(0, len(rows), CHUNK):
            _push(hub._hub, "songs", rows[start : start + CHUNK])
        for row in rows:
            mirror.songs[row["id"]].new_songs_left_at = row["new_songs_left_at"]
        state = {"ruled": [], "rows": {}, "retiring": []}
    back = [
        _hub_row(i, r)
        for i, r in state["rows"].items()
        if kinds.get(r["playlist_id"], "smart") not in KINDS
    ]
    for start in range(0, len(back), CHUNK):
        _push(hub._hub, TABLE, back[start : start + CHUNK])
    live = [
        r for r in hub.hub_rows if not r.get("deleted_at") and kinds.get(r["playlist_id"]) in KINDS
    ]

    def change(state):
        state = state or {"ruled": [], "rows": {}, "retiring": []}
        retiring = set(state["retiring"])
        for r in live:
            # A row waiting to be retired is the store's own copy; any other is new here.
            if r["id"] not in retiring:
                state["rows"][r["id"]] = {k: r.get(k) for k in COLUMNS}
                retiring.add(r["id"])
        state["rows"] = {i: r for i, r in state["rows"].items() if r["playlist_id"] in ruled}
        state["ruled"], state["retiring"] = ruled, sorted(retiring)
        return state

    waiting = _update(settings, change)["retiring"][:RETIRE]
    try:
        for start in range(0, len(waiting), CHUNK):
            done = waiting[start : start + CHUNK]
            _push(hub._hub, TABLE, [{"id": i, "deleted_at": stamp} for i in done])
            _update(
                settings,
                lambda state: {**state, "retiring": sorted(set(state["retiring"]) - set(done))},
            )
    except (HubError, httpx.HTTPError) as exc:  # the rest is retired by the next sync
        structlog.get_logger().warning(
            "ruled_rows_retire_deferred",
            error_type=type(exc).__name__,
            **getattr(exc, "diagnostic", {}),
        )
