"""Capture-only client credentials and idempotent delivery receipts."""

import gzip
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from urllib.parse import urlencode
from uuid import UUID, uuid4

import httpx

from core import alerts, archive, quota, recognition
from core.config import Settings

CLIENTS_KEY = "music-sync/capture-clients.json.gz"
RECEIPTS_PREFIX = "music-sync/capture-receipts"
# One empty marker per capture still owed Spotify or catalog work, so a drain
# lists only open work. The gate holds Spotify's Retry-After for every client.
QUEUE_PREFIX = "music-sync/capture-queue"
SPOTIFY_GATE_KEY = archive.SPOTIFY_GATE_KEY
NO_MATCH_RECHECK = timedelta(days=1)
NO_MATCH_LIMIT = 7
_REQUIRED_PAYLOAD_FIELDS = {"capture_id", "title", "artist", "apple_music_id", "shazam_url"}
_PAYLOAD_FIELDS = _REQUIRED_PAYLOAD_FIELDS | {"isrc", "recognized_at"}
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}\d{7}")


class Unauthorized(Exception):
    pass


class InvalidRequest(ValueError):
    pass


class Conflict(Exception):
    pass


def _load(settings: Settings, key: str):
    data = archive.get(settings, key)
    return None if data is None else json.loads(gzip.decompress(data))


def _save(settings: Settings, key: str, value) -> None:
    archive.put(settings, key, gzip.compress(json.dumps(value, sort_keys=True).encode()))


def issue(settings: Settings, label: str, workspace: str = "default") -> dict:
    if not isinstance(label, str) or not label.strip():
        raise InvalidRequest("label must be a nonempty string")
    token = secrets.token_urlsafe(32)
    client_id = str(uuid4())
    registry = _load(settings, CLIENTS_KEY) or {"clients": []}
    registry["clients"].append(
        {
            "client_id": client_id,
            "label": label.strip(),
            "workspace": workspace,
            "token_hash": sha256(token.encode()).hexdigest(),
            "revoked": False,
        }
    )
    _save(settings, CLIENTS_KEY, registry)
    return {"ok": True, "client_id": client_id, "token": token}


def enrollment_link(enroll_page_url: str, capture_url: str, token: str) -> str:
    """The token rides in the URL fragment, which browsers never send to the
    page's server; the page hands it to offlineshazam://enroll."""
    return f"{enroll_page_url}#{urlencode({'url': capture_url, 'token': token})}"


def revoke(settings: Settings, client_id: str) -> bool:
    try:
        client_id = str(UUID(client_id))
    except (AttributeError, TypeError, ValueError) as exc:
        raise InvalidRequest("client_id must be a UUID") from exc
    registry = _load(settings, CLIENTS_KEY) or {"clients": []}
    for client in registry["clients"]:
        if client["client_id"] == client_id:
            client["revoked"] = True
            _save(settings, CLIENTS_KEY, registry)
            return True
    return False


def authenticate(settings: Settings, token: str | None) -> str:
    if not token:
        raise Unauthorized
    digest = sha256(token.encode()).hexdigest()
    registry = _load(settings, CLIENTS_KEY) or {"clients": []}
    for client in registry["clients"]:
        if hmac.compare_digest(client["token_hash"], digest) and not client["revoked"]:
            return client["client_id"]
    raise Unauthorized


def client_workspace(settings: Settings, client_id: str) -> str:
    """The workspace a client's captures belong to (clients issued before
    workspaces existed belong to the default one)."""
    registry = _load(settings, CLIENTS_KEY) or {"clients": []}
    for client in registry["clients"]:
        if client["client_id"] == client_id:
            return client.get("workspace", "default")
    raise Unauthorized


def require_active(settings: Settings, client_id: str) -> None:
    registry = _load(settings, CLIENTS_KEY) or {"clients": []}
    if not any(
        client["client_id"] == client_id and not client["revoked"] for client in registry["clients"]
    ):
        raise Unauthorized


