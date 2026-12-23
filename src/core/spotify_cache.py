"""What Spotify last returned, so an observation reads only what changed.

A playlist's items are reused while its snapshot ID is unchanged. Liked songs have no
snapshot, so they are brought up to date from the newest page, the total and a tail
check. Playability changes without moving either, so a rolling slice is re-read daily.
"""

import gzip
import hashlib
import json
from zlib import crc32

from core import archive

PAGE = 50
SLICES = 14  # every cached page is re-read at least this many days apart
MAX_NEW_PAGES = 10
MAX_PROBES = 40


def key(workspace: str) -> str:
    digest = hashlib.sha256(workspace.encode()).hexdigest()
    return f"music-sync/spotify-cache/{digest}.json.gz"


def load(settings) -> dict:
    raw = archive.get(settings, key(settings.workspace))
    return (json.loads(gzip.decompress(raw)) if raw else None) or {}


def save(settings, cache: dict) -> None:
    archive.put(settings, key(settings.workspace), gzip.compress(json.dumps(cache).encode()))


def due(day: int):
    """Which IDs (or page numbers) belong to this day's slice."""
    return lambda ident: crc32(str(ident).encode()) % SLICES == day % SLICES


def _identity(row: dict) -> tuple:
    track = row.get("track") or row.get("item") or {}
    return track.get("id"), row.get("added_at")


def _ids(rows: list[dict]) -> list[tuple]:
    return [_identity(row) for row in rows]


def liked(spotify, market: str, cached: list[dict] | None, refresh=None) -> list[dict]:
    """Every liked song, newest first. Falls back to a complete read whenever the
    cached list cannot be proven to line up with what Spotify shows now."""
    rows = _liked_delta(spotify, market, cached, refresh) if cached else None
    return spotify.get_liked(market) if rows is None else rows


def _liked_delta(spotify, market, cached, refresh) -> list[dict] | None:
    pages: dict[int, list[dict]] = {}
    total = None

    def page(number):
        nonlocal total
        if number not in pages:
            body = spotify.get_liked_page(market, number * PAGE)
            if total is not None and body["total"] != total:
                raise ValueError("Spotify pagination: total changed during collection")
            total, pages[number] = body["total"], body["items"]
        return pages[number]

    known, new, number = set(_ids(cached)), [], 0
    while True:
        rows = page(number)
        fresh = []
        for row in rows:
            if _identity(row) in known:
                break
            fresh.append(row)
        new += fresh
        if len(fresh) < len(rows) or len(new) >= total:
            break
        number += 1
        if number >= MAX_NEW_PAGES:
            return None
    # Liking a song again moves it to the top.
    again = {_identity(row)[0] for row in new}
    rows = new + [row for row in cached if _identity(row)[0] not in again]

    def matches(number):
        return _ids(page(number)) == _ids(rows[number * PAGE : (number + 1) * PAGE])

    while len(rows) > total:  # unlikes: every page after the first removal is shifted
        low, high = 0, (len(rows) - 1) // PAGE
        while low < high:
            if len(pages) > MAX_PROBES:
                return None
            middle = (low + high) // 2
            if middle * PAGE < total and matches(middle):
                low = middle + 1
            else:
                high = middle
        shown = set(_ids(page(low))) if low * PAGE < total else set()
        start = low * PAGE
        gone = next(
            (
                i
                for i in range(start, min(start + PAGE, len(rows)))
                if _identity(rows[i]) not in shown
            ),
            None,
        )
        if gone is None:
            return None
        rows.pop(gone)
    if len(rows) != total:
        return None
    last = (total - 1) // PAGE if total else 0
    wanted = {last, *(n for n in range(last + 1) if refresh and refresh(f"liked:{n}"))}
    if not all(matches(number) for number in sorted(wanted)):
        return None
    for number, body in pages.items():
        if not matches(number):
            return None
        rows[number * PAGE : (number + 1) * PAGE] = body
    return rows
