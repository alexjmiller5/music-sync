"""Spotify's request limits: which kind of request is blocked, and what was spent.

Spotify counts quota per developer account in unpublished endpoint groups and asks
only that the affected endpoints stop. Each group here has its own not-before time,
so a blocked library read never holds a playlist add.
"""

import gzip
import json
from datetime import datetime, timedelta, timezone
from math import ceil

import httpx

from core import archive

# A wait this long is a quota block even when the response carries no reason.
SHORT_WAIT = 30.0
API = "https://api.spotify.com"
READS = {"likes-read", "playlist-read", "tracks", "search", "other"}
# What sorting one new song cannot do without.
ADDS = ("playlist-write",)
# What a sync reads and writes; it waits while any of these is blocked.
SYNC = ("likes-read", "playlist-read", "playlist-write", "library-write")


def bucket(method: str, path: str) -> str:
    if path == "/v1/search":
        return "search"
    if path == "/v1/me/tracks":
        return "likes-read"
    if path == "/v1/me/library":
        return "library-write"
    if path == "/v1/me/playlists" or path.startswith("/v1/playlists/"):
        return "playlist-read" if method == "GET" else "playlist-write"
    if path.startswith("/v1/tracks"):
        return "tracks"
    return "other"


def gate_key(name: str) -> str:
    """`all` (a plain rate limit, or a sign-in one) keeps the original object."""
    return archive.SPOTIFY_GATE_KEY if name == "all" else f"music-sync/spotify-gates/{name}.json.gz"


def blocked(response: httpx.Response) -> str:
    """The gate a 429 closes: one endpoint group for quota, everything for a rate limit."""
    request = response.request
    if request.url.host != "api.spotify.com":
        return "all"
    try:
        reason = (response.json().get("error") or {}).get("reason")
    except (ValueError, AttributeError):
        reason = None
    try:
        wait = float(response.headers.get("Retry-After", "0"))
    except ValueError:
        wait = 0.0
    if reason == "QUOTA_EXCEEDED" or wait > SHORT_WAIT:
        return bucket(request.method, request.url.path)
    return "all"


def _read(settings, key):
    raw = archive.get(settings, key)
    return json.loads(gzip.decompress(raw)) if raw else None


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def web_open(settings, now: datetime) -> bool:
    """Whether the web player's route (core/web_client.py), which has none of these limits,
    is configured and has not just failed."""
    if not (settings.spotify_sp_dc and settings.spotify_sp_t):
        return False
    gate = _read(settings, gate_key("web"))
    return not gate or _parse(gate["retry_at"]) <= now


def web_ended(settings) -> bool:
    """Whether Spotify last refused the web player cookies themselves."""
    return bool(settings.spotify_sp_dc and (_read(settings, gate_key("web")) or {}).get("ended"))


def close_web(settings, until: datetime, ended: bool) -> None:
    gate = {"retry_at": until.isoformat(), "ended": ended}
    archive.put(settings, gate_key("web"), gzip.compress(json.dumps(gate).encode()))


def retry_at(settings, now: datetime, buckets=()) -> str | None:
    """The latest not-before among the shared gate and these endpoint groups. None while
    the web player's route serves them (it takes over every group callers name here)."""
    if buckets and web_open(settings, now):
        return None
    held = [g["retry_at"] for n in ("all", *buckets) if (g := _read(settings, gate_key(n)))]
    return max((t for t in held if _parse(t) > now), key=_parse, default=None)


def held_error(method: str, url: str, until: str, now: datetime) -> httpx.HTTPStatusError:
    """The 429 Spotify would send, without asking it."""
    request = httpx.Request(method, url)
    response = httpx.Response(
        429,
        request=request,
        headers={
            "Retry-After": str(ceil((_parse(until) - now).total_seconds())),
            "X-Held-Until": until,
        },
    )
    return httpx.HTTPStatusError(
        f"Spotify {bucket(method, request.url.path)} held until {until}",
        request=request,
        response=response,
    )


def check(settings, method: str, url: str) -> None:
    now = datetime.now(timezone.utc)
    if until := retry_at(settings, now, (bucket(method, httpx.URL(url).path),)):
        raise held_error(method, url, until, now)


class Quota:
    """One job's view: refuses a request its gate still blocks, and counts the rest.

    `role` names the serialized caller ("live" = Shazams and likes, "sync" = background),
    so each daily count has one writer. Background reads stop at `budget` for the UTC day.
    """

    def __init__(self, settings, role: str = "live", budget: int | None = None, clock=None):
        self._settings, self._role, self._budget = settings, role, budget
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._held: dict[str, str | None] = {}
        self._day, self._counts = None, {}

    def _key(self):
        return f"music-sync/spotify-usage/{self._day}/{self._role}.json.gz"

    def _roll(self, now):
        if self._day != now.date().isoformat():
            self._day = now.date().isoformat()
            self._counts = _read(self._settings, self._key()) or {}

    def before(self, method: str, url: str) -> None:
        now, path = self._clock(), httpx.URL(url).path
        name = bucket(method, path)
        for gate in ("all", name):
            if gate not in self._held:
                self._held[gate] = (_read(self._settings, gate_key(gate)) or {}).get("retry_at")
        until = max(
            (t for g in ("all", name) if (t := self._held[g]) and _parse(t) > now),
            key=_parse,
            default=None,
        )
        self._roll(now)
        if (
            until is None
            and self._budget is not None
            and name in READS
            and sum(self._counts.values()) >= self._budget
        ):
            midnight = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
            until = (midnight + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if until:
            raise held_error(method, url, until, now)
        self._counts[name] = self._counts.get(name, 0) + 1
        archive.put(self._settings, self._key(), gzip.compress(json.dumps(self._counts).encode()))

    def limited(self, response: httpx.Response) -> None:
        """Retain a 429's not-before for its endpoint group."""
        from core import capture_clients

        exc = httpx.HTTPStatusError("limited", request=response.request, response=response)
        until = capture_clients.defer_spotify(self._settings, exc, self._clock())
        self._held[blocked(response)] = until