def validate_payload(payload: dict) -> dict:
    if (
        not isinstance(payload, dict)
        or not _REQUIRED_PAYLOAD_FIELDS <= set(payload)
        or not set(payload) <= _PAYLOAD_FIELDS
    ):
        raise InvalidRequest(
            "capture requires capture_id, title, artist, apple_music_id and shazam_url; "
            "isrc and recognized_at are optional"
        )
    if not all(isinstance(value, str) for value in payload.values()):
        raise InvalidRequest("capture fields must be strings")
    if not payload["title"].strip() or not payload["artist"].strip():
        raise InvalidRequest("title and artist must be nonempty")
    try:
        recognition.validate_time(payload.get("recognized_at"))
    except ValueError as exc:
        raise InvalidRequest(str(exc)) from exc
    try:
        capture_id = str(UUID(payload["capture_id"]))
    except ValueError as exc:
        raise InvalidRequest("capture_id must be a UUID") from exc
    validated = {
        **payload,
        "capture_id": capture_id,
        "title": payload["title"].strip(),
        "artist": payload["artist"].strip(),
    }
    if "isrc" in payload:
        isrc = payload["isrc"].replace("-", "").upper()
        if not _ISRC.fullmatch(isrc):
            raise InvalidRequest("isrc must be a valid ISRC")
        validated["isrc"] = isrc
    return validated


def _payload_hash(payload: dict) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


class DeliveryFailure(Exception):
    """A validated capture failed; its Spotify effect is independent of HTTP success."""

    def __init__(self, capture_id: str, outcome: str):
        super().__init__("capture unavailable")
        self.capture_id = capture_id
        self.outcome = outcome


def deliver(
    settings: Settings, client_id: str, payload: dict, select, perform, *, auto_like=None
) -> dict:
    payload = validate_payload(payload)
    capture_id = payload["capture_id"]
    key = f"{RECEIPTS_PREFIX}/{client_id}/{capture_id}.json.gz"
    digest = _payload_hash(payload)
    started = time.monotonic()
    state = _load(settings, key)
    if state is not None:
        if not hmac.compare_digest(state["payload_hash"], digest):
            raise Conflict("capture_id was already used with a different payload")
        if "isrc" in state:
            return {
                "ok": True,
                "capture_id": capture_id,
                "isrc": state["isrc"],
                "spotify_outcome": "added",
            }
        # A queued capture has not been attempted; legacy incomplete receipts
        # cannot prove whether Spotify was.
        outcome = state.get("spotify_outcome", "not_added" if "payload" in state else "unknown")
    else:
        state = {"capture_id": capture_id, "payload_hash": digest}
        outcome = "not_added"

    activation = settings.shazam_auto_like_since
    received_at = state.get("received_at")
    eligible = (
        auto_like is not None
        and activation
        and received_at
        and _parse(received_at) >= _parse(activation)
    )

    def record_outcome(value, *, new_like_uri=None):
        nonlocal outcome
        # Added evidence survives all later maintenance failures and retries.
        if outcome == "added":
            return
        outcome = value
        state["spotify_outcome"] = value
        if value == "added" and eligible and new_like_uri:
            state["auto_like"] = {"uri": new_like_uri, "state": "ready"}
        _save(settings, key, state)
        if value == "added":
            import structlog

            age = (
                (datetime.now(timezone.utc) - _parse(state["received_at"])).total_seconds()
                if state.get("received_at")
                else None
            )
            alerts.ok("capture")
            structlog.get_logger().info(
                "capture_spotify_confirmed",
                delivery_seconds=round(time.monotonic() - started, 3),
                receipt_age_seconds=round(age, 3) if age is not None else None,
            )

    # Lets capture tell an untouched delivery from one that may have added the song.
    record_outcome.prior = outcome

    try:
        if "selected_track" not in state:
            selected = select(payload)
            if selected is None:
                return {
                    "ok": False,
                    "capture_id": capture_id,
                    "spotify_outcome": outcome,
                    "reason": "no_match",
                    "message": f"Could not find {payload['title']} by {payload['artist']} on Spotify",
                    "isrc": None,
                }
            state["selected_track"] = selected
            state["spotify_outcome"] = outcome
            _save(settings, key, state)

        result = perform(payload, state["selected_track"], record_outcome)
        if result.get("ok") is not True:
            return {**result, "capture_id": capture_id, "spotify_outcome": outcome}
        isrc = result.get("isrc")
        if not isinstance(isrc, str) or not isrc:
            raise RuntimeError("capture succeeded without an ISRC")
        intent = state.get("auto_like")
        if intent and intent["state"] in {"ready", "attempted"}:
            if eligible:
                # Refused here, before the attempt is recorded, so it is sent later.
                quota.check(settings, "PUT", f"{quota.API}/v1/me/library")
                attempted = intent["state"] == "attempted"
                intent["state"] = "attempted"
                _save(settings, key, state)
                confirmed = auto_like(intent["uri"], isrc, attempted)
                intent["state"] = "confirmed" if confirmed else "review"
                if not confirmed:
                    import structlog

                    structlog.get_logger().warning("shazam_auto_like_requires_review")
            else:
                intent["state"] = "disabled"
            _save(settings, key, state)
        outcome = "added"
        track = state.pop("selected_track", None) or {}
        # What was actually added, for a client that shows a picked replacement.
        state["added_track"] = {
            "title": track.get("name"),
            "artist": ", ".join(a.get("name") or "" for a in track.get("artists") or []),
        }
        _save(settings, key, {**state, "isrc": isrc, "spotify_outcome": "added"})
        return {
            "ok": True,
            "capture_id": capture_id,
            "isrc": isrc,
            "spotify_outcome": outcome,
        }
    except Exception as exc:
        raise DeliveryFailure(capture_id, outcome) from exc


