"""Prefer the original album version of every song that comes in, however it came.

Shazams, likes, songs added to a playlist by hand and songs an agent added all leave one
marker here; the live lane checks each on Spotify. The order is album, special edition,
EP, single, compilation. The same recording, or the album's recording within two seconds,
replaces the copy that came in: Spotify likes it, playlists swap it in place, the old copy
is unliked and the original like date is kept. A longer or shorter album version is a
question for the owner. Remixes, live and acoustic takes are never treated as the same song.
"""

import gzip
import json
import re
import time
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import structlog

from core import archive, lane, metadata, mirror, new_songs, plays, shown, sorting, spotify_cache
from core.hub import HubError
from core.metadata import EDITION
from core.model import Live

log = structlog.get_logger()
CLOSE_MS = 2000
SAME_MS = 5000  # one recording is often listed a few seconds apart on two releases
TYPES = ("album", "special edition", "ep", "single", "compilation")
MAX_ATTEMPTS = 8
PER_TICK = 20  # so a Shazam never waits long behind a cleanup
RECENT = timedelta(days=2)
RECHECK = timedelta(days=30)  # singles often come out before their album
RECHECKS = 50  # a day

ALBUM, NONE, ASK, PICK = (
    "album version",
    "no album version found",
    "waiting for your answer",
    "your pick",
)
_COLLECTION = re.compile(
    r"\b(hits|greatest|mixed by|(?:very )?best of|anthology|essentials?|collection|rarities|b-sides|singles"
    r"|most requested|now that'?s what)\b",
    re.I,
)
_OTHER = re.compile(r"\b(remix(?:es|ed)?|live|karaoke|tribute|instrumentals?|acoustic)\b", re.I)
_REMIXES = re.compile(r"\b(remix(?:es|ed)?|sped up|slowed)\b", re.I)
_CUT = re.compile(
    r"\s*[-(\[]\s*(?:(?:radio|single|short|album|video)\s+(?:edit|mix|cut)|edit)\s*[)\]]?\s*$", re.I
)


# --- which copy ---------------------------------------------------------------


def release_type(track: dict) -> str:
    album = track.get("album") or {}
    kind, name = album.get("album_type"), album.get("name") or ""
    # An album by none of the song's artists is a sampler, whatever Spotify calls it.
    others = _by_others(track, album)
    if kind == "compilation" or (kind == "album" and (others or _COLLECTION.search(name))):
        return "compilation"
    if kind == "album":
        return "special edition" if EDITION.search(name) else "album"
    return "ep" if album.get("ep") else "single"


def _by_others(track: dict, album: dict) -> bool:
    by, own = (
        {a["name"].casefold() for a in x.get("artists") or [] if a.get("name")}
        for x in (album, track)
    )
    return bool(by) and not by & own


def _isrc(track: dict) -> str | None:
    return mirror.item_from_raw({"track": track}).isrc


def _title(track: dict) -> str:
    return _CUT.sub("", track.get("name") or "") or track["name"]


def _artist(track: dict) -> str:
    return ((track.get("artists") or [{}])[0]).get("name") or ""


def _song(track: dict) -> tuple[str, str]:
    return plays.same_song(_title(track), _artist(track))


def _gap(a: dict, b: dict) -> int | None:
    lengths = a.get("duration_ms"), b.get("duration_ms")
    return abs(lengths[0] - lengths[1]) if None not in lengths else None


