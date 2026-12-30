"""The live lane (Shazams and likes, sorted as they arrive) beside the sync worker.

Both write the same playlists, so each announces itself before it checks the other:
the live lane records an edit, then looks for a pending sync; the sync retains its
pending intent, then looks for edits newer than its observation. At least one of the
two sees the other and steps back, so no rewrite can drop a song that just arrived.
The finished edits also let the next sync bring its last observation up to date
instead of reading thousands of songs again.
"""

import gzip
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from core import archive

# Pending Spotify work that rewrites playlists the live lane adds to.
REWRITES = {"add_item", "readd_item", "remove_item", "arrange_items", "delete_playlist"}


def _prefix(settings) -> str:
    return f"music-sync/live-edits/{settings.workspace}/"


def _put(settings, key, edit) -> None:
    archive.put(settings, key, gzip.compress(json.dumps(edit).encode()))


def held(settings) -> bool:
    """A sync is rewriting playlists (or a replay or package is unfinished)."""
    raw = archive.get(settings, archive.pending_key(settings))
    pending = json.loads(gzip.decompress(raw)) if raw else None
    return bool(pending) and (
        bool(pending.get("intent"))
        or any(op["kind"] in REWRITES for op in pending.get("operations", []))
    )


def _syncing_key(settings) -> str:
    return f"music-sync/syncing/{settings.workspace}.json.gz"


@contextmanager
def syncing(settings, now: datetime):
    """Hold album swaps for a whole sync: a like moving mid-read fails it, and each playlist
    edit makes it plan again, so a long queue of swaps would keep it from ever finishing."""
    _put(settings, _syncing_key(settings), {"started_at": now.isoformat()})
    try:
        yield
    finally:
        archive.delete(settings, _syncing_key(settings))


def sync_running(settings, now: datetime) -> bool:
    raw = archive.get(settings, _syncing_key(settings))
    # A sync that was killed leaves its mark behind, so it only counts for a while.
    return bool(raw) and now < datetime.fromisoformat(
        json.loads(gzip.decompress(raw))["started_at"]
    ) + timedelta(minutes=15)


def announce(settings, playlist_id: str) -> str | None:
    """Record an intended edit; None when a sync holds the playlists."""
    now = datetime.now(timezone.utc)
    key = f"{_prefix(settings)}{now.strftime('%Y%m%dT%H%M%S%f')}-{uuid4().hex}.json.gz"
    _put(settings, key, {"playlist_id": playlist_id})
    if held(settings):
        archive.delete(settings, key)
        return None
    return key


def finish(settings, key, playlist_id, item: dict, removed: list[str], snapshot_id) -> None:
    """The song (a raw playlist item) now leads the playlist, which has this snapshot."""
    _put(
        settings,
        key,
        {
            "playlist_id": playlist_id,
            "item": item,
            "removed": removed,
            "snapshot_id": snapshot_id,
        },
    )


def keys(settings) -> list[str]:
    return sorted(archive.keys(settings, _prefix(settings)))


def load(settings, names: list[str]) -> list[dict]:
    return [json.loads(gzip.decompress(archive.get(settings, name))) for name in names]


def _uri(row: dict) -> str | None:
    return (row.get("item") or row.get("track") or {}).get("uri")


def replay(edits: list[dict], orders: dict, cached: dict, playlists: dict) -> None:
    """Bring the last recorded orders, cached items and snapshots up to these edits."""
    for edit in edits:
        pid, item = edit["playlist_id"], edit.get("item")
        if not item or not edit.get("snapshot_id"):
            continue
        gone = {_uri(item), *edit["removed"]}
        if pid in orders:
            orders[pid] = [_uri(item), *(uri for uri in orders[pid] if uri not in gone)]
        if pid in cached:
            kept = [row for row in cached[pid]["items"] if _uri(row) not in gone]
            cached[pid] = {"snapshot_id": edit["snapshot_id"], "items": [item, *kept]}
        if pid in playlists:
            playlists[pid].snapshot_id = edit["snapshot_id"]


def clear(settings, names: list[str]) -> None:
    for name in names:
        archive.delete(settings, name)
