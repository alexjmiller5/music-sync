"""Listening history: collect what Spotify says was played, and count it per song.

Its own part of the app. Collecting only ever appends to the Soma stream `spotify_plays`
and keeps a tally in the recovery bucket; the playlists see nothing but the counts this
puts on the songs rows (`play_count`, `last_played_at`). A `most_played` rule ranks by
`play_count` plus the old iTunes plays.

The tally has two halves. `export` is the last Spotify export loaded, counted per track,
and is the whole truth up to its `end`. `recent` is every play collected since, one row
each; a play up to `end` is already in the export and does not count again.
"""

import gzip
import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone

from core import archive
from core.model import Song

STREAM = "spotify_plays"
BATCH = 100  # songs rows per request; a larger one overloads Soma's database
MIN_MS = 30_000  # Spotify's own list of recent plays starts here too

_VERSION = r"""
    (?:\d{4}\s*)?(?:-\s*)?(?:digital(?:ly)?\s+)?re-?master(?:ed)?(?:\s+\d{4})?(?:\s+(?:version|edition))?
  | (?:original\s+|explicit\s+)?(?:single|album|lp|mono|stereo|original|explicit)\s+(?:version|mix|edit)
  | radio\s+(?:edit|version) | mono | stereo | explicit | \d{4}\s+(?:version|mix) | bonus(?:\s+track)?
  | (?:music\s+)?from\s.+
"""
_FEATURE = r"(?:feat\.?|ft\.?|featuring|with)\s.+"
_SAME = re.compile(
    rf"\s*(?:-\s+(?:{_VERSION})|\((?:{_VERSION}|{_FEATURE})\)|\[(?:{_VERSION}|{_FEATURE})\]"
    rf"|\sfeat\.\s.+)\s*$",
    re.I | re.X,
)
_DIFFERENT = re.compile(
    r"\b(?:remix|live|acoustic|demo|instrumental|a ?cappella|sped|slowed|re-?recorded)\b", re.I
)