def save_shazam_like(settings, uri, isrc, attempted):
    """One save, then the library's own save time. An acknowledged save counts even while
    library reads are limited; an uncertain one needs the positive readback."""
    from core.hub import Hub
    from core.spotify_client import connect

    spotify = connect(settings, max_429_retries=0)
    if not attempted:
        spotify.like([uri])
    try:
        recent = spotify.get_recent_likes(settings.spotify_market)["items"]
    except httpx.HTTPStatusError as exc:
        if attempted or exc.response.status_code != 429:
            raise
        Hub(settings.soma_hub_url, settings.soma_hub_token).push(
            "songs", [{"id": isrc, "liked": 1, "liked_at": _iso(datetime.now(timezone.utc))}]
        )
        return True
    for item in recent:
        track = item.get("track") or item.get("item") or {}
        if (
            track.get("uri") == uri
            and (track.get("external_ids") or {}).get("isrc") == isrc
            and item.get("added_at")
        ):
            Hub(settings.soma_hub_url, settings.soma_hub_token).push(
                "songs", [{"id": isrc, "liked": 1, "liked_at": item["added_at"]}]
            )
            return True
    return False


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _receipt_key(client_id: str, capture_id: str) -> str:
    return f"{RECEIPTS_PREFIX}/{client_id}/{capture_id}.json.gz"


def _queue_key(client_id: str, capture_id: str) -> str:
    return f"{QUEUE_PREFIX}/{client_id}/{capture_id}.json.gz"


def view(state: dict) -> dict:
    """What a client may know about one capture."""
    payload = state.get("payload") or {}
    outcome = "added" if "isrc" in state else state.get("spotify_outcome", "not_added")
    status = "added" if outcome == "added" else state.get("status", "queued")
    return {
        "capture_id": state["capture_id"],
        "status": status,
        "spotify_outcome": outcome,
        "isrc": state.get("isrc"),
        "title": payload.get("title"),
        "artist": payload.get("artist"),
        "retry_at": None if status == "added" else state.get("retry_at"),
        "reason": state.get("reason"),
        "task_id": state.get("task_id"),
        # The version someone picked when Spotify had no exact match, once it is added.
        "replacement": state.get("added_track")
        if status == "added" and state.get("picked")
        else None,
    }