def choose(track: dict, candidates: list[dict]) -> tuple[str, dict | None]:
    """("swap", copy) to use instead, ("ask", copy) when the album version's length
    differs, or ("keep", None)."""
    own, isrc = TYPES.index(release_type(track)), _isrc(track)
    released = (track["album"].get("release_date") or "")[:4]
    swaps, asks = [], []
    for other in candidates:
        rank = TYPES.index(release_type(other))
        if (
            rank >= own
            or not _isrc(other)
            or other.get("is_playable") is False
            or other.get("id") == track.get("id")
            or (_REMIXES.search(other["album"]["name"]) and not _REMIXES.search(other["name"]))
        ):
            continue
        gap = _gap(track, other)
        year = (other["album"].get("release_date") or "9999")[:4]
        # What came out after a compilation is not where its song is from; an edition may be.
        if own == 4 and rank != 1 and released and released < year < "9999":
            continue
        same = _isrc(other) == isrc and (gap or 0) <= SAME_MS
        key = (rank, not same, year, gap or 0, other["id"])
        if same:
            swaps.append((key, other))
        elif (
            rank == 0
            and own > 1
            and _song(other) == _song(track)
            and not _by_others(track, other["album"])
            and not _OTHER.search(other["album"]["name"])
            and (_title(other) == other["name"] or _title(track) != track["name"])
        ):
            if gap is not None and gap <= CLOSE_MS:
                swaps.append((key, other))
            else:
                asks.append(((gap is None, gap, *key), other))
    swaps.sort(key=lambda pair: pair[0])
    # A song with an album copy to use raises no question.
    if asks and not (swaps and swaps[0][0][0] < 2):
        return "ask", min(asks, key=lambda pair: pair[0])[1]
    return ("swap", swaps[0][1]) if swaps else ("keep", None)


def find(spotify, market: str, track: dict) -> tuple[str, dict | None]:
    """`choose` over what Spotify has now; the copy named was just confirmed playable."""
    if release_type(track) == "album":
        return "keep", None
    found = spotify.find_tracks(f"isrc:{_isrc(track)}", market)
    if not any(_isrc(t) == _isrc(track) and release_type(t) == "album" for t in found):
        title = re.sub(r'[":]', " ", _title(track))
        found = [*found, *spotify.find_tracks(f"track:{title} artist:{_artist(track)}", market)]
    while True:
        verdict, other = choose(track, found)
        if other is None:
            return verdict, None
        body = _playable(spotify, market, other["id"], _isrc(other))
        if body:
            return verdict, body
        found = [t for t in found if t["id"] != other["id"]]


def _playable(spotify, market, track_id, isrc=None) -> dict | None:
    try:
        body = spotify.get_track(track_id, market)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        return None
    ok = body.get("id") == track_id and body.get("is_playable") is True and _isrc(body)
    return body if ok and isrc in (None, _isrc(body)) else None


def prefer(settings, spotify, track: dict) -> dict:
    """The copy to add for a Shazam. A failed search never holds the Shazam: it goes in as
    heard, and its marker looks again."""
    try:
        pick = load(settings)["picks"].get(_isrc(track))
        if pick:
            chosen = None if pick == "keep" else _playable(spotify, settings.spotify_market, pick)
        else:
            verdict, chosen = find(spotify, settings.spotify_market, track)
            chosen = chosen if verdict == "swap" else None
        return chosen or track
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("version_search_failed", error_type=type(exc).__name__)
        return track


# --- what is remembered ---------------------------------------------------------


def _state_key(settings) -> str:
    return f"music-sync/versions/{settings.workspace}.json.gz"


def _decode(data) -> dict:
    """picks: ISRC -> "keep" or the chosen track ID. kept: a track Music Sync liked in a
    swap -> when (None while unconfirmed) and the like date it stands for. checked: ISRC ->
    when it was last looked up."""
    state = json.loads(gzip.decompress(data)) if data else {}
    return {"picks": {}, "kept": {}, "checked": {}, "since": {}, **state}


def load(settings) -> dict:
    return _decode(archive.get(settings, _state_key(settings)))


def _remember(settings, part: str, entries: dict) -> None:
    def step(data):
        state = _decode(data)
        state[part] = {k: v for k, v in {**state[part], **entries}.items() if v is not None}
        return gzip.compress(json.dumps(state, sort_keys=True).encode())

    archive.update(settings, _state_key(settings), step)


def own_like(kept: dict, track_id: str, added_at: str) -> str | None:
    """The original like date, when this saved track is Music Sync's own swap."""
    entry = kept.get(track_id)
    if entry and (not entry["at"] or new_songs.at(entry["at"]) == new_songs.at(added_at)):
        return entry["liked_at"]
    return None


