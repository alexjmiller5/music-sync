"""Spotify through the web player's own endpoints, which the developer app's quota does
not cover. Same methods and shapes as SpotifyClient; new playlists, covers and unfollows
stay on the official API, which also takes over whenever the web route definitely
did nothing. A write whose outcome is unknown is raised, never sent again.
"""

import base64
import gzip
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import structlog

from core import alerts, archive, quota
from core.config import Settings
from core.spotify_client import SpotifyClient
from core.web_session import NotSent, SessionError, WebSession

log = structlog.get_logger()

SESSION_KEY = "music-sync/spotify-web-session.gz"
TRACKS_KEY = "music-sync/spotify-tracks.json.gz"
LIKED = "spotify:collection:tracks"
RETRY = 900  # seconds before a failed web session is tried again
BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
ALBUM_TYPES = {"EP": "single"}  # the official API has no EP type


def _gid(track_id: str) -> str:
    number = 0
    for char in track_id:
        number = number * 62 + BASE62.index(char)
    return f"{number:032x}"


def _track(track_id: str, raw: dict) -> dict:
    """The official track object, without its playability, from the player's metadata."""
    album, kind = raw.get("album") or {}, (raw.get("album") or {}).get("type")
    date = album.get("date") or {}
    parts = [date[k] for k in ("year", "month", "day") if date.get(k)]
    isrc = next((e["id"] for e in raw.get("external_id") or [] if e["type"] == "isrc"), None)
    return {
        "id": track_id,
        "uri": f"spotify:track:{track_id}",
        "name": raw["name"],
        "is_local": False,
        "external_ids": {"isrc": isrc.upper()} if isrc else {},
        "duration_ms": raw.get("duration"),
        "artists": [{"name": a["name"]} for a in raw.get("artist") or []],
        "album": {
            "name": album.get("name"),
            "album_type": ALBUM_TYPES.get(kind, kind.lower()) if kind else None,
            "release_date": "-".join(f"{p:02d}" for p in parts) or None,
            "release_date_precision": (None, "year", "month", "day")[len(parts)],
            "artists": [{"name": a.get("name")} for a in album.get("artist") or []],
            **({"ep": True} if kind == "EP" else {}),
        },
    }


def _listing(uri: str, body: dict) -> dict:
    attributes = body["attributes"]
    picture = attributes.get("picture")
    images = (
        [{"url": f"https://i.scdn.co/image/{base64.b64decode(picture).hex()}"}] if picture else []
    )
    return {
        "id": uri.removeprefix("spotify:playlist:"),
        "name": attributes["name"],
        "description": attributes.get("description", ""),
        "snapshot_id": body["revision"],
        "owner": {"id": body["ownerUsername"]},
        "images": images,
    }


def _delta(revision: str, ops: list[dict]) -> dict:
    return {
        "baseRevision": revision,
        "deltas": [{"ops": ops, "info": {"source": {"client": "WEBPLAYER"}}}],
    }


def _second(iso: str) -> str:
    """The official API truncates to whole seconds."""
    return iso[:19] + "Z"


