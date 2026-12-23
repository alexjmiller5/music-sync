"""Spotify's request limits: which kind of request is blocked, and what was spent.

Spotify counts quota per developer account in unpublished endpoint groups and asks
only that the affected endpoints stop. Each group here has its own not-before time,
so a blocked library read never holds a playlist add. Two apps on two developer
accounts have separate gates and counts; a request goes to whichever is open.
"""

import gzip
import json
from datetime import datetime, timedelta, timezone
from math import ceil

import httpx

from core import archive

# A wait this long is a quota block even when the response carries no reason.
SHORT_WAIT = 30.0
# How long the second app rests after Spotify refuses the app itself.
REFUSED = timedelta(hours=1)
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


def gate_key(name: str, app: str = "") -> str:
    """`all` (a plain rate limit, or a sign-in one) keeps the original object."""
    if app:
        return f"music-sync/spotify-gates/app-{app}/{name}.json.gz"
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


def retry_at(settings, now: datetime, buckets=()) -> str | None:
    """When every one of these endpoint groups is open on some app; None when they are now."""

    def gate(app, name):
        held = (_read(settings, gate_key(name, app)) or {}).get("retry_at")
        return held if held and _parse(held) > now else None

    def closed(app):
        shared = gate(app, "all")
        return {
            n: max(
                (t for t in (shared, n != "all" and gate(app, n)) if t), key=_parse, default=None
            )
            for n in buckets or ("all",)
        }

    first = closed(settings.spotify_app)
    if any(first.values()) and settings.second_app():
        second = closed("2")
        first = {
            n: min(t, second[n], key=_parse) if t and second[n] else None for n, t in first.items()
        }
    return max((t for t in first.values() if t), key=_parse, default=None)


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
        app = self._settings.spotify_app
        name = f"{self._role}-app-{app}" if app else self._role
        return f"music-sync/spotify-usage/{self._day}/{name}.json.gz"

    def _roll(self, now):
        if self._day != now.date().isoformat():
            self._day = now.date().isoformat()
            self._counts = _read(self._settings, self._key()) or {}

    def before(self, method: str, url: str) -> None:
        now, path = self._clock(), httpx.URL(url).path
        name = bucket(method, path)
        for gate in ("all", name):
            if gate not in self._held:
                key = gate_key(gate, self._settings.spotify_app)
                self._held[gate] = (_read(self._settings, key) or {}).get("retry_at")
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
        # Retained here for the app that sent it; a caller must not hold the other one.
        response.headers["X-Held-Until"] = until

    def refused(self) -> None:
        """Rest an app Spotify does not accept (no Premium on its account, a dead grant)."""
        until = (self._clock() + REFUSED).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        key = gate_key("all", self._settings.spotify_app)
        self._held["all"] = archive.extend_spotify_gate(self._settings, until, key)
