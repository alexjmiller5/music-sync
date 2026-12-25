"""New songs: the songs that most recently came your way, newest first. Pure.

A song comes your way when you first say you want it: at its latest Shazam
(shazam_last_at) or find (found_at: a hand-add, or the curated playlist add that
brought it into the catalog), whichever is later. Only a song with neither stands at
its like (liked_at, while liked): a like of a Shazamed or found song is Music Sync's
own, made at delivery, or a later confirmation, and never moves it. Which songs New
songs holds, and in what order, is decided by the view in playlist_members.sql;
`came_at` is the same time for one song, used to place a delivery before the next sync.
"""

import json
from datetime import datetime, timezone


def at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def came_at(song, curated_at: str | None = None) -> str | None:
    """`curated_at`: when the song first entered a curated playlist. A like after
    that is Music Sync liking a curated song (or the rollout's bulk like), not the
    song coming your way, so only a like before it counts."""
    acts = [t for t in (song.shazam_last_at, song.found_at) if t]
    if acts:
        return max(acts, key=at)
    liked = song.liked_at if song.liked else None
    if liked and curated_at and at(curated_at) <= at(liked):
        liked = None
    return liked


def edits(current: list[str], desired: list[str]) -> list[tuple]:
    """Playlist operations turning `current` into `desired` (both unique URIs):
    ("remove", uris), then per position top-down ("move", from, before) or
    ("add", uri, position). Indexes are the playlist's at that operation."""
    keep = set(desired)
    ops, order = [], [u for u in current if u in keep]
    gone = [u for u in current if u not in keep]
    if gone:
        ops.append(("remove", gone))
    for i, uri in enumerate(desired):
        if i < len(order) and order[i] == uri:
            continue
        if uri in order:
            j = order.index(uri)
            ops.append(("move", j, i))
            order.insert(i, order.pop(j))
        else:
            ops.append(("add", uri, i))
            order.insert(i, uri)
    return ops


def found_from_history(songs: dict, playlists: dict, memberships: list, edges: list) -> dict:
    """found_at for songs you brought into the catalog yourself before it was kept:
    a song whose first catalog import (an imported_from edge with created_row 1)
    came from a curated playlist or the inbox was found at its earliest add to any
    curated playlist or the inbox (Spotify's dates, removed memberships included).
    A song keeps a found_at that is already no later than that."""
    kinds = {pid: p.kind for pid, p in playlists.items()}
    first = {}
    for m in memberships:
        if kinds.get(m.playlist_id) in ("curated", "inbox") and m.added_at:
            if m.isrc not in first or at(m.added_at) < at(first[m.isrc]):
                first[m.isrc] = m.added_at
    out = {}
    for e in edges:
        detail = e.get("detail")
        detail = json.loads(detail) if isinstance(detail, str) else detail or {}
        isrc = e.get("to_ref")
        when = first.get(isrc)
        if (
            e.get("from_kind") == "playlist"
            and detail.get("created_row") == 1
            and kinds.get(e.get("from_ref")) in ("curated", "inbox")
            and isrc in songs
            and when
            and (not songs[isrc].found_at or at(when) < at(songs[isrc].found_at))
        ):
            moment = at(when).astimezone(timezone.utc)
            out[isrc] = moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
    return out


def first_curated(memberships, kind_of: dict) -> dict[str, str]:
    """isrc -> the earliest add time of any curated playlist membership, live or removed."""
    out = {}
    for m in memberships:
        if kind_of.get(m.playlist_id) == "curated" and m.added_at:
            if m.isrc not in out or at(m.added_at) < at(out[m.isrc]):
                out[m.isrc] = m.added_at
    return out