def requeue_picked(settings: Settings, picks: dict[str, str], named: dict | None = None) -> int:
    """Queue given-up captures a version has since been picked for (`picks`: capture ID
    -> the pick's ISRC, from the songs rows naming a capture); each pick once. A pick
    added before replacements were recorded gets its `named` title and artist."""
    # shortcut: lists every receipt per call; index by capture ID if receipts reach tens of thousands.
    count = 0
    for key in archive.keys(settings, RECEIPTS_PREFIX + "/") if picks else []:
        client_id, name = key[len(RECEIPTS_PREFIX) + 1 :].split("/", 1)
        capture_id = name.removesuffix(".json.gz")
        pick = picks.get(capture_id)
        state = _load(settings, key) if pick else None
        if (
            state
            and "payload" in state
            and "isrc" not in state
            and state.get("reason") == "unavailable"
            and state.get("pick_checked") != pick
        ):
            archive.put(settings, _queue_key(client_id, capture_id), gzip.compress(b"{}"))
            count += 1
        elif state and state.get("isrc") == pick and not state.get("picked") and named:
            _save(settings, key, state | {"picked": True, "added_track": named[capture_id]})
            import structlog

            structlog.get_logger().info("capture_replacement_named", capture_id=capture_id)
    return count


def accept(settings: Settings, client_id: str, payload: dict, now: datetime) -> dict:
    """Durably take a capture for later delivery; a repeat reports its current state."""
    payload = validate_payload(payload)
    capture_id = payload["capture_id"]
    key = _receipt_key(client_id, capture_id)
    digest = _payload_hash(payload)
    state = _load(settings, key)
    if state is not None:
        if not hmac.compare_digest(state["payload_hash"], digest):
            raise Conflict("capture_id was already used with a different payload")
        if "payload" in state or "isrc" in state:
            current = view(state)
            if (
                current["status"] in ("queued", "not_added")
                and current["reason"] != "unavailable"
                and "isrc" not in state
            ):
                # Idempotent: restores the queue entry if its first write failed.
                archive.put(settings, _queue_key(client_id, capture_id), gzip.compress(b"{}"))
            return current
    # New, or a receipt from synchronous delivery: keep its selection and outcome
    # (an incomplete one of those cannot prove whether Spotify was attempted).
    if state is not None:
        state.setdefault("spotify_outcome", "unknown")
    state = {
        **(state or {"capture_id": capture_id, "payload_hash": digest}),
        "payload": payload,
        "status": "queued",
        "received_at": _iso(now),
    }
    _save(settings, key, state)
    archive.put(settings, _queue_key(client_id, capture_id), gzip.compress(b"{}"))
    return view(state)


def status(settings: Settings, client_id: str, capture_id: str) -> dict | None:
    state = _load(settings, _receipt_key(client_id, capture_id))
    return None if state is None else view(state)


def _retry_after(exc: BaseException | None) -> tuple[float | None, bool]:
    """A rate-limited service's Retry-After, and whether that service is Spotify."""
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code not in (429, 503):
        return None, False
    host = str(exc.request.url.host)
    spotify = (
        host == "spotify.com" or host.endswith(".spotify.com")
    ) and exc.response.status_code == 429
    try:
        return max(0.0, float(exc.response.headers.get("Retry-After", "300"))), spotify
    except ValueError:
        return 300.0, spotify


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(3600, 60 * 2**attempts))


def spotify_retry_at(settings: Settings, now: datetime, buckets=()) -> str | None:
    return quota.retry_at(settings, now, buckets)


def defer_spotify(
    settings: Settings, exc: BaseException | None, now: datetime, *, save: bool = True
) -> str | None:
    wait, spotify = _retry_after(exc)
    if not spotify:
        return None
    if held := exc.response.headers.get("X-Held-Until"):
        return held  # refused by our own gate: nothing new to retain
    name = quota.blocked(exc.response)
    until = now + timedelta(seconds=wait)
    # Gate timestamps have millisecond precision; never round the provider's floor down.
    until += timedelta(microseconds=(-until.microsecond) % 1000)
    retry_at = _iso(until)
    if save:
        return archive.extend_spotify_gate(settings, retry_at, quota.gate_key(name))
    held = spotify_retry_at(settings, now, () if name == "all" else (name,))
    if held and _parse(held) > _parse(retry_at):
        retry_at = held
    return retry_at