def carry(live, kept: dict) -> None:
    """Swapped songs keep the date they were first liked, not the date of the swap."""
    for isrc, item in live.liked.items():
        if item.added_at and (at := own_like(kept, item.track_id, item.added_at)):
            live.liked[isrc] = replace(item, added_at=at)


# --- markers ----------------------------------------------------------------------


def _prefix(settings) -> str:
    return f"music-sync/version-queue/{settings.workspace}/"


def _save(settings, key, marker) -> None:
    archive.put(settings, key, gzip.compress(json.dumps(marker).encode()))


def enqueue(settings, isrc: str, track_id: str, order: str = "") -> None:
    _save(
        settings, f"{_prefix(settings)}{order}{isrc}.json.gz", {"isrc": isrc, "track_id": track_id}
    )


def arrivals(settings, previous: dict | None, live, m, members, now, audit: bool) -> list[list]:
    """[ISRC, track ID] of what a sync found that has not been checked: new likes and
    curated songs, anything else new to the catalog, and once a day the recent releases
    whose album may have come out since."""
    state = load(settings)
    checked = state["checked"]
    baseline = (previous or {}).get("baseline")
    fresh = set()
    if baseline:
        before = set(baseline["liked"]) | {i for _, i in baseline["curated"]}
        fresh = (set(live.liked) | {i for _, i in members}) - before
    if not state["since"]:  # the library from before is the owner's to decide (scan)
        _remember(settings, "since", {"at": sorting._stamp(now)})
    since = max(sorting._stamp(now - RECENT), state["since"].get("at", sorting._stamp(now)))
    fresh |= {
        i for i, s in m.songs.items() if s.first_seen >= since and (i not in checked or not s.title)
    }
    if audit:
        due = sorted(
            (at, i)
            for i, at in checked.items()
            if at <= sorting._stamp(now - RECHECK)
            and i in m.songs
            and m.songs[i].release_reason == NONE
            and (m.songs[i].album_year or 0) >= now.year - 1
        )
        fresh |= {i for _, i in due[:RECHECKS]}
    held = {
        it.isrc: it.track_id for p in live.playlists.values() for it in p.items or [] if it.track_id
    }
    held.update({i: it.track_id for i, it in live.liked.items() if it.track_id})
    ids = {
        i: held.get(i) or next(iter(m.songs[i].spotify_ids if i in m.songs else []), None)
        for i in fresh
    }
    return [[i, tid] for i, tid in sorted(ids.items()) if tid]


def drain(settings, spotify, hub, now: datetime, deadline: float | None = None, ask=None) -> dict:
    """Check the marked songs. `ask(item)` files one question for the owner."""
    out = {"checked": 0, "swapped": 0, "waiting": 0}
    keys = archive.keys(settings, _prefix(settings))
    pending = archive.get(settings, archive.pending_key(settings)) if keys else None
    if pending and json.loads(gzip.decompress(pending)):
        return out | {"waiting": len(keys)}  # a sync's likes and rewrites finish first
    hub, saved = shown.route(settings, hub), None
    for key in keys:
        marker = json.loads(gzip.decompress(archive.get(settings, key)))
        if (
            out["checked"] >= PER_TICK
            or (deadline is not None and time.monotonic() > deadline)
            or marker.get("retry_at", "") > sorting._stamp(now)
            or lane.sync_running(settings, now)
        ):
            out["waiting"] += 1
            continue
        out["checked"] += 1
        if saved is None:
            rows = spotify_cache.load(settings).get("liked") or []
            saved = {(r.get("track") or r.get("item"))["id"]: r["added_at"] for r in rows}
        try:
            result = _check(settings, spotify, hub, now, marker, saved, ask)
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            log.error("version_check_failed", error_type=type(exc).__name__, http_status=status)
            if status == 429:
                out["waiting"] += 1
                break
            result = None
        except (HubError, ValueError) as exc:
            detail = exc.diagnostic if isinstance(exc, HubError) else {}
            log.error("version_check_failed", error_type=type(exc).__name__, **detail)
            result = None
        if result:
            archive.delete(settings, key)
            out["swapped"] += result == "swapped"
            continue
        attempts = marker["attempts"] = marker.get("attempts", 0) + 1
        if attempts >= MAX_ATTEMPTS:
            log.error("version_check_given_up", attempts=attempts)
            archive.delete(settings, key)
            continue
        marker["retry_at"] = sorting._stamp(now + timedelta(minutes=2 ** (attempts - 1)))
        _save(settings, key, marker)
        out["waiting"] += 1
    return out


