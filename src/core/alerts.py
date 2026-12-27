"""Alerts through Healthchecks.io: one check per kind of failure.

Healthchecks emails once when a check goes down and once when it comes back, and a check
that stops being pinged goes down by itself, which is the only way a job that never ran
can be reported. Code notes what it saw with `ok` and `fail`; the lane's last step,
`flush`, turns the notes into pings. Details carry names and categories only, never
payloads, row values or credentials.
"""

import gzip
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
import structlog

from core import archive, quota

KEY = "music-sync/alerts.json.gz"
SPOGO = "https://api.github.com/repos/openclaw/spogo/releases/latest"
MINUTE, HOUR, DAY = 60, 3600, 86400


@dataclass(frozen=True)
class Check:
    name: str
    timeout: int  # seconds between pings Healthchecks expects
    grace: int  # seconds of silence after that before it emails
    after: int  # consecutive failures before the check goes down
    fix: str  # what broke, what still works, what to do
    heartbeat: bool = True  # pinged on every good run; an event check only when it recovers


CHECKS = {
    "live": Check(
        "Music Sync: every-minute job",
        5 * MINUTE,
        10 * MINUTE,
        3,
        "What broke: the every-minute job (Shazams, new likes, sorting) has stopped running "
        "or keeps failing.\n"
        "Still works: nothing is lost. Shazams wait in the queue, likes are picked up later.\n"
        "Fix: read `modal app logs music-sync -n 300` and look for quick_likes_failed, "
        "sort_failed or a crash. With no detail below, Modal did not run the job at all: "
        "check the Modal dashboard for the music-sync app and its cron.",
    ),
    "sync": Check(
        "Music Sync: hourly sync",
        HOUR,
        150 * MINUTE,
        2,
        "What broke: the hourly sync has not finished cleanly.\n"
        "Still works: Shazams and likes still reach New songs through the every-minute job. "
        "Exact playlist order, removals and catalog upkeep wait.\n"
        "Fix: the detail below is the sync's own error. The Soma flags task has the same "
        "text with history. With no detail, the sync never ran: check "
        "`modal app logs music-sync -n 300` for reconcile_failed or a timeout.",
    ),
    "signin": Check(
        "Music Sync: Spotify sign-in",
        7 * DAY,
        DAY,
        1,
        "What broke: Spotify refused the browser cookies. The web player session has ended.\n"
        "Still works: everything, through the slower developer app, so songs may wait on "
        "Spotify's limits.\n"
        "Fix (2 minutes): sign in to the dedicated Spotify web player session again, store "
        "the new sp_dc and sp_t cookies in the Music Sync ENV item, then push to main or run "
        "`just sync-secrets` (README, Secrets). This check clears itself on the next good "
        "request.",
        heartbeat=False,
    ),
    "web": Check(
        "Music Sync: Spotify browser route",
        7 * DAY,
        DAY,
        3,
        "What broke: requests through Spotify's web player keep failing, which usually "
        "means Spotify changed its sign-in, a request ID or the shape of a reply.\n"
        "Still works: reads and most writes fall back to the slower developer app.\n"
        "Fix: a code change in src/core/web_session.py or src/core/web_client.py. Compare "
        "with the latest spogo release (https://github.com/openclaw/spogo/releases), which "
        "these files were ported from. The detail below names the failure.",
        heartbeat=False,
    ),
    "soma": Check(
        "Music Sync: saving to Soma",
        7 * DAY,
        DAY,
        3,
        "What broke: Soma keeps refusing or failing a write, so a like or Shazam is not "
        "being saved.\n"
        "Still works: nothing is lost. The same like or Shazam is retried every minute.\n"
        "Fix: `rejected` with a rule and column below is a code bug in what Music Sync "
        "sends (src/core/hub.py and its caller). A status of 5xx or `overloaded` is Soma "
        "itself: check the Soma hub.",
        heartbeat=False,
    ),
    "capture": Check(
        "Music Sync: Shazam delivery",
        7 * DAY,
        DAY,
        3,
        "What broke: a Shazam failed to deliver three times in a row.\n"
        "Still works: it stays queued and is retried with growing waits, up to an hour "
        "apart. Later Shazams may wait behind it.\n"
        "Fix: the detail below names the failing service. Spotify 429 clears by itself. "
        "A hub rejection is a code bug (see the Soma check). Anything else: "
        "`modal app logs music-sync -n 300`, look for capture_delivery_failed.",
        heartbeat=False,
    ),
    "plays": Check(
        "Music Sync: listening history",
        HOUR,
        2 * HOUR,
        6,
        "What broke: Music Sync has not been able to save what you play for an hour. Spotify "
        "lists only the last 50 plays, so older ones drop off the list.\n"
        "Still works: every playlist. Most played keeps its last order.\n"
        "Fix: status 401 or 403 from Spotify means the sign-in needs renewing (README, "
        "Credential renewal). A hub status is Soma's. Plays missed meanwhile come back with "
        "the next Spotify export (README, Listening history).",
    ),
    "compare": Check(
        "Music Sync: daily two-route comparison",
        DAY,
        12 * HOUR,
        1,
        "What broke: your newest likes read through Spotify's web player do not match the "
        "same likes read through the official API, twice in a row. A reply probably changed "
        "shape without failing.\n"
        "Still works: everything keeps running, but the browser route may be recording "
        "wrong facts.\n"
        "Fix: compare WebClient._liked in src/core/web_client.py with the official reply "
        "for the fields named below. Until it is fixed, clearing SPOTIFY_SP_DC in the ENV "
        "item puts everything on the official API.",
    ),
    "spogo": Check(
        "Music Sync: spogo release watch",
        7 * DAY,
        2 * DAY,
        1,
        "Nothing is broken. spogo, the tool Music Sync's Spotify web route was ported "
        "from, published a new release.\n"
        "Fix: read the release notes below. If it changes sign-in, request IDs or replies, "
        "port the change to src/core/web_session.py and src/core/web_client.py. This check "
        "clears itself at the next weekly look.",
    ),
}