class WebClient(SpotifyClient):
    def __init__(self, settings: Settings, session: WebSession | None = None, **kwargs):
        super().__init__(settings, **kwargs)
        self.web = session or WebSession(
            settings.spotify_sp_dc,
            settings.spotify_sp_t,
            load=self._load_session,
            save=self._save_session,
        )
        self._open: bool | None = None
        self._tracks: dict | None = None

    def _load_session(self) -> dict:
        from core import workspaces

        cipher, raw = workspaces._cipher(self._s), archive.get(self._s, SESSION_KEY)
        try:
            return json.loads(cipher.decrypt(raw)) if cipher and raw else {}
        except Exception:  # another key's session, or a damaged one: open a new one
            return {}

    def _save_session(self, state: dict) -> None:
        from core import workspaces

        if quota.web_ended(self._s):  # new cookies work again
            quota.close_web(self._s, datetime.now(timezone.utc), ended=False)
        if cipher := workspaces._cipher(self._s):
            archive.put(self._s, SESSION_KEY, cipher.encrypt(json.dumps(state).encode()))

    # which route
    def _route(self, web, official, write: bool = False):
        """`web()`, or `official()` when the web route definitely changed nothing."""
        if self._open is None:
            self._open = quota.web_open(self._s, datetime.now(timezone.utc))
        if not self._open:
            return official()
        check = "web"
        try:
            result = web()
            alerts.ok("web")
            alerts.ok("signin")
            return result
        except NotSent as exc:
            if isinstance(exc, SessionError):
                self._close(RETRY, exc.ended)
                check = "signin" if exc.ended else "web"
            reason = str(exc)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if write and (status >= 500 or status == 408):
                raise
            if status == 429:
                wait = exc.response.headers.get("Retry-After", "")
                self._close(max(RETRY, int(wait)) if wait.isdigit() else RETRY)
            reason = f"HTTP {status}"
        except (httpx.TransportError, ValueError, KeyError, TypeError) as exc:
            if write:
                raise
            reason = type(exc).__name__
        log.warning("spotify_web_fallback", reason=reason, write=write)
        alerts.fail(check, f"{reason} ({'write' if write else 'read'})")
        return official()

    def _close(self, seconds: int, ended: bool = False) -> None:
        self._open = False
        quota.close_web(
            self._s, datetime.now(timezone.utc) + timedelta(seconds=seconds), ended=ended
        )

    # reads
    def _bodies(self, ids: list[str], typed: bool = False) -> dict[str, dict]:
        """Track objects by ID. What a recording is does not change, so each is read once.
        `typed` re-reads one cached before EPs and album artists were kept.
        shortcut: a corrected ISRC or album is never seen again, delete TRACKS_KEY to re-read."""
        if self._tracks is None:
            raw = archive.get(self._s, TRACKS_KEY)
            self._tracks = json.loads(gzip.decompress(raw)) if raw else {}

        def lacks(track_id):
            album = (self._tracks.get(track_id) or {}).get("album")
            return album is None or (typed and "artists" not in album)

        missing = [i for i in dict.fromkeys(ids) if lacks(i)]
        if missing:
            self.web.ready()

            def read(track_id):
                path = f"/metadata/4/track/{_gid(track_id)}?market=from_token"
                return track_id, _track(track_id, self.web.request("GET", path))

            with ThreadPoolExecutor(8) as pool:
                self._tracks.update(pool.map(read, missing))
            archive.put(
                self._s,
                TRACKS_KEY,
                gzip.compress(json.dumps(self._tracks, sort_keys=True).encode()),
            )
        return self._tracks

    def _liked(self, offset: int, limit: int) -> dict:
        page = self.web.query(
            "fetchLibraryTracks", {"uri": LIKED, "offset": offset, "limit": limit}
        )["me"]["library"]["tracks"]
        total, rows = page["totalCount"], page["items"]
        if len(rows) != max(0, min(limit, total - offset)):
            raise ValueError("Spotify web player: incomplete liked page")
        found = []
        for row in rows:
            uri = row["track"]["_uri"]
            if not re.fullmatch(r"spotify:track:[A-Za-z0-9]{22}", uri):
                raise ValueError("Spotify web player: unidentified liked item")
            found.append((uri.split(":")[2], row))
        bodies = self._bodies([i for i, _ in found])
        return {
            "total": total,
            "offset": offset,
            "next": "more" if offset + len(rows) < total else None,
            "items": [
                {
                    "added_at": _second(row["addedAt"]["isoString"]),
                    "track": {
                        **bodies[i],
                        "is_playable": row["track"]["data"]["playability"]["playable"],
                    },
                }
                for i, row in found
            ],
        }

    def _all_liked(self) -> list[dict]:
        items, total = [], None
        while total is None or len(items) < total:
            page = self._liked(len(items), 500)
            if total not in (None, page["total"]):
                raise ValueError("Spotify web player: total changed during collection")
            total = page["total"]
            items += page["items"]
        return items

    def _items(self, playlist_id: str) -> list[dict]:
        rows, total = [], None
        while total is None or len(rows) < total:
            page = self.web.query(
                "fetchPlaylist",
                {
                    "uri": f"spotify:playlist:{playlist_id}",
                    "offset": len(rows),
                    "limit": 500,
                    "enableWatchFeedEntrypoint": False,
                },
            )["playlistV2"]["content"]
            if total not in (None, page["totalCount"]) or (
                len(page["items"]) != max(0, min(500, page["totalCount"] - len(rows)))
            ):
                raise ValueError("Spotify web player: incomplete playlist page")
            total = page["totalCount"]
            rows += page["items"]
        tracks = [row["itemV2"]["data"] for row in rows]
        if any(t.get("__typename") != "Track" for t in tracks):
            raise ValueError("Spotify web player: a playlist item is not a track")
        ids = [t["uri"].removeprefix("spotify:track:") for t in tracks]
        bodies = self._bodies(ids)
        return [
            {
                "added_at": _second(row["addedAt"]["isoString"]),
                "item": {**bodies[i], "is_playable": t["playability"]["playable"]},
            }
            for i, t, row in zip(ids, tracks, rows)
        ]

    def _library_body(self) -> dict:
        user = self.me()["id"]
        fields = "revision,length,attributes,timestamp,owner"
        body = self.web.request(
            "GET", f"/playlist/v2/user/{user}/rootlist?decorate={fields}&from=0&length=1000"
        )
        items, details = body["contents"]["items"], body["contents"]["metaItems"]
        if len(items) != body["length"] or len(details) != len(items):
            raise ValueError("Spotify web player: incomplete library")
        return body

    def _library(self) -> list[dict]:
        contents = self._library_body()["contents"]
        items, details = contents["items"], contents["metaItems"]
        return [
            _listing(item["uri"], detail)
            for item, detail in zip(items, details)
            if item["uri"].startswith("spotify:playlist:") and detail.get("revision")
        ]

    def me(self) -> dict:
        return self._route(
            lambda: {"id": self.web.query("profileAttributes", {})["me"]["profile"]["username"]},
            super().me,
        )

    def get_playlists(self) -> list[dict]:
        return self._route(self._library, super().get_playlists)

    def get_library_list(self) -> tuple[str, list[str], dict[str, dict]] | None:
        """The sidebar as one flat list with folder markers, its revision, and the name and
        owner of each playlist somebody else made. The official API knows no folders: None
        while the web route is closed."""

        def web():
            body = self._library_body()
            uris = [item["uri"] for item in body["contents"]["items"]]
            me, followed = self.me()["id"], {}
            for uri, detail in zip(uris, body["contents"]["metaItems"]):
                owner = detail.get("ownerUsername")
                if uri.startswith("spotify:playlist:") and owner != me:
                    name = (detail.get("attributes") or {}).get("name")
                    followed[uri.split(":")[2]] = {"name": name, "owner": owner}
            return body["revision"], uris, followed

        return self._route(web, lambda: None)

    def get_playlist(self, playlist_id: str) -> dict:
        return self._route(
            lambda: _listing(playlist_id, self._contents(playlist_id)),
            lambda: super(WebClient, self).get_playlist(playlist_id),
        )

    def get_cover(self, playlist_id: str) -> str | None:
        return next((i["url"] for i in self.get_playlist(playlist_id).get("images") or []), None)

    def get_playlist_items(self, playlist_id: str, market: str) -> list[dict]:
        return self._route(
            lambda: self._items(playlist_id),
            lambda: super(WebClient, self).get_playlist_items(playlist_id, market),
        )

    def get_recent_likes(self, market: str) -> dict:
        return self._route(
            lambda: self._liked(0, 50), lambda: super(WebClient, self).get_recent_likes(market)
        )

    def get_liked_page(self, market: str, offset: int) -> dict:
        return self._route(
            lambda: self._liked(offset, 50),
            lambda: super(WebClient, self).get_liked_page(market, offset),
        )

    def get_liked(self, market: str) -> list[dict]:
        return self._route(self._all_liked, lambda: super(WebClient, self).get_liked(market))

    def _one(self, track_id: str) -> dict:
        uri = f"spotify:track:{track_id}"
        playable = self.web.query("getTrack", {"uri": uri})["trackUnion"]["playability"]
        return {
            **self._bodies([track_id], typed=True)[track_id],
            "is_playable": playable["playable"],
        }

    def get_track(self, track_id: str, market: str) -> dict:
        return self._route(
            lambda: self._one(track_id), lambda: super(WebClient, self).get_track(track_id, market)
        )

    def _hits(self, q: str) -> list[str]:
        found = self.web.query(
            "assistedCurationSearch", {"term": q, "limit": 10, "numberOfTopResults": 10}
        )["searchV2"]["tracksV2"]["items"]
        return [row["item"]["data"]["uri"].removeprefix("spotify:track:") for row in found]

    def find_tracks(self, q: str, market: str) -> list[dict]:
        def web():
            ids = self._hits(q)
            bodies = self._bodies(ids, typed=True)
            return [bodies[i] for i in ids]

        return self._route(web, lambda: super(WebClient, self).find_tracks(q, market))

    def _search(self, q: str, market: str) -> list[dict]:
        def web():
            ids = self._hits(q)
            self._bodies(ids, typed=True)
            with ThreadPoolExecutor(8) as pool:
                return list(pool.map(self._one, ids))

        return self._route(web, lambda: super(WebClient, self)._search(q, market))

    # writes
    def _contents(self, playlist_id: str) -> dict:
        return self.web.request("GET", f"/playlist/v2/playlist/{playlist_id}")

    def _change(self, playlist_id: str, plan) -> str:
        """One atomic edit: `plan` turns the URIs the playlist holds now into operations.
        Spotify applies them to that revision, whatever else changes meanwhile."""
        try:
            now = self._contents(playlist_id)
            held = [item["uri"] for item in now["contents"].get("items") or []]
            if len(held) != now["length"]:
                raise ValueError("Spotify web player: incomplete playlist")
            ops, revision = plan(held), now["revision"]
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise
            raise NotSent("cannot read the playlist to edit") from exc
        except (httpx.TransportError, ValueError, KeyError, TypeError) as exc:
            raise NotSent("cannot read the playlist to edit") from exc
        if not ops:
            return revision
        return self.web.request(
            "POST",
            f"/playlist/v2/playlist/{playlist_id}/changes",
            json=_delta(revision, ops),
        )["revision"]

    def edit_library_list(self, revision: str, ops: list[dict]) -> None:
        """Folder edits against the revision just read (core/folders.py plans them)."""

        def refused():
            raise NotSent("the web player did not take the folder edit")

        def web():
            path = f"/playlist/v2/user/{self.me()['id']}/rootlist/changes"
            self.web.request("POST", path, json=_delta(revision, ops))

        self._route(web, refused, write=True)

    def _edit(self, playlist_id: str, plan, official):
        return self._route(lambda: self._change(playlist_id, plan), official, write=True)

    def add_items(self, playlist_id, uris, position=None):
        place = {"addLast": True} if position is None else {"fromIndex": position}
        add = {"kind": "ADD", "add": {**place, "items": [{"uri": uri} for uri in uris]}}
        return self._edit(
            playlist_id,
            lambda held: [add] if uris else [],
            lambda: super(WebClient, self).add_items(playlist_id, uris, position),
        )

    def remove_items(self, playlist_id, uris):
        gone = set(uris)
        return self._edit(
            playlist_id,
            lambda held: [
                {"kind": "REM", "rem": {"fromIndex": i, "length": 1}}
                for i in reversed(range(len(held)))
                if held[i] in gone
            ],
            lambda: super(WebClient, self).remove_items(playlist_id, uris),
        )

    def reorder_items(self, playlist_id, range_start, insert_before):
        move = {"fromIndex": range_start, "length": 1, "toIndex": insert_before}
        return self._edit(
            playlist_id,
            lambda held: [{"kind": "MOV", "mov": move}],
            lambda: super(WebClient, self).reorder_items(playlist_id, range_start, insert_before),
        )

    def replace_items(self, playlist_id, uris):
        def plan(held):
            clear = {"kind": "REM", "rem": {"fromIndex": 0, "length": len(held)}}
            fill = {"kind": "ADD", "add": {"fromIndex": 0, "items": [{"uri": u} for u in uris]}}
            return [clear] * bool(held) + [fill] * bool(uris)

        return self._edit(
            playlist_id, plan, lambda: super(WebClient, self).replace_items(playlist_id, uris)
        )

    def _describe(self, playlist_id, values, official):
        op = {
            "kind": "UPDATE_LIST_ATTRIBUTES",
            "updateListAttributes": {"newAttributes": {"values": values}},
        }
        self._edit(playlist_id, lambda held: [op], official)

    def rename_playlist(self, playlist_id, name):
        self._describe(
            playlist_id,
            {"name": name},
            lambda: super(WebClient, self).rename_playlist(playlist_id, name),
        )

    def set_description(self, playlist_id, text):
        self._describe(
            playlist_id,
            {"description": text[:300]},
            lambda: super(WebClient, self).set_description(playlist_id, text),
        )

    def like(self, uris):
        self._save(
            "addToLibrary",
            {"libraryItemUris": uris, "interactionId": None},
            lambda: super(WebClient, self).like(uris),
        )

    def unlike(self, uris):
        self._save(
            "removeFromLibrary",
            {"libraryItemUris": uris},
            lambda: super(WebClient, self).unlike(uris),
        )

    def _save(self, operation, variables, official):
        self._route(lambda: self.web.query(operation, variables) and None, official, write=True)