def _check(settings, spotify, hub, now, marker, saved, ask) -> str | None:
    """ "kept" or "swapped" once done; None to try again later."""
    isrc, market = marker["isrc"], settings.spotify_market
    m = mirror.capture_mirror(hub, mirror.capture_playlists(hub), {isrc}, set())
    song = m.songs.get(isrc)
    if song is None:
        return "kept"
    pick = load(settings)["picks"].get(isrc)
    hand_set = any(
        isrc in (p.recognized_isrc, p.preferred_isrc) for p in settings.playback_preferences
    )
    old = spotify.get_track(marker["track_id"], market)
    if pick == "keep" or (not pick and (hand_set or song.resolves_capture)):
        verdict, new, reason = "keep", None, PICK
    elif pick:
        new = _playable(spotify, market, pick)
        if new is None:
            return None
        verdict, reason = "swap", ALBUM if release_type(new) in TYPES[:2] else PICK
    else:
        verdict, new = find(spotify, market, old)
        kind = release_type(new if verdict == "swap" else old)
        reason = ASK if verdict == "ask" else ALBUM if kind in TYPES[:2] else NONE
    used = new if verdict == "swap" else old
    label = {"release_type": release_type(used), "release_reason": reason}
    if verdict == "swap" and new["id"] != old["id"]:
        if not _swap(settings, spotify, hub, now, marker, song, old, new, saved, label):
            return None
    elif verdict == "ask" and ask:
        ask(question(song, old, new))
    if verdict != "swap" and not song.title and _isrc(old) == isrc:
        _name(settings, hub, now, m, old)
    hub.push("songs", [{"id": _isrc(used) or isrc, **label}])
    _remember(settings, "checked", {i: sorting._stamp(now) for i in {isrc, _isrc(used) or isrc}})
    return "swapped" if verdict == "swap" else "kept"


def _name(settings, hub, now, m, track) -> None:
    """Save the facts of a song an agent added: the sync only describes liked songs and
    songs in a playlist."""
    source_ref = f"raw/spotify-capture/{now.strftime('%Y-%m-%dT%H%M%S')}-{uuid4().hex}.json.gz"
    seen = {"source": "added_song", "resolved_track": track, "market": settings.spotify_market}
    archive.put(settings, source_ref, gzip.compress(json.dumps(seen).encode()))
    observed = metadata.observation_actions(
        m,
        Live({}, {}, {}, [mirror.item_from_raw({"track": track})]),
        now,
        source_ref=source_ref,
        market=settings.spotify_market,
    )
    hub.push("songs", [a.row for a in observed if a.kind == "upsert_song"])
    hub.push("provenance", [a.row for a in observed if a.kind == "edge"])


# --- swapping a copy ----------------------------------------------------------------


def _saved_at(spotify, market, track_id) -> str | None:
    for row in spotify.get_recent_likes(market)["items"]:
        if (row.get("track") or row.get("item") or {}).get("id") == track_id:
            return row["added_at"]
    return None


