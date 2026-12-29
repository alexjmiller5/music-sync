"""POST /capture: resolve a Shazam result on Spotify, add it to the inbox, record the edge."""

import gzip
from dataclasses import replace
import json
import re
from uuid import uuid4
from datetime import datetime, timezone

import httpx

from core import archive, curation, lane, metadata, new_songs, recognition, shown, sorting
from core import versions
from core import mirror as mirror_mod
from core.config import Settings
from core.model import Live, LiveItem

_PUNCT = re.compile(r"[^\w\s]")


def _exact_norm(s: str) -> str:
    return " ".join(_PUNCT.sub("", s or "").casefold().split())


def best_match(title: str, artist: str, tracks: list[dict]) -> dict | None:
    title, artist = _exact_norm(title), _exact_norm(artist)
    matches = []
    for tr in tracks:
        names = [_exact_norm(x.get("name", "")) for x in tr.get("artists") or []]
        if _exact_norm(tr.get("name", "")) == title and artist in names:
            matches.append(tr)
    # Search rank cannot choose between distinct recordings with the same labels.
    if len({(tr.get("external_ids") or {}).get("isrc") for tr in matches}) > 1:
        return None
    return matches[0] if matches else None


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def picked_song(payload: dict, settings: Settings, hub=None) -> dict | None:
    """The one live songs row whose resolves_capture names this capture: the version
    someone picked for it when Spotify had no exact match (see core/new_songs.py)."""
    capture_id = payload.get("capture_id")
    if not capture_id:
        return None
    if hub is None:
        from core.hub import Hub

        hub = Hub(settings.soma_hub_url, settings.soma_hub_token)
    rows = [
        r
        for r in hub.pull(
            "songs",
            ["id", "spotify_ids", "resolves_capture", "deleted_at"],
            where={"resolves_capture": capture_id},
        )
        if not r.get("deleted_at")
    ]
    return rows[0] if len(rows) == 1 else None


def resolve_track(payload: dict, spotify, settings: Settings, hub=None) -> dict | None:
    title, artist = (payload.get("title") or "").strip(), (payload.get("artist") or "").strip()
    if not title or not artist:
        return None
    if spotify is None:
        from core.spotify_client import connect

        spotify = connect(settings)
    if row := picked_song(payload, settings, hub):
        ids = row.get("spotify_ids")
        ids = json.loads(ids) if isinstance(ids, str) else ids or []
        if ids:
            track = spotify.get_track(ids[0], settings.spotify_market)
            resolved = mirror_mod.item_from_raw({"track": track})
            # Only the recording the row names: a pick for another ISRC is refused.
            if resolved.isrc == row["id"] and resolved.track_id and resolved.uri:
                return track
    if isrc := payload.get("isrc"):
        track = next(
            (
                track
                for track in spotify.search_isrc(isrc, settings.spotify_market)
                if (track.get("external_ids") or {}).get("isrc") == isrc
            ),
            None,
        )
    else:
        track = best_match(
            title, artist, spotify.search_track(title, artist, settings.spotify_market)
        )
    if track is None:
        return None
    resolved = mirror_mod.item_from_raw({"track": track})
    if not (resolved.isrc and resolved.track_id and resolved.uri):
        return None
    return versions.prefer(settings, spotify, track)