def _words(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKD", text).casefold()) or text


def same_song(title: str | None, artist: str | None) -> tuple[str, str]:
    """What the versions of one song share: remasters, re-releases, single and radio cuts
    and differently credited features. Remixes, live and acoustic takes stay apart."""
    title = title or ""
    while (m := _SAME.search(title)) and m.start() and not _DIFFERENT.search(m.group()):
        title = title[: m.start()]
    return _words(title), _words(artist or "")


def _stamp(value: str) -> str:
    at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if at.tzinfo is None:
        raise ValueError("a play needs a timezone")
    return at.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- the export -------------------------------------------------------------


def export_records(rows: list[dict]) -> list[dict]:
    """Every distinct row of an Extended Streaming History, oldest first, without the
    IP address."""
    seen = {}
    for row in rows:
        kept = {k: v for k, v in row.items() if k != "ip_addr"}
        seen.setdefault(json.dumps(kept, sort_keys=True), kept)
    return sorted(seen.values(), key=lambda r: r["ts"])


def export_tally(records: list[dict]) -> dict:
    """{"end": the last row's time, "tracks": {track id: [title, artist, plays, last]}}"""
    tracks: dict[str, list] = {}
    for r in records:  # oldest first, so the last write is the latest play
        uri = r.get("spotify_track_uri")
        if not uri or r["ms_played"] < MIN_MS:
            continue
        title, artist = r["master_metadata_track_name"], r["master_metadata_album_artist_name"]
        held = tracks.setdefault(uri.split(":")[-1], [title, artist, 0, None])
        held[2] += 1
        held[3] = _stamp(r["ts"])
    return {"end": _stamp(records[-1]["ts"]), "tracks": tracks}


# --- state ------------------------------------------------------------------


def _key(settings, name: str) -> str:
    return f"music-sync/plays/{settings.workspace}/{name}.json.gz"


def _pack(value) -> bytes:
    return gzip.compress(json.dumps(value).encode())


def _load(settings, name: str) -> dict:
    raw = archive.get(settings, _key(settings, name))
    return json.loads(gzip.decompress(raw)) if raw else {}


def load_export(settings, tally: dict) -> dict:
    """Make this export the truth up to its end, and drop the collected plays it covers."""
    held = _load(settings, "export").get("end", "")
    if tally["end"] < held:
        raise ValueError(f"an export up to {held} is already loaded")
    archive.put(settings, _key(settings, "export"), _pack(tally))

    def later(raw):
        state = json.loads(gzip.decompress(raw)) if raw else {}
        plays = [p for p in state.get("plays", []) if p[0] > tally["end"]]
        return _pack({**state, "plays": plays, "counted_on": None})

    archive.update(settings, _key(settings, "recent"), later)
    return {"end": tally["end"], "tracks": len(tally["tracks"])}


def status(settings) -> dict:
    recent = _load(settings, "recent")
    plays = recent.get("plays", [])
    return {
        "export_end": _load(settings, "export").get("end"),
        "collected": len(plays),
        "latest": max((p[0] for p in plays), default=None),
        "counted_on": recent.get("counted_on"),
    }


# --- collecting -------------------------------------------------------------


def poll(settings, spotify, hub) -> dict:
    """Append the plays Spotify lists that the last look did not. The stream comes first:
    a lost checkpoint sends a play twice, and readers dedupe on played_at and track id."""
    page = spotify.get_recent_plays()["items"]
    listed = {
        f"{_stamp(item['played_at'])} {item['track']['id']}": item
        for item in page
        if item["track"].get("id")  # a local file has none
    }
    seen = _load(settings, "recent").get("seen")
    new = sorted(key for key in listed if key not in (seen or ()))
    if not new:
        return {"new": 0, "gap": False}
    rows, records = [], []
    for key in new:
        track, at = listed[key]["track"], key.split(" ")[0]
        artists = [a["name"] for a in track["artists"]]
        rows.append([at, track["id"], track["name"], artists[0]])
        records.append(
            {
                "source": "recently_played",
                "played_at": at,
                "spotify_track_uri": f"spotify:track:{track['id']}",
                "isrc": (track.get("external_ids") or {}).get("isrc"),
                "title": track["name"],
                "artists": artists,
                "album": (track.get("album") or {}).get("name"),
                "duration_ms": track.get("duration_ms"),
                "context_uri": (listed[key].get("context") or {}).get("uri"),
            }
        )
    hub.append(STREAM, records)

    def add(raw):
        state = json.loads(gzip.decompress(raw)) if raw else {}
        held = state.get("plays", [])
        known = {(p[0], p[1]) for p in held}
        plays = held + [r for r in rows if (r[0], r[1]) not in known]
        return _pack({**state, "plays": plays, "seen": sorted(listed)})

    archive.update(settings, _key(settings, "recent"), add)
    # Nothing in common with the last look: more than one page was played in between.
    return {"new": len(new), "gap": bool(seen) and not set(seen) & set(listed)}


# --- counting ---------------------------------------------------------------


def counts(export: dict, plays: list[list], songs: dict[str, Song]) -> dict[str, tuple]:
    """{isrc: (plays, last played)}. All versions of a song count together, on one row:
    a liked version before others, then the one played most."""
    end = export.get("end", "")
    tally = {tid: list(row) for tid, row in export.get("tracks", {}).items()}
    for at, tid, title, artist in plays:
        if at > end:
            held = tally.setdefault(tid, [title, artist, 0, at])
            held[2], held[3] = held[2] + 1, max(held[3], at)
    of_track = {tid: s.id for s in songs.values() for tid in s.spotify_ids}
    song_of = {s.id: same_song(s.title, (s.artists or [None])[0]) for s in songs.values()}
    total, last, own = Counter(), {}, Counter()
    for tid, (title, artist, n, at) in tally.items():
        isrc = of_track.get(tid)
        song = song_of[isrc] if isrc else same_song(title, artist)
        own[isrc] += n
        total[song] += n
        last[song] = max(last.get(song, ""), at)
    versions = defaultdict(list)
    for isrc, song in song_of.items():
        if total[song]:
            versions[song].append(isrc)
    chosen = {
        song: max(isrcs, key=lambda i: (songs[i].liked, own[i], i))
        for song, isrcs in versions.items()
    }
    return {isrc: (total[song], last[song]) for song, isrc in chosen.items()}


def count(settings, hub, songs: dict[str, Song], today: str) -> int:
    """Once a day, put changed counts on the songs rows; returns how many changed."""
    recent = _load(settings, "recent")
    if not recent or recent.get("counted_on") == today:
        return 0
    now = counts(_load(settings, "export"), recent.get("plays", []), songs)
    rows = [
        {"id": s.id, "play_count": n, "last_played_at": at}
        for s in songs.values()
        for n, at in [now.get(s.id, (None, None))]
        if (n, at) != (s.play_count, s.last_played_at)
    ]
    for i in range(0, len(rows), BATCH):
        hub.push("songs", rows[i : i + BATCH])
    archive.update(
        settings,
        _key(settings, "recent"),
        lambda raw: _pack({**json.loads(gzip.decompress(raw)), "counted_on": today}),
    )
    return len(rows)