def _like(settings, spotify, marker, song, new, saved) -> bool:
    """Like the new copy and see it in the library. An attempt whose outcome is unknown is
    never repeated; the old copy then simply stays."""
    if new["id"] in saved:  # both copies were liked: the first like counts
        at = saved[new["id"]]
        dates = (at, song.liked_at, saved.get(marker["track_id"]))
        first = min(filter(None, dates), key=new_songs.at)
        if first != at:
            _remember(settings, "kept", {new["id"]: {"at": at, "liked_at": first}})
        return True
    if marker.get("liked"):
        return True
    at = _saved_at(spotify, settings.spotify_market, new["id"])
    if at is None:
        entry = load(settings)["kept"].get(new["id"])
        if entry and entry["at"] is None:
            return False
        _remember(settings, "kept", {new["id"]: {"at": None, "liked_at": song.liked_at}})
        try:
            spotify.like([new["uri"]])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:  # a definite refusal saved nothing
                _remember(settings, "kept", {new["id"]: None})
            raise
        at = _saved_at(spotify, settings.spotify_market, new["id"])
        if at is None:
            return False
    _remember(settings, "kept", {new["id"]: {"at": at, "liked_at": song.liked_at or at}})
    marker["liked"] = True
    return True


def _swap(settings, spotify, hub, now, marker, song, old, new, saved, label) -> bool:
    """Every step can be repeated, so an interrupted swap continues where it stopped.
    shortcut: what was unliked since the last hourly sync still counts as liked."""
    a, b, stamp = song.id, _isrc(new), sorting._stamp(now)
    m = mirror.capture_mirror(hub, mirror.capture_playlists(hub), {a, b}, {b})
    aliases = {f"spotify:track:{i}" for i in (old["id"], *song.spotify_ids)} - {new["uri"]}
    # Another recording enters ruled playlists by their rules; curated ones hold what is put there.
    kinds = ("curated", "smart", "inbox") if a == b else ("curated",)
    contents = {
        pid: spotify.get_playlist_items(pid, settings.spotify_market)
        for pid, isrc in sorted(m.memberships)
        if isrc == a and pid in m.playlists and m.playlists[pid].kind in kinds
    }
    uris = {
        pid: [(row.get("item") or row.get("track") or {}).get("uri") for row in rows]
        for pid, rows in contents.items()
    }
    if any(sum(u in aliases for u in held) > 1 for held in uris.values()):
        raise ValueError("a playlist holds this song more than once; the owner decides")
    source_ref = f"raw/spotify-capture/{now.strftime('%Y-%m-%dT%H%M%S')}-{uuid4().hex}.json.gz"
    before = {
        "source": "album_version",
        "resolved_track": new,
        "replaces": old,
        "playlists": contents,
        "market": settings.spotify_market,
    }
    archive.put(settings, source_ref, gzip.compress(json.dumps(before).encode()))
    if song.liked and not _like(settings, spotify, marker, song, new, saved):
        return False
    _describe(settings, hub, now, m, song, new, source_ref, label)
    for pid, held in uris.items():
        if lane.announce(settings, pid) is None:
            return False
        for uri in (u for u in held if u in aliases):
            if new["uri"] not in held:
                spotify.add_items(pid, [new["uri"]], position=held.index(uri))
            spotify.remove_items(pid, [uri])
        if a == b or (pid, b) not in m.memberships:
            row = {
                "id": f"{pid}:{b}",
                "playlist_id": pid,
                "song_id": b,
                "spotify_track_id": new["id"],
                "added_at": m.memberships[pid, a].added_at,
                "deleted_at": None,
            }
            hub.push("playlist_songs", [row])
        if a != b:
            hub.push("playlist_songs", [{"id": f"{pid}:{a}", "deleted_at": stamp}])
    if song.liked:
        ids = {old["id"], *(i for i in song.spotify_ids if i in saved)} - {new["id"]}
        spotify.unlike([f"spotify:track:{i}" for i in sorted(ids)])
    if a == b:
        if archive.get(settings, f"{sorting._prefix(settings)}{a}.json.gz"):
            sorting.enqueue(settings, a, new)
    else:
        if song.itunes_play_count:
            held = m.songs[b].itunes_play_count if b in m.songs else None
            total = song.itunes_play_count + (held or 0)
            counts = [
                {"id": a, "itunes_play_count": None},
                {"id": b, "itunes_play_count": total},
            ]
            hub.push("songs", counts)  # one request, so a repeated swap never adds twice
        hub.push("songs", [{"id": a, "liked": 0, "liked_at": None, "new_songs_left_at": stamp}])
        archive.delete(settings, f"{sorting._prefix(settings)}{a}.json.gz")
        sorting.enqueue(settings, b, new)
    log.info("version_swapped", same_recording=a == b)
    return True