_noted: dict[str, str | None] = {}


def ok(name: str) -> None:
    _noted.setdefault(name, None)


def fail(name: str, detail: str) -> None:
    """A failure outranks an `ok` noted in the same run."""
    _noted[name] = detail


def _load(settings) -> dict:
    raw = archive.get(settings, KEY)
    return json.loads(gzip.decompress(raw)) if raw else {}


def _save(settings, state: dict) -> None:
    archive.put(settings, KEY, gzip.compress(json.dumps(state, sort_keys=True).encode()))


def _ping(settings, http, name: str, detail: str | None = None) -> None:
    url = settings.healthchecks.get(name)
    if not url:
        return
    if detail is None:
        http.post(url, timeout=5)
    else:
        # The email already shows the check's description, which is its fix text.
        http.post(f"{url}/fail", content=detail.encode(), timeout=5)


def flush(settings, keepalive: bool = False, http=httpx) -> None:
    """Ping for everything noted since the last flush. `keepalive` also pings each quiet
    event check that is not failing, so it does not go down from silence. Never raises:
    alerting must not break the work it watches.
    shortcut: the lanes share one state object without a conditional write, so a
    streak can be off by one, upgrade to ETag writes if an alert ever flickers."""
    noted = dict(_noted)
    _noted.clear()
    if not settings.healthchecks:
        return
    try:
        state = _load(settings)
        streaks = dict(state.get("streaks", {}))
        if keepalive:
            for name, check in CHECKS.items():
                if not check.heartbeat and not streaks.get(name):
                    noted.setdefault(name, None)
        for name, detail in noted.items():
            check, streak = CHECKS[name], streaks.get(name, 0)
            if detail is None:
                if check.heartbeat or streak >= check.after or keepalive:
                    _ping(settings, http, name)
                streaks.pop(name, None)
            else:
                streaks[name] = streak + 1
                if streak + 1 >= check.after:
                    _ping(settings, http, name, detail)
        if streaks != state.get("streaks", {}):
            _save(settings, {**_load(settings), "streaks": streaks})
    except Exception as exc:
        structlog.get_logger().warning("alerts_failed", error_type=type(exc).__name__)


def _likes(page: dict) -> list[tuple]:
    return [
        (
            row["track"]["id"],
            row["added_at"][:19],
            (row["track"].get("external_ids") or {}).get("isrc"),
        )
        for row in page["items"][:20]
    ]


class _NoReference(Exception):
    pass


def compare_routes(client, market: str) -> str | None:
    """Read the newest likes through both routes; the differing fields, or None when they
    agree. Read twice before reporting, since a like can land between the two reads."""
    from core.spotify_client import SpotifyClient

    for _ in range(2):
        web = client._liked(0, 50)
        try:
            official = SpotifyClient.get_recent_likes(client, market)
        except httpx.HTTPError as exc:  # the official API's own limits prove nothing
            raise _NoReference from exc
        differing = [
            field
            for field, a, b in (
                ("total", web["total"], official["total"]),
                *zip(("track id", "added_at", "isrc"), zip(*_likes(web)), zip(*_likes(official))),
            )
            if a != b
        ]
        if not differing:
            return None
    return "fields that differ: " + ", ".join(differing)


def daily(settings, client, now: datetime, http=httpx) -> None:
    """Once a UTC day compare the two Spotify routes; once a week look for a new spogo
    release. Notes the results for `flush`; a look that could not run notes nothing."""
    if not settings.healthchecks:
        return
    try:
        state = _load(settings)
        today = now.date().isoformat()
        # A closed web route is the web and sign-in checks' business; look again next sync.
        if (
            state.get("compared_on") != today
            and hasattr(client, "_liked")
            and quota.web_open(settings, now)
        ):
            try:
                difference = compare_routes(client, settings.spotify_market)
            except _NoReference:
                difference = _NoReference
            except Exception as exc:
                difference = f"the web route could not be read: {type(exc).__name__}"
            if difference is not _NoReference:
                ok("compare") if difference is None else fail("compare", difference)
                state["compared_on"] = today
        seen = state.get("spogo", {})
        last = seen.get("checked_on")
        if not last or datetime.fromisoformat(last).date() + timedelta(days=7) <= now.date():
            response = http.get(SPOGO, headers={"User-Agent": "release-watch"}, timeout=10)
            if response.status_code == 200:
                release = response.json()
                tag = release["tag_name"]
                if seen.get("tag") in (None, tag):
                    ok("spogo")
                else:
                    fail("spogo", f"{tag} (was {seen['tag']}): {release['html_url']}")
                state["spogo"] = {"checked_on": today, "tag": tag}
        looked = {k: state[k] for k in ("compared_on", "spogo") if k in state}
        _save(settings, {**_load(settings), **looked})
    except Exception as exc:
        structlog.get_logger().warning("alerts_daily_failed", error_type=type(exc).__name__)
