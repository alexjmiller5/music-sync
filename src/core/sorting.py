"""Put one new song into every smart playlist it matches, seconds after it arrives.

Capture leaves a marker per song; this looks up its genres and year, evaluates the
same rules reconcile uses, and adds it at the top of each match. Reconcile still
settles exact positions, removals and anything this could not decide.
"""

import gzip
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import structlog

from core import archive, lane, mirror, rules, shown
from core.hub import HubError

log = structlog.get_logger()
LOOKUPS = {"deezer_genres_any", "genre_any", "mb_tags_any", "first_year"}
MAX_ATTEMPTS = 8  # about two hours; reconcile sorts whatever is left


def _prefix(settings) -> str:
    return f"music-sync/sort-queue/{settings.workspace}/"


def _save(settings, key, marker) -> None:
    archive.put(settings, key, gzip.compress(json.dumps(marker).encode()))


def enqueue(settings, isrc: str, track: dict) -> None:
    _save(settings, f"{_prefix(settings)}{isrc}.json.gz", {"isrc": isrc, "track": track})


def _stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def reads(rule: dict, smart: dict[str, dict], keys: set[str]) -> bool:
    """Whether a rule, or one it references, uses any of these keys. Runs after
    evaluation, which has already refused reference cycles."""
    refs = [*rule.get("matches_rule_ids_any", []), *rule.get("not_matches_rule_ids", [])]
    return bool(rule.keys() & keys) or any(
        reads(smart[ref], smart, keys) for ref in refs if ref in smart
    )


def drain(settings, spotify, hub, now: datetime, deadline: float | None = None) -> dict:
    out, hub = {"sorted": 0, "waiting": 0}, shown.route(settings, hub)
    for key in archive.keys(settings, _prefix(settings)):
        marker = json.loads(gzip.decompress(archive.get(settings, key)))
        if (deadline is not None and time.monotonic() > deadline) or marker.get(
            "retry_at", ""
        ) > _stamp(now):
            out["waiting"] += 1
            continue
        try:
            done = _sort(settings, spotify, hub, now, key, marker)
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if status == 429:
                out["waiting"] += 1
                break  # adds are blocked; every marker keeps its place
            log.error("sort_failed", error_type=type(exc).__name__, http_status=status)
            done = False
        except HubError as exc:
            log.error("sort_failed", error_type=type(exc).__name__, **exc.diagnostic)
            done = False
        if done:
            archive.delete(settings, key)
            out["sorted"] += 1
        else:
            attempts = marker["attempts"] = marker.get("attempts", 0) + 1
            if attempts >= MAX_ATTEMPTS:
                log.warning("sort_left_to_reconcile", attempts=attempts)
                archive.delete(settings, key)
                continue
            marker["retry_at"] = _stamp(now + timedelta(minutes=2 ** (attempts - 1)))
            _save(settings, key, marker)
            out["waiting"] += 1
    return out


def _sort(settings, spotify, hub, now, key, marker) -> bool:
    """True once every matching playlist that can be decided holds the song."""
    isrc, track = marker["isrc"], marker["track"]
    try:
        complete = not hub.derive("songs", [isrc])["failed"]
    except HubError:
        complete = False
    m = mirror.capture_mirror(hub, mirror.capture_playlists(hub), {isrc})
    if isrc not in m.songs:
        return True
    m.captures = {
        (isrc, edge["from_kind"])
        for edge in hub.pull_many(
            "provenance",
            mirror.PROV_COLS,
            "to_ref",
            [isrc],
            {"to_kind": "songs", "rel": "imported_from"},
        )
        if not edge.get("deleted_at")
    }
    errors: dict[str, str] = {}
    matches = rules.evaluate(m, {p.name: p.id for p in m.playlists.values()}, errors)
    smart = {p.id: p.rule for p in m.playlists.values() if p.kind == "smart" and p.rule}
    projected = {
        pair.playlist_id
        for pair in settings.playback_preferences
        if isrc in (pair.recognized_isrc, pair.preferred_isrc)
    }
    for pid, songs in sorted(matches.items()):
        p = m.playlists[pid]
        if (
            isrc not in songs
            or (pid, isrc) in m.memberships
            or pid in projected
            or pid in marker.get("tried", [])
            or (p.pinned == 0 and p.expires_at and p.expires_at < _stamp(now))
            or (not complete and reads(p.rule, smart, LOOKUPS))
            # One song cannot tell its rank among all the others; the sync places it.
            or reads(p.rule, smart, {"most_played"})
        ):
            continue
        removed = []
        if limit := p.rule.get("latest_likes"):
            newer, removed = _capped(hub, pid, m.songs[isrc], limit)
            if newer >= limit:
                continue  # an older like heard again
        edit = lane.announce(settings, pid)
        if edit is None:
            return False
        # An attempt whose outcome is unknown is never repeated: reconcile sees what happened.
        marker["tried"] = [*marker.get("tried", []), pid]
        _save(settings, key, marker)
        try:
            snapshot = spotify.add_items(pid, [track["uri"]], position=0)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:  # a definite refusal added nothing
                marker["tried"].remove(pid)
                _save(settings, key, marker)
            raise
        stamp = _stamp(now)
        gone = [f"spotify:track:{row['spotify_track_id']}" for row in removed]
        if gone:
            snapshot = spotify.remove_items(pid, gone)
        hub.push(
            "playlist_songs",
            [
                {
                    "id": f"{pid}:{isrc}",
                    "playlist_id": pid,
                    "song_id": isrc,
                    "spotify_track_id": track["id"],
                    "added_at": stamp,
                    "deleted_at": None,
                }
            ],
        )
        hub.push("playlist_songs", [{"id": row["id"], "deleted_at": stamp} for row in removed])
        lane.finish(
            settings,
            edit,
            pid,
            {"added_at": stamp, "item": track},
            gone,
            snapshot,
        )
        log.info("song_sorted", playlist_id=pid)
    return complete


def _capped(hub, pid: str, song, limit: int) -> tuple[int, list[dict]]:
    """For a capped latest-likes playlist: how many members were liked after this song,
    and the memberships it pushes past the cap."""
    rows = [
        row
        for row in hub.query(
            "playlist_songs",
            mirror.MEMBER_COLS,
            {"column": "playlist_id", "op": "in", "value": [pid]},
        )
        if not row.get("deleted_at") and row["song_id"] != song.id
    ]
    ids, liked = [row["song_id"] for row in rows], {}
    for start in range(0, len(ids), 200):
        for row in hub.query(
            "songs",
            ["id", "liked_at"],
            {"column": "id", "op": "in", "value": ids[start : start + 200]},
        ):
            liked[row["id"]] = row["liked_at"] or ""
    rows.sort(key=lambda row: (liked.get(row["song_id"], ""), row["song_id"]), reverse=True)
    newer = sum(liked.get(row["song_id"], "") > (song.liked_at or "") for row in rows)
    return newer, rows[limit - 1 :]
