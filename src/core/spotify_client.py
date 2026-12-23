"""Thin Spotify Web API client for the post-2026-02 Development Mode endpoint
set (plain Python, no Modal imports). No batch endpoints; search limit 10;
Save to Library takes uris as a QUERY parameter.

Token refresh, 401 refresh-retry, 429 Retry-After, and next-url pagination
are unit-tested with mocks.
"""

import base64
import re
import time
from urllib.parse import urlsplit

import httpx
import structlog

from core import quota
from core.config import Settings

log = structlog.get_logger()

TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com"
ITEM_FIELDS = (
    "next,total,offset,items(added_at,item(id,uri,name,is_local,is_playable,external_ids,"
    "duration_ms,linked_from(id),artists(name),album(name,album_type,release_date,release_date_precision)))"
)
MAX_429_RETRIES = 5
# A throttled Spotify can ask for minutes or hours; the single worker must not
# sleep that long with every other caller queued behind it. Longer waits fail
# fast and reach clients as 503 + Retry-After so they back off instead.
MAX_429_WAIT = 30.0


class SpotifyAuthError(RuntimeError):
    """The refresh token is dead (invalid_grant). Re-mint with scripts/spotify_auth.py."""


def connect(settings: Settings, role: str = "live", **kwargs) -> "SpotifyClient":
    """A client that respects and records each app's Spotify limits (core/quota.py).

    With two apps the live lane prefers the first and the sync the second, so background
    reads do not spend what Shazams and likes need; either takes over when one is blocked.
    """
    budget = settings.sync_daily_requests if role == "sync" else None
    clients = []
    for app in filter(None, (settings, settings.second_app())):
        client = SpotifyClient(app, **kwargs)
        client.quota = quota.Quota(app, role, budget)
        clients.append(client)
    if role == "sync":
        clients.reverse()
    if len(clients) == 2:
        clients[0].spare = clients[1]
    return clients[0]