def _task_open(state: dict) -> bool:
    """A reconcile task exists and has not been closed after the capture was added."""
    return bool(state.get("task_id")) and not state.get("task_closed")


def drain(
    settings: Settings, step, now: datetime, deadline: float | None = None, tasks=None
) -> dict:
    """Deliver queued captures oldest first through `step(client_id, payload, received_at)`.

    `step` runs the synchronous delivery and raises Unauthorized or DeliveryFailure.
    A Spotify limit on playlist adds stops the drain until its Retry-After; a limit on
    another endpoint group holds only the capture that needs it. Any other failure
    backs the capture off and stops the drain.
    `tasks.open(client_id, state)` files one reconcile task for a no-match capture and
    `tasks.close(client_id, state)` completes it once a later check adds the song.
    """
    summary = {"processed": 0, "added": 0, "deferred_until": None}
    retry_at = spotify_retry_at(settings, now, quota.ADDS)
    if retry_at:
        summary["deferred_until"] = retry_at
        return summary
    due = []
    for marker in archive.keys(settings, QUEUE_PREFIX + "/"):
        client_id, name = marker[len(QUEUE_PREFIX) + 1 :].split("/", 1)
        capture_id = name.removesuffix(".json.gz")
        state = _load(settings, _receipt_key(client_id, capture_id))
        if state is None or "payload" not in state or ("isrc" in state and not _task_open(state)):
            archive.delete(settings, marker)
            continue
        exhausted = (
            state.get("reason") == "no_match"
            and len(state.get("no_match_checks", [])) >= NO_MATCH_LIMIT
        )
        early_pick = None
        if state.get("retry_at") and _parse(state["retry_at"]) > now and not exhausted:
            # A no-match someone picked a version for is checked now, not tomorrow;
            # each pick once, so a refused one waits for the daily check.
            resolved = getattr(tasks, "resolved", None)
            pick = state.get("reason") == "no_match" and resolved and resolved(client_id, state)
            if not pick or pick == state.get("pick_checked"):
                continue
            early_pick = pick
        due.append((state["received_at"], client_id, capture_id, early_pick))
    for _, client_id, capture_id, early_pick in sorted(due, key=lambda d: d[:3]):
        if deadline is not None and time.monotonic() > deadline:
            break
        summary["processed"] += 1
        if _drain_one(settings, step, client_id, capture_id, now, summary, tasks, early_pick):
            break
    return summary


def _log_task_failure(action: str, exc: Exception) -> None:
    import structlog

    structlog.get_logger().error(
        "capture_task_failed", action=action, error_type=type(exc).__name__
    )