def capture(
    payload: dict,
    spotify,
    hub,
    settings: Settings,
    now: datetime,
    resolved_track: dict | None = None,
    record_outcome=None,
    client_id: str | None = None,
    use_cache: bool = True,
    liked_at: str | None = None,
    like_source_ref: str | None = None,
    like_locator: str | None = None,
) -> dict:
    """Queue delivery reads only inbox context on bounded-query hubs; older hubs
    retain the incremental mirror path without writing the shared worker cache."""
    title, artist = (payload.get("title") or "").strip(), (payload.get("artist") or "").strip()
    if not title or not artist:
        return {"ok": False, "message": "title and artist required", "isrc": None}
    recognition.validate_time(payload.get("recognized_at"))
    recognition.validate_time(liked_at)
    own_like = None
    if liked_at and resolved_track:
        from core import quick_likes

        retained = quick_likes.pending(settings) or {}
        own_like = next(
            (
                e
                for e in retained.get("events", [])
                if not e.get("done")
                and e["item"]["track"]["id"] == resolved_track.get("id")
                and new_songs.at(e["item"]["added_at"]) == new_songs.at(liked_at)
            ),
            None,
        )
    if lane.held(settings):
        return {
            "ok": False,
            "message": "Pending recovery; retry after the original operation completes",
            "isrc": None,
        }
    from core.hub import Hub, with_read_retries
    from core.spotify_client import connect

    spotify = spotify or connect(settings)
    hub = shown.route(
        settings, hub or with_read_retries(Hub(settings.soma_hub_url, settings.soma_hub_token))
    )
    song_columns = metadata.require_observed_contract(hub)
    tr = (
        resolved_track
        if resolved_track is not None
        else resolve_track(payload, spotify, settings, hub)
    )
    if not tr:
        return {
            "ok": False,
            "message": f"Could not find {title} by {artist} on Spotify",
            "isrc": None,
        }
    resolved = mirror_mod.item_from_raw({"track": tr})
    isrc = resolved.isrc
    if not isrc:
        return {"ok": False, "message": f"{title} by {artist} has no ISRC on Spotify", "isrc": None}
    scoped = not use_cache and getattr(hub, "supports_queries", lambda: False)()
    if scoped:
        playlists = mirror_mod.capture_playlists(hub)
        m = mirror_mod._from_rows({"songs": [], "playlists": playlists, "playlist_songs": []}, [])
    else:
        cache = mirror_mod.load_cache(settings)
        m = mirror_mod.load_mirror(
            hub,
            cache=cache,
            checkpoint=(lambda: mirror_mod.save_cache(settings, cache)) if use_cache else None,
        )
    inbox = next((p for p in m.playlists.values() if p.kind == "inbox"), None)
    if not inbox:
        return {"ok": False, "message": "no inbox playlist in soma", "isrc": isrc}
    prior = getattr(record_outcome, "prior", "unknown")
    try:
        raw_items = spotify.get_playlist_items(inbox.id, settings.spotify_market)
        observed_items = [mirror_mod.item_from_raw(r) for r in raw_items]
    except httpx.HTTPStatusError as exc:
        # Playlist reads and adds have separate limits. While reads are blocked the catalog
        # stands in for the playlist, unless an earlier add may already have landed.
        if exc.response.status_code != 429 or not scoped or prior == "unknown":
            raise
        raw_items, observed_items = None, _catalog_inbox(hub, inbox.id)
    if scoped:
        m = mirror_mod.capture_mirror(
            hub, playlists, {isrc, *(it.isrc for it in observed_items if it.isrc)}, {isrc}
        )
    known = m.songs.get(isrc)
    like_uri = {}
    if (
        resolved.playable is True
        and client_id
        and not liked_at
        and settings.shazam_auto_like_since
        and not (known and known.liked)
        and not curation.unliked_before(settings, isrc, known is not None)
    ):
        like_uri = {"new_like_uri": tr["uri"]}
    mirror_mod.validate_recording_aliases([resolved, *observed_items])
    matches = [it for it in observed_items if it.isrc == isrc]
    existing = matches[0] if matches else None
    if existing is None and raw_items is None and prior == "added":
        existing = resolved  # acknowledged earlier; the catalog write did not finish
    if existing is not None and record_outcome:
        record_outcome("added", **like_uri)
    source_ref = f"raw/spotify-capture/{now.strftime('%Y-%m-%dT%H%M%S')}-{uuid4().hex}.json.gz"
    archive.put(
        settings,
        source_ref,
        gzip.compress(
            json.dumps(
                {
                    "playlist_id": inbox.id,
                    "items": raw_items,
                    "resolved_track": tr,
                    "capture": {
                        key: payload[key]
                        for key in (
                            "capture_id",
                            "title",
                            "artist",
                            "apple_music_id",
                            "shazam_url",
                            "isrc",
                            "recognized_at",
                        )
                        if key in payload
                    },
                    "received_at": _iso(now),
                    **(
                        {
                            "source": "spotify_like",
                            "liked_at": liked_at,
                            "source_ref": like_source_ref,
                            "source_archive": like_source_ref or source_ref,
                            "source_locator": like_locator,
                        }
                        if liked_at
                        else {}
                    ),
                    "market": settings.spotify_market,
                }
            ).encode()
        ),
    )
    observations = metadata.observation_actions(
        m,
        # The sync observes the rest of New songs; here only one the catalog has no song for,
        # because this delivery may push it out of the playlist.
        Live(
            {},
            {},
            {},
            [
                resolved,
                *(
                    it
                    for it in observed_items
                    if it.observed and (not scoped or it.isrc == isrc or it.isrc not in m.songs)
                ),
            ],
        ),
        now,
        source_ref=source_ref,
        market=settings.spotify_market,
    )
    if liked_at:
        event_edge, event = None, {"received_at": liked_at}
    else:
        event_edge, event = recognition.retain_event(
            settings, payload, now, source_ref, isrc, client_id
        )
    now_s = _iso(now)

    curated_at = new_songs.first_curated(
        [*m.memberships.values(), *m.deleted_memberships],
        {pid: p.kind for pid, p in m.playlists.items()},
    )

    def came(it):
        # New songs is newest first by when a song came your way (core/new_songs.py);
        # a song the catalog has no time for yet stands at its Spotify add time.
        song = m.songs.get(it.isrc)
        return (song and new_songs.came_at(song, curated_at.get(it.isrc))) or it.added_at or now_s

    if liked_at:
        liked_at = (
            new_songs.at(liked_at)
            .astimezone(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        if (
            known
            and known.liked_at
            and new_songs.at(known.liked_at) >= new_songs.at(liked_at)
            and (not own_like or own_like.get("outcome") not in {"not_added", "unknown", "added"})
        ):
            return {"ok": True, "isrc": isrc, "skipped": "already_observed"}
        if curated_at.get(isrc) and new_songs.at(curated_at[isrc]) <= new_songs.at(liked_at):
            hub.push("songs", [{"id": isrc, "liked": 1, "liked_at": liked_at}])
            sorting.enqueue(settings, isrc, tr)
            versions.enqueue(settings, isrc, tr["id"])
            return {"ok": True, "isrc": isrc, "skipped": "curated_like"}
    if liked_at:
        # A like moves only a song with no Shazam or find of its own (core/new_songs.py).
        heard = (
            known
            and new_songs.came_at(replace(known, liked=1, liked_at=liked_at), curated_at.get(isrc))
        ) or liked_at
    else:
        heard = max(
            (
                t
                for t in (
                    event.get("recognized_at") or event["received_at"],
                    known and known.shazam_last_at,
                    known and known.found_at,
                )
                if t
            ),
            key=new_songs.at,
        )
    # Soma holds the facts: the song and its Shazam are saved before Spotify is asked
    # for anything, so a Spotify failure loses neither. Playlist membership follows the add.
    if liked_at and record_outcome and prior == "not_added":
        # Marks this like as begun, so a retry is not mistaken for one the sync observed.
        record_outcome("not_added")
    created = isrc not in m.songs
    song_rows = []
    for a in observations:
        if a.kind == "upsert_song":
            row = a.row
            if a.isrc not in m.songs:
                row = {"liked": 0, "liked_at": None, "first_seen": now_s, **row}
            song_rows.append(row)
    # The visible Shazam summary is recomputed from every retained event, so a
    # retried capture with the same identity never counts twice.
    # Written only once the catalog carries the summary columns.
    if not liked_at and set(recognition.PROJECTION) <= song_columns:
        shazam = recognition.song_projection(settings, hub, isrc, event_edge, event)
        for row in song_rows:
            if row["id"] == isrc:
                row.update(shazam)
                break
        else:
            base = {} if isrc in m.songs else {"liked": 0, "liked_at": None, "first_seen": now_s}
            song_rows.append({**base, **shazam})
    if liked_at:
        target = next((r for r in song_rows if r["id"] == isrc), None)
        if target is None:
            target = {"id": isrc}
            song_rows.append(target)
        target.update(liked=1, liked_at=liked_at)
    if song_rows:
        hub.push("songs", song_rows)
    if event_edge is not None:
        hub.insert_rows("provenance", [event_edge])
    ref = str(payload.get("apple_music_id") or isrc)
    edge = {
        "id": f"spotify-like:{payload['capture_id']}:{isrc}"
        if liked_at
        else f"shazam:{ref}:{isrc}",
        "from_kind": "like" if liked_at else "shazam",
        "from_ref": "liked" if liked_at else ref,
        "to_kind": "songs",
        "to_ref": isrc,
        "rel": "imported_from",
        "asserted_by": "music-sync",
        "detail": {
            "created_row": 1 if created else 0,
            **(
                {
                    "liked_at": liked_at,
                    "source_archive": like_source_ref or source_ref,
                    "source_locator": like_locator,
                    "capture_archive": source_ref,
                }
                if liked_at
                else {"shazam_url": payload.get("shazam_url")}
            ),
        },
    }
    if created:
        hub.push("provenance", [edge, *(a.row for a in observations if a.kind == "edge")])
    else:
        # A retry or a repeat Shazam never rewrites who brought the song into the catalog.
        hub.insert_rows("provenance", [edge])
        hub.push("provenance", [a.row for a in observations if a.kind == "edge"])
    if existing is None:
        if lane.announce(settings, inbox.id) is None:
            return {"ok": False, "message": "Pending recovery; a sync just started", "isrc": None}
        if record_outcome:
            record_outcome("unknown")  # durable before the request can reach Spotify
        position = sum(
            1 for it in observed_items if it.isrc and new_songs.at(came(it)) > new_songs.at(heard)
        )
        spotify.add_items(inbox.id, [tr["uri"]], position=position)
    if record_outcome:
        record_outcome("added", **like_uri)  # acknowledgement or observed inbox membership
    if len(matches) < 2:
        hub.push(
            "playlist_songs",
            [
                {
                    "id": f"{inbox.id}:{isrc}",
                    "playlist_id": inbox.id,
                    "song_id": isrc,
                    "spotify_track_id": existing.track_id if existing else tr["id"],
                    "added_at": existing.added_at if existing else now_s,
                    "deleted_at": None,
                },
            ],
        )
    sorting.enqueue(settings, isrc, tr)
    versions.enqueue(settings, isrc, tr["id"])
    if use_cache:
        mirror_mod.save_cache(settings, cache)
    message = "is already in" if existing else "added to"
    done = {"ok": True, "message": f"{title} by {artist} {message} new songs", "isrc": isrc}
    if raw_items is None:
        return done  # the next sync trims
    try:
        items = [
            mirror_mod.item_from_raw(i)
            for i in spotify.get_playlist_items(inbox.id, settings.spotify_market)
        ]
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 429:
            raise
        return done
    mirror_mod.validate_recording_aliases(items)
    newest = sorted(
        (i for i in items if i.isrc),
        key=lambda i: new_songs.at(heard if i.isrc == isrc else came(i)),
        reverse=True,
    )
    extra = newest[settings.inbox_cap :]
    identities = [item.isrc for item in items if item.isrc]
    # Only recordings the catalog already holds in the inbox (or this capture) are
    # evicted; a hand-added song waits until reconciliation imports its history.
    cataloged = {i for (pid, i) in m.memberships if pid == inbox.id} | {isrc}
    extra = [i for i in extra if i.isrc in cataloged]
    if extra and len(set(identities)) == len(identities):
        spotify.remove_items(inbox.id, [i.uri for i in extra])
        hub.push(
            "playlist_songs", [{"id": f"{inbox.id}:{i.isrc}", "deleted_at": now_s} for i in extra]
        )
        # Leaving New songs is a fact about the song: it stays out until it comes again.
        hub.push("songs", [{"id": i.isrc, "new_songs_left_at": now_s} for i in extra])
    return done


def _catalog_inbox(hub, pid: str) -> list[LiveItem]:
    return [
        LiveItem(
            row["song_id"],
            row["spotify_track_id"],
            f"spotify:track:{row['spotify_track_id']}",
            row["added_at"],
            None,
            False,
            None,
            [],
            observed=False,
        )
        for row in hub.query(
            "playlist_songs",
            mirror_mod.MEMBER_COLS,
            {"column": "playlist_id", "op": "in", "value": [pid]},
        )
        if not row.get("deleted_at")
    ]