class SpotifyClient:
    quota = None
    # The other developer app, for requests this one may not send now.
    spare = None

    def __init__(
        self,
        settings: Settings,
        http: httpx.Client | None = None,
        *,
        max_429_retries=MAX_429_RETRIES,
    ):
        self._max_429_retries = max_429_retries
        self._s = settings
        self._http = http or httpx.Client(timeout=30)
        self._token: str | None = None

    def _refresh_token(self) -> None:
        resp = self._http.post(
            TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": self._s.spotify_refresh_token},
            auth=(self._s.spotify_client_id, self._s.spotify_client_secret),
        )
        if resp.status_code == 400 and "invalid_grant" in resp.text:
            raise SpotifyAuthError(f"invalid_grant: {resp.json().get('error_description', '')}")
        if resp.status_code == 429 and self.quota:
            self.quota.limited(resp)
        resp.raise_for_status()
        self._token = resp.json()["access_token"]

    def _stands_aside(self, exc: httpx.HTTPStatusError | SpotifyAuthError) -> bool:
        """Spotify definitely did not act, and the other app may be allowed to."""
        if isinstance(exc, httpx.HTTPStatusError):
            if exc.response.status_code == 429:
                return True
            refused = exc.request.url.host == "accounts.spotify.com" or (
                exc.response.status_code == 403
                and re.search("registered|premium", exc.response.text, re.I)
            )
            if not refused or exc.response.status_code >= 500:
                return False
        # The first app's own trouble is reported, never hidden behind the second.
        if not self._s.spotify_app:
            return False
        log.warning("spotify_second_app_refused")
        self.quota.refused()
        return True

    def _request(self, method: str, url: str, headers: dict | None = None, **kwargs):
        try:
            return self._send(method, url, headers, **kwargs)
        except (httpx.HTTPStatusError, SpotifyAuthError) as exc:
            if self.spare is None or not self._stands_aside(exc):
                raise
            first = exc
        try:
            return self.spare._send(method, url, headers, **kwargs)
        except (httpx.HTTPStatusError, SpotifyAuthError) as exc:
            if not self.spare._stands_aside(exc):
                raise
            # Both are closed: report the limit that ends first.
            limits = [
                e
                for e in (first, exc)
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429
            ]
            raise min(limits, key=lambda e: float(e.response.headers.get("Retry-After", "1")))

    def _send(self, method: str, url: str, headers: dict | None = None, **kwargs):
        refreshed = False
        consecutive_429s = 0
        while True:
            if self.quota:
                self.quota.before(method, url)
            if self._token is None:
                self._refresh_token()
            resp = self._http.request(
                method,
                url,
                headers={**(headers or {}), "Authorization": f"Bearer {self._token}"},
                **kwargs,
            )
            if resp.status_code == 401 and not refreshed:
                self._refresh_token()
                refreshed = True
                consecutive_429s = 0
                continue
            if resp.status_code == 429:
                consecutive_429s += 1
                wait = float(resp.headers.get("Retry-After", "1"))
                log.warning(
                    "spotify_rate_limited",
                    retry_after=wait,
                    blocked=quota.blocked(resp),
                    endpoint=quota.bucket(method, resp.request.url.path),
                )
                if consecutive_429s > self._max_429_retries or wait > MAX_429_WAIT:
                    if self.quota:
                        self.quota.limited(resp)
                    resp.raise_for_status()
                time.sleep(wait)
                continue
            consecutive_429s = 0
            resp.raise_for_status()
            return resp.json() if resp.content else {}

    def _get(self, url: str, params: dict | None = None):
        return self._request("GET", url, params=params)

    def _paginate(self, url: str, params: dict, *, page_key: str | None = None) -> list[dict]:
        items, body = [], self._get(url, params)
        origin = urlsplit(url)
        seen = {url}
        expected_total = None
        while True:
            if page_key and isinstance(body, dict):
                body = body.get(page_key)
            if (
                not isinstance(body, dict)
                or not isinstance(body.get("items"), list)
                or any(not isinstance(item, dict) for item in body["items"])
                or "next" not in body
                or type(body.get("total")) is not int
                or body["total"] < 0
            ):
                raise ValueError("Spotify pagination: incomplete page")
            if expected_total is None:
                expected_total = body["total"]
            if body["total"] != expected_total:
                raise ValueError("Spotify pagination: total changed during collection")
            if "offset" in body and (
                type(body["offset"]) is not int or body["offset"] != len(items)
            ):
                raise ValueError("Spotify pagination: unexpected offset")
            items.extend(body["items"])
            next_url = body["next"]
            if next_url is None:
                if len(items) != expected_total:
                    raise ValueError("Spotify pagination: incomplete total")
                return items
            if not isinstance(next_url, str) or not next_url or next_url in seen:
                raise ValueError("Spotify pagination: invalid or repeated next URL")
            target = urlsplit(next_url)
            if (
                (target.scheme, target.netloc, target.path)
                != (origin.scheme, origin.netloc, origin.path)
                or target.fragment
                or not body["items"]
                or len(items) >= expected_total
            ):
                raise ValueError("Spotify pagination: invalid continuation")
            seen.add(next_url)
            body = self._get(next_url)

    # reads
    def me(self) -> dict:
        return self._get(f"{API}/v1/me")

    def get_playlists(self) -> list[dict]:
        return self._paginate(f"{API}/v1/me/playlists", {"limit": 50})

    def get_playlist(self, playlist_id: str) -> dict:
        return self._get(f"{API}/v1/playlists/{playlist_id}")

    def get_playlist_items(self, playlist_id: str, market: str) -> list[dict]:
        return self._paginate(
            f"{API}/v1/playlists/{playlist_id}/items",
            {"limit": 50, "market": market, "fields": ITEM_FIELDS},
        )

    def get_recent_likes(self, market: str) -> dict:
        """One partial page; callers must never interpret absence as an unlike."""
        return self._get(f"{API}/v1/me/tracks", {"limit": 50, "offset": 0, "market": market})

    def get_liked_page(self, market: str, offset: int) -> dict:
        """One page of liked songs, newest first; only a complete collection proves absence."""
        body = self._get(f"{API}/v1/me/tracks", {"limit": 50, "offset": offset, "market": market})
        total, items = body.get("total"), body.get("items")
        if (
            type(total) is not int
            or not isinstance(items, list)
            or body.get("offset") != offset
            or len(items) != max(0, min(50, total - offset))
            or any(not (row.get("track") or {}).get("id") for row in items)
        ):
            raise ValueError("Spotify pagination: incomplete liked page")
        return body

    def get_liked(self, market: str) -> list[dict]:
        items = self._paginate(f"{API}/v1/me/tracks", {"limit": 50, "market": market})
        for item in items:
            track = item.get("track")
            if (
                not isinstance(track, dict)
                or not isinstance(track.get("id"), str)
                or not track["id"]
            ):
                raise ValueError("Spotify pagination: unidentified liked item")
        return items

    def get_followed_artists(self) -> list[dict]:
        rows = self._paginate(
            f"{API}/v1/me/following", {"type": "artist", "limit": 50}, page_key="artists"
        )
        ids = [row.get("id") for row in rows]
        if any(not isinstance(id, str) or not id for id in ids) or len(set(ids)) != len(ids):
            raise ValueError("Spotify pagination: invalid or repeated followed artist identity")
        return rows

    def get_track(self, track_id: str, market: str) -> dict:
        return self._get(f"{API}/v1/tracks/{track_id}", {"market": market})

    def _search(self, q: str, market: str) -> list[dict]:
        body = self._get(
            f"{API}/v1/search", {"q": q, "type": "track", "limit": 10, "market": market}
        )
        return ((body.get("tracks") or {}).get("items")) or []

    def search_isrc(self, isrc: str, market: str) -> list[dict]:
        return self._search(f"isrc:{isrc}", market)

    def search_track(self, title: str, artist: str, market: str) -> list[dict]:
        return self._search(f"track:{title} artist:{artist}", market)

    # writes
    def add_items(
        self, playlist_id: str, uris: list[str], position: int | None = None
    ) -> str | None:
        snapshot = None
        for i in range(0, len(uris), 100):
            body = {"uris": uris[i : i + 100]}
            if position is not None:
                body["position"] = position + i
            snapshot = self._request(
                "POST", f"{API}/v1/playlists/{playlist_id}/items", json=body
            ).get("snapshot_id")
        return snapshot

    def remove_items(self, playlist_id: str, uris: list[str]) -> str | None:
        """Removes EVERY occurrence of each URI; Spotify no longer accepts positions."""
        snapshot = None
        for i in range(0, len(uris), 100):
            snapshot = self._request(
                "DELETE",
                f"{API}/v1/playlists/{playlist_id}/items",
                json={"items": [{"uri": uri} for uri in uris[i : i + 100]]},
            ).get("snapshot_id")
        return snapshot

    def reorder_items(self, playlist_id: str, range_start: int, insert_before: int) -> str | None:
        """Moves the one item at range_start to insert_before (positions before the move)."""
        return self._request(
            "PUT",
            f"{API}/v1/playlists/{playlist_id}/items",
            json={"range_start": range_start, "insert_before": insert_before, "range_length": 1},
        ).get("snapshot_id")

    def replace_items(self, playlist_id: str, uris: list[str]) -> str | None:
        """Replaces the playlist's whole contents with these URIs, in order: one write of
        the first 100, then the rest added at their positions 100 at a time. Interrupted,
        the playlist holds a prefix of `uris`."""
        snapshot = self._request(
            "PUT", f"{API}/v1/playlists/{playlist_id}/items", json={"uris": uris[:100]}
        ).get("snapshot_id")
        return self.add_items(playlist_id, uris[100:], position=100) if uris[100:] else snapshot

    def upload_cover(self, playlist_id: str, jpeg: bytes) -> None:
        """Sets a custom cover (ugc-image-upload scope). Spotify takes the JPEG base64
        encoded, at most 256 KB, and processes it asynchronously (202)."""
        self._request(
            "PUT",
            f"{API}/v1/playlists/{playlist_id}/images",
            headers={"Content-Type": "image/jpeg"},
            content=base64.b64encode(jpeg),
        )

    def get_cover(self, playlist_id: str) -> str | None:
        images = self._get(f"{API}/v1/playlists/{playlist_id}/images")
        return (images[0] or {}).get("url") if isinstance(images, list) and images else None

    def create_playlist(self, name: str, description: str, public: bool = False) -> dict:
        # Spotify may still list the playlist as public: neither this flag nor a later
        # change-details call reliably makes an API-created playlist private.
        return self._request(
            "POST",
            f"{API}/v1/me/playlists",
            json={"name": name, "public": public, "description": description[:300]},
        )

    def rename_playlist(self, playlist_id: str, name: str) -> None:
        self._request("PUT", f"{API}/v1/playlists/{playlist_id}", json={"name": name})

    def set_description(self, playlist_id: str, text: str) -> None:
        self._request("PUT", f"{API}/v1/playlists/{playlist_id}", json={"description": text[:300]})

    def unfollow_playlist(self, playlist_id: str) -> None:
        self._request(
            "DELETE", f"{API}/v1/me/library", params={"uris": f"spotify:playlist:{playlist_id}"}
        )

    def like(self, uris: list[str]) -> None:
        for i in range(0, len(uris), 40):
            self._request(
                "PUT", f"{API}/v1/me/library", params={"uris": ",".join(uris[i : i + 40])}
            )

    def unlike(self, uris: list[str]) -> None:
        for i in range(0, len(uris), 40):
            self._request(
                "DELETE", f"{API}/v1/me/library", params={"uris": ",".join(uris[i : i + 40])}
            )