def _describe(settings, hub, now, m, song, new, source_ref, label) -> None:
    """Save the album copy's facts. Another recording takes the song's place: its like date
    and when it came your way. The Shazams stay on the recording that was heard."""
    b, stamp = _isrc(new), sorting._stamp(now)
    observed = metadata.observation_actions(
        m,
        Live({}, {}, {}, [mirror.item_from_raw({"track": new})]),
        now,
        source_ref=source_ref,
        market=settings.spotify_market,
    )
    known = m.songs.get(b)
    row = {} if known else {"liked": 0, "liked_at": None, "first_seen": stamp}
    row |= {"id": b} | next((a.row for a in observed if a.kind == "upsert_song"), {})
    if song.id != b:
        if song.liked:
            dates = [d for d in (song.liked_at, known and known.liked and known.liked_at) if d]
            row |= {"liked": 1, "liked_at": min(dates, key=new_songs.at) if dates else None}
        came = [d for d in (song.shazam_last_at, song.found_at, known and known.found_at) if d]
        if came:
            row["found_at"] = max(came, key=new_songs.at)
    # The label goes along: Soma silently drops a later write its own enrichment overtook.
    hub.push("songs", [row | label])
    if known is None:
        origin = (
            "liked" if song.liked else next((p for p, i in m.memberships if i == song.id), song.id)
        )
        edge = {
            "id": f"version:{song.id}:{b}",
            "from_kind": "like" if song.liked else "playlist",
            "from_ref": origin,
            "to_kind": "songs",
            "to_ref": b,
            "rel": "imported_from",
            "asserted_by": "music-sync",
            "detail": {"created_row": 1, "album_version_of": song.id},
        }
        hub.insert_rows("provenance", [edge])
    hub.push("provenance", [a.row for a in observed if a.kind == "edge"])


# --- questions and answers --------------------------------------------------------------


def _summary(track: dict) -> dict:
    album = track.get("album") or {}
    return {
        "track_id": track["id"],
        "isrc": _isrc(track),
        "title": track.get("name"),
        "album": album.get("name"),
        "type": release_type(track),
        "year": (album.get("release_date") or "")[:4],
        "duration_ms": track.get("duration_ms"),
    }


def question(song, old: dict, new: dict) -> dict:
    a, b = _summary(old), _summary(new)

    def length(copy):
        seconds = round((copy["duration_ms"] or 0) / 1000)
        return f"{seconds // 60}:{seconds % 60:02d}"

    return {
        "id": f"version:{song.id}",
        "isrc": song.id,
        "task_title": f"Music Sync: use the album version of {a['title']}?",
        "notes": "\n".join(
            [
                f"{a['title']} by {_artist(old)}",
                f"Now: {a['album']} ({a['type']}, {length(a)})",
                f"Album version: {b['title']} on {b['album']} ({b['year']}, {length(b)})",
                f"https://open.spotify.com/track/{b['track_id']}",
                "The lengths differ by more than 2 seconds, so nothing was changed.",
                "To answer, an agent runs in the Music Sync repo: "
                f"just versions pick {song.id} {b['track_id']} (or: keep)",
            ]
        ),
    }


def decide(settings, hub, answers: dict[str, str]) -> dict:
    """The owner's answers: ISRC -> "keep" or the track ID to use, in the order to apply."""
    rows = _rows(hub, sorted(answers))
    unknown = sorted(set(answers) - rows.keys())
    bad = sorted(
        i for i, a in answers.items() if a != "keep" and not re.fullmatch(r"[A-Za-z0-9]{22}", a)
    )
    if unknown or bad:
        raise ValueError(f"unknown songs {unknown}, invalid track IDs {bad}")
    # The copy to replace, also when the chosen one is already liked beside it.
    current = {
        _isrc(t): t["id"]
        for t in (
            r.get("track") or r.get("item")
            for r in reversed(spotify_cache.load(settings).get("liked") or [])
        )
        if t["id"] != answers.get(_isrc(t))
    }
    _remember(settings, "picks", answers)
    for n, isrc in enumerate(answers):
        ids = mirror._j(rows[isrc]["spotify_ids"], [])
        track_id = current.get(isrc) or next(iter(ids), None)
        if track_id:
            enqueue(settings, isrc, track_id, order=f"pick-{n:05d}-")
    return {"queued": len(answers)}