def _drain_one(
    settings, step, client_id, capture_id, now, summary, tasks=None, early_pick=None
) -> bool:
    """Deliver one capture and record what happened; True stops the drain."""
    key = _receipt_key(client_id, capture_id)
    state = _load(settings, key)
    attempts = state.get("attempts", 0)

    def record(**fields):
        latest = _load(settings, key) or state  # delivery may have advanced the receipt
        outcome = "added" if "isrc" in latest else latest.get("spotify_outcome")
        status = fields.pop("status", "added" if outcome == "added" else "queued")
        _save(settings, key, {**latest, "status": status, **fields})

    def retire():
        record(status="not_added", reason="unavailable", retry_at=None)
        latest = _load(settings, key)
        if tasks is not None and _task_open(latest):
            try:
                tasks.unavailable(client_id, latest)
            except Exception as exc:
                _log_task_failure("unavailable", exc)
                record(
                    status="not_added",
                    retry_at=_iso(now + _backoff(attempts)),
                    attempts=attempts + 1,
                )
                return False
            record(status="not_added", task_closed=True)
        archive.delete(settings, _queue_key(client_id, capture_id))
        return False

    if "isrc" not in state and (
        state.get("reason") == "unavailable"
        or len(state.get("no_match_checks", [])) >= NO_MATCH_LIMIT
    ):
        resolved = getattr(tasks, "resolved", None)
        early_pick = resolved and resolved(client_id, state)
        if not early_pick:
            return retire()

    try:
        result = step(client_id, state["payload"], state["received_at"])
    except Unauthorized:
        record(status="rejected", retry_at=None)
        archive.delete(settings, _queue_key(client_id, capture_id))
        return False
    except Exception as exc:
        cause = exc.__cause__ if isinstance(exc, DeliveryFailure) else exc
        import structlog

        response = cause.response if isinstance(cause, httpx.HTTPStatusError) else None
        service = None
        if response is not None:
            host = response.request.url.host
            service = (
                "spotify"
                if host == "api.spotify.com"
                else "hub"
                if host == httpx.URL(settings.soma_hub_url).host
                else "other"
            )
        structlog.get_logger().error(
            "capture_delivery_failed",
            error_type=type(cause).__name__,
            status=(
                response.status_code
                if response is not None
                else getattr(cause, "diagnostic", {}).get("status")
            ),
            service=service,
            route=getattr(cause, "route", None),
            overloaded="D1 DB is overloaded" in str(cause),
            spotify_outcome=getattr(exc, "outcome", None),
        )
        alerts.fail(
            "capture",
            " ".join(
                f"{k}={v}"
                for k, v in {
                    "error": type(cause).__name__,
                    "service": service,
                    "status": response.status_code if response is not None else None,
                    **getattr(cause, "diagnostic", {}),
                }.items()
                if v is not None
            ),
        )
        wait, _ = _retry_after(cause)
        retry_at = defer_spotify(settings, cause, now)
        if retry_at:
            record(retry_at=retry_at, attempts=attempts + 1, reason=None)
            # A blocked search or like holds this capture, not the ones behind it.
            return bool(spotify_retry_at(settings, now, quota.ADDS))
        delay = max(_backoff(attempts), timedelta(seconds=wait or 0))
        record(retry_at=_iso(now + delay), attempts=attempts + 1, reason=None)
        return True
    if result.get("ok") is True:
        record(status="added", retry_at=None, reason=None)
        summary["added"] += 1
        latest = _load(settings, key)
        resolved = getattr(tasks, "resolved", None)
        # Only a capture Spotify once had no match for can have been given a pick.
        if resolved and (latest.get("no_match_checks") or latest.get("pick_checked")):
            try:
                if resolved(client_id, latest) == latest.get("isrc"):
                    record(status="added", picked=True)
                    latest = _load(settings, key)
            except Exception as exc:  # the label is not worth holding a delivery for
                _log_task_failure("resolved", exc)
        if tasks is not None and _task_open(latest):
            try:
                tasks.close(client_id, latest)
            except Exception as exc:  # keep it queued so the next drain closes the task
                _log_task_failure("close", exc)
                record(
                    status="added", retry_at=_iso(now + _backoff(attempts)), attempts=attempts + 1
                )
                return False
            record(status="added", task_closed=True)
        archive.delete(settings, _queue_key(client_id, capture_id))
        return False
    if result.get("reason") == "no_match" and early_pick:
        # A refused pick is not one of the daily checks: keep the daily timer.
        record(status="not_added", reason="no_match", pick_checked=early_pick)
        if len(state.get("no_match_checks", [])) >= NO_MATCH_LIMIT:
            return retire()
        return False
    if result.get("reason") == "no_match":
        checks = [*state.get("no_match_checks", []), _iso(now)]
        record(
            status="not_added",
            reason="no_match",
            retry_at=_iso(now + NO_MATCH_RECHECK),
            no_match_checks=checks,
        )
        if len(checks) >= NO_MATCH_LIMIT:
            return retire()
        latest = _load(settings, key)
        if tasks is not None and not latest.get("task_id"):
            try:
                record(status="not_added", task_id=tasks.open(client_id, latest))
            except Exception as exc:  # the next daily check tries again
                _log_task_failure("open", exc)
        return False
    record(retry_at=_iso(now + _backoff(attempts)), attempts=attempts + 1, reason=None)
    return str(result.get("message", "")).startswith("Pending recovery")