# --- the existing library -----------------------------------------------------------------


def _scan_key(settings) -> str:
    return f"music-sync/versions/scan/{settings.workspace}.json.gz"


def report(settings) -> dict | None:
    raw = archive.get(settings, _scan_key(settings))
    return json.loads(gzip.decompress(raw)) if raw else None


def scan(
    settings,
    spotify,
    hub,
    now: datetime,
    deadline: float,
    *,
    restart=False,
    recheck=False,
    may_read=lambda: True,
) -> dict:
    """Look up every liked song that is not on an album. Reads Spotify, records the type and
    reason in Soma and keeps the proposed swaps for the owner; changes nothing in Spotify.
    `recheck` looks the proposed ones up again, after a rule changed."""
    state = None if restart else report(settings)
    if state and recheck:
        state["pending"] += [f["from"]["track_id"] for f in state["found"]]
        state["found"] = []
    if state is None:
        tracks = [
            r.get("track") or r.get("item") for r in spotify_cache.load(settings).get("liked") or []
        ]
        tracks = [t for t in tracks if _isrc(t)]
        done = [t for t in tracks if release_type(t) in TYPES[:2]]
        _note(settings, hub, now, [(t, ALBUM) for t in done])
        state = {
            "started_at": sorting._stamp(now),
            "albums": len(done),
            "pending": [t["id"] for t in tracks if release_type(t) not in TYPES[:2]],
            "found": [],
            "kept": 0,
        }
        _save(settings, _scan_key(settings), state)
    picks = load(settings)["picks"]
    notes = []

    def flush():
        _note(settings, hub, now, notes)
        notes.clear()
        _save(settings, _scan_key(settings), state)

    try:
        while state["pending"] and time.monotonic() < deadline and may_read():
            track = spotify.get_track(state["pending"][0], settings.spotify_market)
            isrc = _isrc(track)
            verdict, other = (
                ("keep", None) if isrc in picks else find(spotify, settings.spotify_market, track)
            )
            if other:
                state["found"].append(
                    {
                        "action": verdict,
                        "artist": _artist(track),
                        "from": _summary(track),
                        "to": _summary(other),
                    }
                )
                notes.append((track, ASK))
            else:
                state["kept"] += 1
                if isrc and isrc not in picks:
                    notes.append((track, ALBUM if release_type(track) in TYPES[:2] else NONE))
            state["pending"].pop(0)
            if len(notes) >= 50:
                flush()
    finally:
        flush()
    return {"pending": len(state["pending"]), "found": len(state["found"]), "kept": state["kept"]}


def _rows(hub, isrcs: list[str]) -> dict[str, dict]:
    """The live songs rows, by ISRC."""
    found = {}
    for start in range(0, len(isrcs), 200):
        for row in hub.query(
            "songs",
            ["id", "spotify_ids", "deleted_at"],
            {"column": "id", "op": "in", "value": isrcs[start : start + 200]},
        ):
            if not row.get("deleted_at"):
                found[row["id"]] = row
    return found


def _note(settings, hub, now, notes) -> None:
    by_id = {_isrc(track): (track, reason) for track, reason in notes}
    known = _rows(hub, sorted(by_id))  # a like the catalog has not taken in yet waits
    rows = [
        {"id": i, "release_type": release_type(track), "release_reason": reason}
        for i, (track, reason) in by_id.items()
        if i in known
    ]
    for start in range(0, len(rows), 200):
        hub.push("songs", rows[start : start + 200])
    if rows:
        _remember(settings, "checked", {r["id"]: sorting._stamp(now) for r in rows})
